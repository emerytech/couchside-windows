"""Upgrade the published 0.4.17 installer on a fresh hosted runner only.

The test installs twice so the second Setup must stop a live agent and update
firewall rules without losing the settings, pairing token or TLS identity.
Never log or upload those settings, the token, private keys or pairing page.
"""
import ctypes
import sys
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SETUP = ROOT / "dist" / "CouchsideSetup.exe"
AGENT = ROOT / "dist" / "couchside-agent.exe"
PORT = 19010
HOST = "127.0.0.1"
# Public GitHub release v0.4.17-win. Never resolve "latest" for this test.
PREVIOUS = "0.4.17-win"
CANDIDATE = "0.4.18-win"
OLD_SETUP_URL = ("https://github.com/emerytech/couchside-windows/releases/download/"
                 "v0.4.17-win/CouchsideSetup.exe")
OLD_SETUP_SIZE = 14736453
OLD_SETUP_SHA = "02269b82df90e3395b17ae1163303b25b9c78f891ddde98ce121af3b0b6f95d3"
OLD_AGENT_SHA = "2e5f4428decbcc2a07f2acb7c06b3bf1e869a780fb050a5da44b97925abda030"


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
            and env.get("EXPECTED_VERSION") == CANDIDATE,
            "Refusing outside the disposable 0.4.18 Windows smoke job")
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


def install_previous():
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as tmp:
        setup = Path(tmp) / "CouchsideSetup.exe"
        with urllib.request.urlopen(OLD_SETUP_URL, timeout=40) as resp:
            require(resp.status == 200 and resp.geturl().startswith("https://"),
                    "Unexpected previous release response")
            payload = resp.read(OLD_SETUP_SIZE + 1)
        require(len(payload) == OLD_SETUP_SIZE, "Wrong size for published 0.4.17 Setup")
        setup.write_bytes(payload)
        require(digest(setup) == OLD_SETUP_SHA, "Previous Setup SHA-256 mismatch")
        print(f"Verified {PREVIOUS} Setup SHA-256 {OLD_SETUP_SHA}", flush=True)
        run_setup(setup, "install-0.4.17")


def restart_task():
    # Never substitute a direct launch. A stale process must not satisfy this test.
    ps(r"""
$name = 'Couchside Agent'
$exe=Join-Path $env:LOCALAPPDATA 'Couchside\agent\couchside-agent.exe'
$task=Get-ScheduledTask -TaskName $name
if ($task.Actions.Execute -ne $exe) { throw 'Unexpected scheduled action' }
$prior=@(Get-Process -Name 'couchside-agent' -ErrorAction SilentlyContinue)
if (!$prior.Count -or ($prior | Where-Object { $_.Path -ne $exe })) { throw 'Expected installed process only' }
Stop-ScheduledTask -TaskName $name
# Like Setup, handle a detached one-file child which Task Scheduler no longer owns.
Start-Sleep -Seconds 2
$left=@(Get-Process -Name 'couchside-agent' -ErrorAction SilentlyContinue)
if ($left.Count) {
    if ($left | Where-Object { $_.Path -ne $exe -or $_.Id -notin $prior.Id }) { throw 'Unexpected child process' }
    Write-Host "Stopping remaining verified agent processes after task stop: $($left.Count)"
    $left | Stop-Process -Force
}
$deadline = [DateTime]::UtcNow.AddSeconds(20)
while ((Get-ScheduledTask -TaskName $name).State -eq 'Running' -or
       (Get-Process -Name 'couchside-agent' -ErrorAction SilentlyContinue)) {
    if ([DateTime]::UtcNow -ge $deadline) { throw 'Old task or agent survived stop' }
    Start-Sleep -Milliseconds 250
}
Write-Host 'Confirmed no previous agent is running before restarting the scheduled task'
Start-ScheduledTask -TaskName $name
""")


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


def check_installed(local, port, token, version, expected_agent):
    require(digest(local / "agent/couchside-agent.exe") == expected_agent, "Agent payload mismatch")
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
            probe(port, token, local / "tls/cert.pem", version)
            break
        except (OSError, KeyError, RuntimeError):
            if time.monotonic() >= deadline:
                ps("Get-ScheduledTaskInfo -TaskName 'Couchside Agent' | Select-Object LastTaskResult")
                raise
            time.sleep(1)
    print(f"Verified {version} HTTP, authenticated TLS and UDP discovery on port {port}", flush=True)


def check_routes(port, token, cert):
    """Verify the loopback pairing page and authenticated read-only device routes."""
    import html
    import re
    import urllib.parse
    import qr

    conn = http.client.HTTPConnection(HOST, port, timeout=10)
    try:
        conn.request("GET", "/pair")
        response = conn.getresponse()
        require(response.status == 200, "Local pairing page unavailable")
        page = response.read().decode()
    finally:
        conn.close()
    url = html.unescape(re.search(r'<div class="url">([^<]+)</div>', page).group(1))
    base, _, fragment = url.partition("#")
    require(base == "https://couchside.tv/pair", "Unexpected destination")
    params = urllib.parse.parse_qs(fragment, strict_parsing=True)
    pem = cert.read_text(encoding="ascii")
    fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    require(params.get("token") == [token] and params.get("port") == [str(port)]
            and params.get("tlsport") == [str(port + 1)] and params.get("fp") == [fp],
            "Pairing link does not match the running service")
    expected = qr.build_qr(url)
    n = expected.get_module_count()
    rows = json.loads(re.search(r"var rows = (\[.*?\]);", page).group(1))
    require(rows == ["".join("1" if expected.is_dark(r, c) else "0" for c in range(n))
                     for r in range(n)], "QR matrix differs from pairing URL")
    ctx = ssl.create_default_context(cadata=pem)

    def read(path, method="GET", auth=True):
        conn = http.client.HTTPSConnection(HOST, port + 1, timeout=15, context=ctx)
        try:
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["Authorization"] = "Bearer " + token
            conn.request(method, path, b"{}" if method == "POST" else None, headers)
            response = conn.getresponse()
            require(response.status == (200 if auth else 401), "Unexpected status on " + path)
            return json.loads(response.read())
        finally:
            conn.close()

    path = "/api/utilities/openpuck/device/"
    read("/api/utilities", auth=False)
    read(path + "pairings", "POST", auth=False)
    entries = read("/api/utilities")["utilities"]
    require(any(e["id"] == "openpuck" and e["serial_guard"] and e["state"] == "no_board"
                for e in entries), "Unexpected device capabilities on empty runner")
    info = read(path + "inspect", "POST")
    require(not info["ok"] and "Connect exactly one OpenPuck" in info["error"],
            "Missing no-device guidance")
    pairs = read(path + "pairings", "POST")
    require(pairs["ok"] and not pairs["devices"] and pairs["expires_in"] == 120,
            "Unexpected pairing response")
    print("PASS verified QR, saved TLS fingerprint, access control, empty-device and pairing responses")


def main():
    runner_only()
    data = Path(os.environ["ProgramData"]) / "Couchside"
    local = Path(os.environ["LOCALAPPDATA"]) / "Couchside"
    require(not data.exists() and not local.exists(), "Found an existing Couchside installation")
    require(digest(SETUP) == "f15f35335b0b4c690f65922fc12437727a7c9612cbdee7f6d6bc79e819616d3e",
            "Unexpected Setup contents")
    candidate_agent = digest(AGENT)
    require(candidate_agent == "a2ce6f54d1fa4f970702d25f8a85e5623a8a1a6703a7e48b599badeb1a5c928c",
            "Unexpected agent contents")
    require(candidate_agent != OLD_AGENT_SHA, "Refusing to test a same-agent reinstall")
    print(f"Setup SHA-256 {digest(SETUP)}\nAgent SHA-256 {candidate_agent}", flush=True)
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
    install_previous()
    token = token_file.read_text(encoding="ascii")
    require(len(token) == 48, "Missing installation token")
    settings = json.loads(config.read_text(encoding="utf-8"))
    require(settings["port"] == 8787, "Incorrect default port")
    check_installed(local, 8787, token, PREVIOUS, OLD_AGENT_SHA)
    key = digest(local / "tls/key.pem")
    settings.update(port=PORT, test_preserve={"label": "Steam \u03bb", "flags": [True, False]})
    config.write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
    saved = digest(config)
    # Model a stale legacy duplicate without opening any additional port.
    ps("New-NetFirewallRule -DisplayName 'Couchside Agent' -Direction Inbound -Action Allow "
       "-Enabled False -Protocol TCP -LocalPort 8787 -Profile Private | Out-Null")
    run_setup(SETUP, "upgrade-0.4.18")
    for stage in ("upgrade", "scheduled task restart"):
        if stage == "scheduled task restart":
            restart_task()
        check_installed(local, PORT, token, CANDIDATE, candidate_agent)
        check_routes(PORT, token, local / "tls/cert.pem")
        require(digest(local / "tls/key.pem") == key, "Pairing TLS identity changed")
        require(token_file.read_text(encoding="ascii") == token and digest(config) == saved,
                "Existing token or config changed")
        print(f"Pairing and custom config retained after {stage}", flush=True)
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
    print(f"PASS {PREVIOUS} to {CANDIDATE}, saved port, pairing, task restart and uninstall")


if __name__ == "__main__":
    main()
