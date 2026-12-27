"""Read-only projection of present local radio properties for the diagnostic ZIP."""
from __future__ import annotations

import re

# Numeric PnP keys also work when Windows leaves the symbolic names untranslated.
_RADIO_SET = "{A92F26CA-EDA7-4B1D-9DB2-27B68AA5A2EB}"
_RADIO_PROPERTIES = {
    "mfg": (2, "RadioManufacturer", 65535),
    "lmpVersion": (4, "RadioLmpVersion", 255),
    "lmpSubversion": (5, "RadioLmpSubversion", 65535),
    "hciVersion": (6, "RadioHciVersion", 255),
    "hciRevision": (7, "RadioHciRevision", 65535),
}
_DEVICE_PROPERTIES = {"hardware": "HardwareIds", "present": "IsPresent", "problem": "ProblemCode",
                      "driver_provider": "DriverProvider", "driver_version": "DriverVersion",
                      "driver_date": "DriverDate"}
SOURCES = {name: f"{_RADIO_SET} {pid}" for name, (pid, _, _) in _RADIO_PROPERTIES.items()}
SOURCES.update({name: "DEVPKEY_Device_" + prop for name, prop in _DEVICE_PROPERTIES.items()})
_RULE = "linux/v6.12/drivers/bluetooth/btusb.c#btusb_setup_csr"
_VERSIONS = ("1.0b", "1.1", "1.2", "2.0", "2.1", "3.0", "4.0", "4.1", "4.2",
             "5.0", "5.1", "5.2", "5.3", "5.4", "6.0", "6.1", "6.2")
_LIMITS = ((0x034e, 1), (0x0529, 2), (0x0c5c, 3), (0x1899, 4), (0x22bb, 6))

# No raw IDs, even on the pipe from PowerShell. Keep placeholders until each
# adapter's independent CIM job finishes. A later timeout preserves prior rows.
_QUERY = r'''
$selected='__SELECTED__'
$keys=@(__KEYS__)
$radioRows=@()
$tasks=@()
$byInstance=@{}
function RadioSnapshot($stage) {
 [Console]::WriteLine((@{stage=$stage; radios=$radioRows} | ConvertTo-Json -Depth 7 -Compress))
 [Console]::Out.Flush()
}
function ErrorState($err) {
 if($err.CategoryInfo.Category -in 'PermissionDenied','SecurityError' -or
    $err.Exception.HResult -eq -2147024891) {return 'access_denied'}
 return 'read_failed'
}
function RelatedRadio($id) {
 $seen=@{}
 for($i=0;$i -lt 16 -and $id -and !$seen.ContainsKey($id);$i++){
  if($byInstance.ContainsKey($id)){return $byInstance[$id]}
  $seen[$id]=$true
  $id=(Get-PnpDeviceProperty -InstanceId $id -KeyName 'DEVPKEY_Device_Parent' -ErrorAction Stop).Data
 }
}
try {$nodes=@(Get-PnpDevice -Class Bluetooth -PresentOnly -ErrorAction Stop)}
catch {
 if($_.FullyQualifiedErrorId -like 'CmdletizationQuery_NotFound*,Get-PnpDevice'){
  RadioSnapshot 'complete'
  return
 }
 [Console]::WriteLine((@{stage='enumeration';error=(ErrorState $_);radios=@()} | ConvertTo-Json -Compress))
 return
}
foreach($n in $nodes){
 $id=[string]$n.InstanceId
 if($id -match '^(BTH|BTHLE|BTHENUM|BTHLEDEVICE|BTHHFENUM)\\' -or $id -notmatch '^[A-Z0-9_]{1,24}\\'){continue}
 $bus=$id.Split('\')[0].ToUpperInvariant()
 $sha=[Security.Cryptography.SHA256]::Create()
 try{$digest=$sha.ComputeHash([Text.Encoding]::UTF8.GetBytes("RemoteMic radio node v1|"+$id.ToUpperInvariant()))}
 finally{$sha.Dispose()}
 $row=@{ref=([BitConverter]::ToString($digest)).Replace('-','').ToLower().Substring(0,12);
        bus=$bus; status=[string]$n.Status; state='pending'; fields=@{}; selected='unknown'}
 $radioRows+= $row
 $byInstance[$id]=$row
 try{$job=Get-PnpDeviceProperty -InstanceId $id -KeyName $keys -AsJob -ErrorAction Stop
     $tasks+=@{job=$job; row=$row; instance=$id}}
 catch{$row.state=ErrorState $_}
}
RadioSnapshot 'enumerated'
while($tasks.Count -gt 0){
 $pending=@()
 $updated=$false
 foreach($task in $tasks){
  $job=$task.job; $row=$task.row
  if($job.State -in 'NotStarted','Running','Blocked'){ $pending+=$task;continue }
  $errs=@()
  $props=@(Receive-Job $job -ErrorAction SilentlyContinue -ErrorVariable errs)
  $row.state=if($errs.Count){ErrorState $errs[0]}elseif($job.State -eq 'Completed'){'read'}else{'read_failed'}
  foreach($p in $props){
   if([string]$p.DeviceID -ne $task.instance){$row.fields=@{};$row.state='identity_conflict';break}
   if($null -eq $p.Data -or $p.Type -eq 'Empty'){continue}
   $name=if([string]$p.Key -like '{A92F26CA-EDA7-4B1D-9DB2-27B68AA5A2EB} *'){[string]$p.Key}else{[string]$p.KeyName}
   switch -Regex ($name){
    '^DEVPKEY_Device_HardwareIds$' {
     $tuples=@(foreach($idText in $p.Data){
        if($idText -match '^USB\\VID_([0-9a-f]{4})&PID_([0-9a-f]{4})(?:&REV_([0-9a-f]{4}))?(?=&|$)'){
        ($Matches[1]+':'+$Matches[2]+':'+$Matches[3]).ToUpperInvariant()
       }
     }); $row.fields.hardware=@($tuples | Select-Object -Unique); break
    }
    '^DEVPKEY_Device_DriverDate$' { if($p.Data -is [datetime]){$row.fields.driver_date=$p.Data.ToString('yyyy-MM-dd')};break }
    '^DEVPKEY_Device_DriverVersion$' {if([string]$p.Data -match '^[0-9.]{1,64}$'){$row.fields.driver_version=[string]$p.Data};break}
    '^DEVPKEY_Device_DriverProvider$' {if([string]$p.Data -match '^[\p{L}\p{N} .,()&_-]{1,96}$'){$row.fields.driver_provider=[string]$p.Data};break}
    '^DEVPKEY_Device_IsPresent$' {if($p.Data -is [bool]){$row.fields.present=$p.Data};break}
    '^DEVPKEY_Device_ProblemCode$' {$row.fields.problem=[long]$p.Data;break}
    __FIRMWARE__
   }
  }
  Remove-Job -Job $job -ErrorAction SilentlyContinue
  $updated=$true
 }
 $tasks=$pending
 if($updated){RadioSnapshot 'properties'}
 if($tasks.Count){Start-Sleep -Milliseconds 40}
}
if($selected){
 $proven=@()
 foreach($n in $nodes){
  if($n.InstanceId -notmatch '^BTH(LE|ENUM)\\'){continue}
  try{
   $container=(Get-PnpDeviceProperty -InstanceId $n.InstanceId -KeyName DEVPKEY_Device_ContainerId -ErrorAction Stop).Data
   if($container -and (Ref $container 64) -eq $selected){
    $parent=RelatedRadio $n.InstanceId
    if(!$parent){$proven+='unknown'}else{$proven+=$parent.ref}
   }
  }catch{$proven+='unknown'}
 }
 $refs=@($proven | Select-Object -Unique)
 if($refs.Count -eq 1 -and $refs[0] -ne 'unknown'){
  foreach($row in $radioRows){if($row.ref -eq $refs[0]){$row.selected='present_pnp_ancestor'}}
 }
}
RadioSnapshot 'complete'
'''


def query(entity=""):
    from .remote_selection import valid_key
    keys = ",".join(f"'{key}'" for key in SOURCES.values())
    reads = []
    for name, (pid, symbolic, _) in _RADIO_PROPERTIES.items():
        pattern = rf"^(?:\{{A92F26CA-EDA7-4B1D-9DB2-27B68AA5A2EB\}} {pid}|DEVPKEY_Bluetooth_{symbolic})$"
        reads.append(f"'{pattern}' {{$row.fields.{name}=[long]$p.Data;break}}")
    return _QUERY.replace("__SELECTED__", entity if valid_key(entity) else "").replace(
        "__KEYS__", keys).replace("__FIRMWARE__", "\n".join(reads))


def csr_check(bus, ids, values):
    if bus != "USB" or (ids and (ids[0], ids[1]) != ("0A12", "0001")):
        return {"state": "not_applicable"}
    if not ids or ids[2] is None or any(key not in values for key in _RADIO_PROPERTIES):
        return {"state": "insufficient_data"}
    mfg, hci, rev = (values[key] for key in ("mfg", "hciVersion", "hciRevision"))
    sub = values["lmpSubversion"]
    reasons = []
    if mfg != 10:
        reasons.append("manufacturer_not_10")
    if rev != sub:
        reasons.append("hci_revision_differs_from_lmp_subversion")
    for ceiling, version in _LIMITS:
        if sub <= ceiling and hci > version:
            reasons.append(f"lmp_subversion_le_{ceiling:04X}_and_hci_gt_{version}")
            break
    if ids[2] == "0134" and sub == 0x0c5c and hci == 3:
        reasons.append("rev_0134_subversion_0C5C_hci_3")
    return {"state": "matched" if reasons else "no_known_match", "reasons": reasons}


def project(snapshot):
    outcome = snapshot.get("error") or ("read" if snapshot.get("stage") == "complete" else "read_failed")
    result = {"state": outcome, "source": "Windows present PnP devices", "properties": SOURCES,
              "identity_source": SOURCES["hardware"], "status_source": "Get-PnpDevice",
              "csr_rule": _RULE, "radios": []}
    for raw in snapshot.get("radios", []):
        state = raw["state"]
        missing = {"read": "missing", "pending": outcome if outcome != "read" else "read_failed"}.get(state, state)
        values = dict(raw["fields"])
        states = {k: "read" if k in values else missing for k in SOURCES}
        for k, (_, _, maximum) in _RADIO_PROPERTIES.items():
            if k in values and (type(values[k]) is not int or not 0 <= values[k] <= maximum):
                states[k] = "invalid"
                del values[k]
        tuples = {tuple(s.split(":")) for s in values.pop("hardware", []) if
                  re.fullmatch(r"[0-9A-F]{4}:[0-9A-F]{4}:(?:[0-9A-F]{4})?", s)}
        pairs = {t[:2] for t in tuples}
        revisions = {t[2] for t in tuples if t[2]}
        ids = None
        if len(pairs) == 1 and len(revisions) <= 1:
            ids = (*next(iter(pairs)), next(iter(revisions), None))
            values.update(vid=ids[0], pid=ids[1])
            if ids[2] is not None:
                values["usb_rev"] = ids[2]
        elif tuples:
            states["hardware"] = "conflict"
        for key in ("vid", "pid", "usb_rev"):
            states[key] = "read" if key in values else ("not_applicable" if raw["bus"] != "USB"
                          else "missing" if states["hardware"] == "read" else states["hardware"])
        for label, major, minor in (("hci", "hciVersion", "hciRevision"), ("lmp", "lmpVersion", "lmpSubversion")):
            if major in values and minor in values:
                values[label] = f"{values[major]}.{values[minor]}"
        version = values.get("lmpVersion")
        if version is not None:
            values["reported_bluetooth"] = _VERSIONS[version] if version < len(_VERSIONS) else "unknown"
        result["radios"].append({"ref": raw["ref"], "bus": raw["bus"], "pnp_status": raw["status"],
                                 "selected_relation": raw["selected"], "values": values, "fields": states,
                                 "csr": csr_check(raw["bus"], ids, values)})
        if result["state"] == "read" and (state != "read" or any(
                key not in values for key in _RADIO_PROPERTIES)
                or (raw["bus"] == "USB" and states["usb_rev"] != "read")):
            result["state"] = "partial"
    return result
