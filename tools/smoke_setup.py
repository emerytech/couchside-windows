"""Exercise the current, unmodified Inno package on a fresh hosted runner only.

The test installs twice so the second Setup must stop a live agent and update
firewall rules without losing the settings, pairing token or TLS identity.
Never log or upload those settings, the token, private keys or pairing page.
"""
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "dist" / "CouchsideSetup.exe"
AGENT = ROOT / "dist" / "couchside-agent.exe"
PORT = 19010
HOST = "127.0.0.1"


def require(ok, description):
    if not ok:
        raise RuntimeError(description)


def runner_only():
    env = os.environ
    require(os.name == "nt" and env.get("GITHUB_ACTIONS") == "true"
            and env.get("SMOKE_RUNNER") == "github-hosted"
            and env.get("GITHUB_REPOSITORY", "").lower() == "emerytech/couchside-windows"
            and env.get("GITHUB_EVENT_NAME") == "push"
            and env.get("GITHUB_REF", "").startswith("refs/heads/codex/windows-setup-smoke-")
            and env.get("EXPECTED_VERSION"), "Refusing outside the disposable Windows smoke job")
    require(ctypes.windll.shell32.IsUserAnAdmin(), "Cannot run Setup without an elevation prompt")


def ps(code, **values):
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    "$ErrorActionPreference='Stop'\n" + code],
                   env={**os.environ, **values}, timeout=50, check=True)


def run_setup(binary, stage):
    # Setup's optional driver uses winget. Keep this isolated from any package
    # manager and test the supported no-driver path on the stock runner.
    system = Path(os.environ["SystemRoot"]) / "System32"
    path = os.pathsep.join(map(str, [system, system / "WindowsPowerShell/v1.0", system / "wbem"]))
    env = {**os.environ, "PATH": path}
    env.pop("Path", None)
    require(not any((Path(folder) / "winget.exe").exists() for folder in path.split(os.pathsep)),
            "Unexpected winget in test path")
    print(f"Starting {stage}", flush=True)
    subprocess.run([binary, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                    "/LOG=" + str(Path(env["RUNNER_TEMP"]) / (stage + ".log"))],
                   cwd=binary.parent, env=env, check=True, timeout=180)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def request(conn, route, headers=None):
    try:
        conn.request("GET", route, headers=headers or {})
        response = conn.getresponse()
        require(response.status == 200, f"{route} HTTP {response.status}")
        return json.loads(response.read())
    finally:
        conn.close()


def probe(port, token, cert, version):
    ping = request(http.client.HTTPConnection(HOST, port, timeout=3), "/api/ping")
    require(ping["ok"] and ping["version"] == version and ping["tls_port"] == port + 1,
            "Incorrect HTTP or HTTPS advertisement")
    pem = cert.read_text(encoding="ascii")
    fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    require(ping["tls_fp"] == fp, "Advertised certificate does not match local certificate")
    ctx = ssl.create_default_context(cadata=pem)
    status = request(http.client.HTTPSConnection(HOST, port + 1, timeout=8, context=ctx),
                     "/api/status", {"Authorization": "Bearer " + token})
    require(status["agent_version"] == version, "Incorrect packaged binary serving TLS")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.connect((HOST, port))
        udp.settimeout(2)
        udp.send(b"COUCHSIDE_DISCOVER?")
        reply = json.loads(udp.recv(4096))
    require(reply["couchside"] and reply["port"] == port and reply["tls_port"] == port + 1
            and reply["tls_fp"] == fp and reply["version"] == version, "Discovery mismatch")


def check_installed(local, port, token):
    require(digest(local / "agent/couchside-agent.exe") == digest(AGENT), "Agent payload mismatch")
    ps(r"""
$task = Get-ScheduledTask -TaskName 'Couchside Agent'
$exe = Join-Path $env:LOCALAPPDATA 'Couchside\agent\couchside-agent.exe'
if ($task.Principal.RunLevel -ne 'Limited' -or $task.Principal.LogonType -ne 'Interactive' -or
    @($task.Actions).Count -ne 1 -or $task.Actions[0].Execute -ne $exe -or $task.Actions[0].Arguments) {
    throw 'Expected the limited interactive scheduled task without port overrides'
}
$expected = 2 # Private. PR 10 also includes the active network profile.
try { $active = @(Get-NetConnectionProfile -ErrorAction Stop | Select-Object -ExpandProperty NetworkCategory) }
catch { $active = @() }
if ($active -contains 'Public') { $expected = $expected -bor 4 }
if ($active -contains 'DomainAuthenticated') { $expected = $expected -bor 1 }
$names = @('Couchside Agent', 'Couchside Agent HTTPS', 'Couchside Agent Discovery')
$policy = New-Object -ComObject HNetCfg.FwPolicy2
$all = @($policy.Rules | Where-Object { $_.Name -in $names })
for ($i=0; $i -lt 3; $i++) {
    $rules = @($all | Where-Object { $_.Name -eq $names[$i] })
    if ($rules.Count -ne 1) { throw "Expected exactly one rule for $($names[$i])" }
    $rule = $rules[0]
    $protocol = @(6,6,17)[$i]
    $port = [int]$env:TEST_HTTP_PORT + @(0,1,0)[$i]
    if (!$rule.Enabled -or $rule.Direction -ne 1 -or $rule.Action -ne 1 -or
        $rule.Protocol -ne $protocol -or $rule.LocalPorts -ne [string]$port -or
        $rule.Profiles -ne $expected) { throw "Wrong rule for $($rule.Name)" }
    if ($i -gt 0 -and $rule.RemoteAddresses -ne 'LocalSubnet') { throw 'Subnet scope lost' }
    if ($i -eq 2 -and $rule.ApplicationName -ne $exe) { throw 'Wrong discovery executable' }
}
Write-Host "Verified Private rules on $env:TEST_HTTP_PORT and its TLS port. Profile mask $expected"
if ($expected -band 4) { Write-Warning 'Active Public network. Rules also apply to Public.' }
""", TEST_HTTP_PORT=str(port))
    deadline = time.monotonic() + 60
    while True:
        try:
            probe(port, token, local / "tls/cert.pem", os.environ["EXPECTED_VERSION"])
            break
        except (OSError, KeyError, RuntimeError):
            if time.monotonic() >= deadline:
                ps("Get-ScheduledTaskInfo -TaskName 'Couchside Agent' | Select-Object LastTaskResult")
                raise
            time.sleep(1)
    print(f"Verified HTTP, authenticated TLS and UDP discovery on port {port}", flush=True)


def main():
    runner_only()
    data = Path(os.environ["ProgramData"]) / "Couchside"
    local = Path(os.environ["LOCALAPPDATA"]) / "Couchside"
    require(not data.exists() and not local.exists(), "Found an existing Couchside installation")
    print(f"Setup SHA-256 {digest(SETUP)}\nAgent SHA-256 {digest(AGENT)}", flush=True)
    ps(r"""
if ((Get-ScheduledTask | Where-Object TaskName -eq 'Couchside Agent') -or
    (Get-Process | Where-Object ProcessName -eq 'couchside-agent') -or
    ((New-Object -ComObject HNetCfg.FwPolicy2).Rules | Where-Object Name -like 'Couchside Agent*')) {
    throw 'Refusing to run over existing Couchside state'
}
# Keep the test listeners unreachable from other hosts for the runner's lifetime.
# Independent guard rules cannot match any of the three Setup rule names.
$exe = Join-Path $env:LOCALAPPDATA 'Couchside\agent\couchside-agent.exe'
New-NetFirewallRule -DisplayName 'CI isolation TCP' -Direction Inbound -Action Block -Program $exe -Protocol TCP -LocalPort 8787,8788,19010,19011 | Out-Null
New-NetFirewallRule -DisplayName 'CI isolation UDP' -Direction Inbound -Action Block -Program $exe -Protocol UDP -LocalPort 8787,19010 | Out-Null
""")
    config = data / "config.json"
    token_file = data / "token"
    run_setup(SETUP, "install")
    token = token_file.read_text(encoding="ascii")
    require(len(token) == 48, "Missing installation token")
    settings = json.loads(config.read_text(encoding="utf-8"))
    require(settings["port"] == 8787, "Incorrect default port")
    check_installed(local, 8787, token)
    key = digest(local / "tls/key.pem")
    settings.update(port=PORT, test_preserve={"label": "Steam \u03bb", "flags": [True, False]})
    config.write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
    saved = digest(config)
    # Model a stale legacy duplicate without opening any additional port.
    ps("New-NetFirewallRule -DisplayName 'Couchside Agent' -Direction Inbound -Action Allow "
       "-Enabled False -Protocol TCP -LocalPort 8787 -Profile Private | Out-Null")
    run_setup(SETUP, "reinstall")
    check_installed(local, PORT, token)
    require(digest(local / "tls/key.pem") == key, "Pairing TLS identity changed")
    require(token_file.read_text(encoding="ascii") == token and digest(config) == saved,
            "Setup changed the existing token or config")
    uninstaller, = (local / "bootstrap").glob("unins*.exe")
    run_setup(uninstaller, "uninstall")
    ps(r"""
if ((Get-ScheduledTask | Where-Object TaskName -eq 'Couchside Agent') -or
    (Get-Process | Where-Object ProcessName -eq 'couchside-agent') -or
    ((New-Object -ComObject HNetCfg.FwPolicy2).Rules | Where-Object Name -like 'Couchside Agent*')) {
    throw 'Uninstall left behind the task, process or Couchside rules'
}
""")
    require(not (local / "agent").exists() and not uninstaller.exists(), "Incomplete removal")
    require(token_file.read_text(encoding="ascii") == token and digest(config) == saved,
            "Uninstall must preserve pairing and settings")
    print("PASS clean install, saved-port reinstall, duplicate cleanup and uninstall")


if __name__ == "__main__":
    main()
