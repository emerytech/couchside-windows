"""Run the actual Windows bootloader resolver against synthetic CIM and PnP data.

No drive is mounted, device opened, firmware downloaded or board written.
"""
import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1] / "couchsided-win.py"
spec = importlib.util.spec_from_file_location("couchside_dfu_test", SOURCE)
agent = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = agent
spec.loader.exec_module(agent)

# Shadow only Windows data sources. Windows PowerShell executes the production
# query, association pipeline, traversal, regexes, output and error handling.
FIXTURES = r"""
$storage = 'USBSTOR\DISK&VEN_FIXTURE\9876543210ABCDEF&0'
$iface = 'USB\VID_239A&PID_0029&MI_00\7&89&0000'
$board = 'USB\VID_239A&PID_0029\0123456789afcdef'
function Get-CimInstance {
    param($ClassName, $Filter)
    if ($ClassName -ne 'Win32_LogicalDisk' -or $Filter -ne "DeviceID='Q:'") { throw 'drive' }
    [pscustomobject]@{ Kind = 'logical' }
}
function Get-CimAssociatedInstance {
    param([Parameter(ValueFromPipeline=$true)]$InputObject, $Association)
    process {
        if ($Association -eq 'Win32_LogicalDiskToPartition' -and $InputObject.Kind -eq 'logical') {
            [pscustomobject]@{ Kind = 'partition' }
        } elseif ($Association -eq 'Win32_DiskDriveToDiskPartition' -and $InputObject.Kind -eq 'partition') {
            if ($case -eq 'internal') { [pscustomobject]@{ PNPDeviceID = 'SCSI\DISK\0123456789ABCDEF' } }
            elseif ($case -ne 'missing') {
                [pscustomobject]@{ PNPDeviceID = $storage }
                if ($case -eq 'multiple') { [pscustomobject]@{ PNPDeviceID = $storage + '2' } }
            }
        } else { throw 'association' }
    }
}
function Get-PnpDeviceProperty {
    param($InstanceId,$KeyName)
    if ($KeyName -ne 'DEVPKEY_Device_Parent') { throw 'wrong property' }
    if ($InstanceId -eq $storage) {
        if ($case -eq 'direct') { $id = $board }
        elseif ($case -eq 'short') { $id = 'USB\VID_239A&PID_0029\1234' }
        elseif ($case -eq 'hub') { $id = 'USB\ROOT_HUB30\123' }
        else { $id = $iface }
    } elseif ($InstanceId -eq $iface -or $case -eq 'hub') { $id = $board }
    else { throw 'unexpected USB traversal' }
    [pscustomobject]@{ Data = $id }
}
"""


class DfuIdentity(unittest.TestCase):
    def test_selected_receiver_identity(self):
        for raw in ("0123456789afcdef", "0123456789AFCDEF"):
            self.assertEqual(agent._op_serial_from_device_id(raw), "FXB99602C8888")
        for bad in ("", "0123456789ABCDE", "0123456789ABCDEF0", "0123456789ABCDEZ", "0" * 16 + "\n"):
            with self.assertRaises(ValueError):
                agent._op_serial_from_device_id(bad)

    def test_invalid_mount_never_queries_powershell(self):
        with mock.patch.object(agent.sys, "platform", "win32"), \
                mock.patch.object(agent.subprocess, "check_output") as query:
            for bad in ("Q:", "Q:\\nested", "Q:/", "\\\\share\\Q\\", "Q':\\"):
                with self.assertRaises(ValueError):
                    agent._op_dfu_id(bad)
            query.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell required")
    def test_drive_identity_and_ambiguous_parent_rejection(self):
        command = subprocess.check_output

        def fixture(argv, **kwargs):
            self.assertEqual(argv[-2], "-Command")
            script = "$case = '" + case + "'\n" + FIXTURES + argv[-1]
            return command([*argv[:-1], script], **kwargs)

        with mock.patch.object(agent.subprocess, "check_output", side_effect=fixture):
            for case in ("direct", "composite", "internal", "multiple", "missing", "short", "hub"):
                with self.subTest(case=case):
                    if case in ("direct", "composite"):
                        self.assertEqual(agent._op_dfu_id("Q:\\"), "0123456789AFCDEF")
                    else:
                        with self.assertRaises(ValueError):
                            agent._op_dfu_id("Q:\\")


if __name__ == "__main__":
    unittest.main()
