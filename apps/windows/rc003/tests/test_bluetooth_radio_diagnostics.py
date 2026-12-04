import json
import subprocess
import unittest
from unittest import mock

from ovb_rc003 import bluetooth_radio_diagnostics as radio
from ovb_rc003 import chromecast_diagnostics_windows as env


def sample(hci=14, sub=513, hardware=None, **values):
    fields = dict(mfg=10, hciVersion=hci, lmpVersion=hci, hciRevision=sub, lmpSubversion=sub,
                  hardware=["0A12:0001:8891", "0A12:0001:"] if hardware is None else hardware)
    fields.update(values)
    return dict(ref="0123456789ab", bus="USB", status="OK", selected="unknown", state="read", fields=fields)


def projected(*rows, **snapshot):
    return radio.project(dict(stage="complete", radios=rows, **snapshot))


class FirmwareEvidenceTests(unittest.TestCase):
    def test_actual_cases_and_individual_rules(self):
        cases = [(sample(), "matched", "lmp_subversion_le_034E_and_hci_gt_1"),
                 (sample(6, 8891), "no_known_match", None),
                 (sample(3, 0xc5c, ["0A12:0001:0134"]), "matched", "rev_0134_subversion_0C5C_hci_3"),
                 (sample(6, 8891, mfg=9), "matched", "manufacturer_not_10"),
                 (sample(6, 8891, hciRevision=0), "matched", "hci_revision_differs_from_lmp_subversion"),
                 (sample(6, 8891, ["8087:0033:0001"]), "not_applicable", None)]
        for row, state, reason in cases:
            with self.subTest(state=state, reason=reason):
                decision = projected(row)["radios"][0]["csr"]
                self.assertEqual(decision["state"], state)
                if reason:
                    self.assertIn(reason, decision["reasons"])
        values = projected(sample())["radios"][0]["values"]
        self.assertEqual((values["hci"], values["lmp"], values["usb_rev"], values["reported_bluetooth"]),
                         ("14.513", "14.513", "8891", "6.0"))

    def test_every_threshold_at_equal_and_above(self):
        for sub, major in radio._LIMITS:
            for hci, expected in ((major, "no_known_match"), (major + 1, "matched")):
                self.assertEqual(projected(sample(hci, sub))["radios"][0]["csr"]["state"], expected)

    def test_missing_conflicts_and_other_adapter_survive_timeout_or_cancel(self):
        for error in ("query_cancelled", "query_timeout", "query_failed"):
            unfinished = sample()
            unfinished.update(state="pending", fields={})
            a, b = projected(unfinished, sample(), error=error)["radios"]
            self.assertEqual((a["fields"]["mfg"], a["csr"]["state"]), (error, "insufficient_data"))
            self.assertEqual(b["csr"]["state"], "matched")
        for hardware in (["0A12:0001:"], ["0A12:0001:8891","0A12:0001:0100"], ["0A12:0001:", "1234:ABCD:"]):
            self.assertEqual(projected(sample(hardware=hardware))["radios"][0]["csr"]["state"], "insufficient_data")
        old = sample(6, 8891)
        old.update(state="access_denied")
        del old["fields"]["mfg"]
        item = projected(old)["radios"][0]
        self.assertEqual((item["fields"]["mfg"], item["values"]["lmp"], item["csr"]["state"]),
                         ("access_denied", "6.8891", "insufficient_data"))
        self.assertEqual(projected(sample(255, 10000))["radios"][0]["values"]["reported_bluetooth"], "unknown")

    def test_cancelled_child_retains_its_last_safe_snapshot(self):
        process = mock.Mock(returncode=1)
        process.communicate.return_value = (b'{"stage":"enumerated","radios":[]}\n', None)
        with mock.patch.object(env, "_closing", False), mock.patch.object(env.subprocess,"Popen",return_value=process):
            def killed(*args, **kwargs):
                env._closing = True
                return b'{"stage":"enumerated","radios":[]}\n',None
            process.communicate.side_effect = killed
            result = env.radio_snapshot()
        self.assertEqual(result["state"], "query_cancelled")
        with mock.patch.object(env, "_environment", side_effect=subprocess.TimeoutExpired("private", 8)):
            self.assertEqual(env.radio_snapshot()["state"], "query_timeout")

    def test_powershell_projection_associates_two_radios_and_drops_private_ids(self):
        entity = env.remote_selection.container_key("11111111-2222-3333-4444-555555555555")
        fixture = r'''
function Get-PnpDevice {
 foreach($id in @('USB\VID_0A12&PID_0001\PRIVATE_ONE','USB\VID_8087&PID_0040\PRIVATE_TWO','BTHLE\PRIVATE_REMOTE')){
  [pscustomobject]@{Class='Bluetooth'; InstanceId=$id;Status='OK'}
 }
}
function Get-PnpDeviceProperty($InstanceId,$KeyName,[switch]$AsJob){
 if(!$AsJob){
  if($KeyName -eq 'DEVPKEY_Device_ContainerId'){return [pscustomobject]@{Data=[guid]'11111111-2222-3333-4444-555555555555'}}
  if($InstanceId -like 'BTHLE*'){return [pscustomobject]@{Data='USB\VID_8087&PID_0040\PRIVATE_TWO'}}
 }
 [pscustomobject]@{State='Completed'; Device=$InstanceId}
}
function Receive-Job($job){
 $intel=($job.Device -match '8087')
 $id=if($intel){'USB\VID_8087&PID_0040&REV_0001'}else{'USB\VID_0A12&PID_0001&REV_8891'}
 [pscustomobject]@{DeviceID=$job.Device;KeyName='DEVPKEY_Device_HardwareIds';Data=@($id);Type='StringList'}
 foreach($prop in @(2,4,5,6,7)){
  $value=@{2=10;4=14;5=513;6=14;7=513}[$prop]
  if($intel){$value+=1}
  [pscustomobject]@{DeviceID=$job.Device;Key=('{A92F26CA-EDA7-4B1D-9DB2-27B68AA5A2EB} '+$prop);KeyName='localized';Data=$value;Type='UInt16'}
 }
}
function Remove-Job($Job){}
'''
        snapshot = env._environment(fixture + env._QUERY_PREFIX + radio.query(entity), timeout=8, snapshots=True)
        rows = radio.project(snapshot)["radios"]
        self.assertEqual([r["csr"]["state"] for r in rows], ["matched","not_applicable"])
        self.assertEqual([r["selected_relation"] for r in rows], ["unknown","present_pnp_ancestor"])
        self.assertEqual(rows[1]["values"]["hci"], "15.514")
        self.assertNotIn("PRIVATE", json.dumps(snapshot))
        crossed = fixture.replace("DeviceID=$job.Device;Key=", "DeviceID='OTHER_PRIVATE';Key=")
        snapshot = env._environment(crossed + env._QUERY_PREFIX + radio.query(), timeout=8, snapshots=True)
        for row in radio.project(snapshot)["radios"]:
            self.assertEqual((row["fields"]["mfg"], row["csr"]["state"]), ("identity_conflict","insufficient_data"))
            self.assertNotIn("vid", row["values"])
