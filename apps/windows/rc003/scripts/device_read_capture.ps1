# Companion of collect-device-read-report.cmd, never loaded by the client.
# Capture artifacts are private. Only validated, closed files enter the ZIP.
function Initialize-HangCapture {
    $manifest=Get-Content -LiteralPath (Join-Path $script:ReportTools 'device_read_capture_tools.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $script:StackTool=Join-Path $script:ReportTools 'py-spy.exe'
    if ((Get-FileHash -LiteralPath $script:StackTool -Algorithm SHA256).Hash -ine $manifest.binary_sha256) { throw 'Diagnostic tool hash mismatch' }
    if (-not ('RemoteMicHangCapture' -as [type])) { Add-Type -Path (Join-Path $script:ReportTools 'device_read_capture.cs') }
    $script:CaptureRoot=Join-Path $env:REMOTE_MIC_REPORT_WORK 'capture'
    [IO.Directory]::CreateDirectory($script:CaptureRoot) | Out-Null
    $script:CaptureSequence=0; $script:CaptureTargets=@{}; $script:ModuleHashes=@{}
}
function Register-CaptureArtifact($Path,$Kind,$Scope) {
    $file=Get-Item -LiteralPath $Path
    if ($file.DirectoryName -ine $script:CaptureRoot -or $file.Length -eq 0) { throw 'Invalid diagnostic artifact' }
    $row=[ordered]@{file=$file.Name;kind=$Kind;scope=$Scope;bytes=$file.Length;sha256=(Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash}
    [IO.File]::AppendAllText((Join-Path $env:REMOTE_MIC_REPORT_WORK 'capture-manifest.jsonl'),(($row | ConvertTo-Json -Compress)+"`n"),(New-Object Text.UTF8Encoding($false)))
    return [pscustomobject]$row
}
function Write-CaptureJson($Name,$Data,$Kind,$Scope) {
    $path=Join-Path $script:CaptureRoot $Name
    [IO.File]::WriteAllText($path,(ConvertTo-Json -InputObject $Data -Depth 18),(New-Object Text.UTF8Encoding($false)))
    return Register-CaptureArtifact $path $Kind $Scope
}
function Safe-ModulePath($Path,$Exe) {
    $app=[IO.Path]::GetDirectoryName($Exe).TrimEnd('\')+'\'
    $windows=$env:SystemRoot.TrimEnd('\')+'\'
    if ($Path.StartsWith($app,[StringComparison]::OrdinalIgnoreCase)) { return '[APP]\'+$Path.Substring($app.Length) }
    if ($Path.StartsWith($windows,[StringComparison]::OrdinalIgnoreCase)) { return '[WINDOWS]\'+$Path.Substring($windows.Length) }
    return '[OTHER]\'+[IO.Path]::GetFileName($Path)
}
function Read-ScanDependencies($Runtime) {
    $r=[ordered]@{state='success';files=@();missing=@();errors=@()}
    $required=@('python312.dll','_asyncio.pyd','_socket.pyd','_overlapped.pyd','base_library.zip',
        'winrt\_winrt.cp312-win_amd64.pyd','winrt\_winrt_windows_devices_bluetooth.cp312-win_amd64.pyd',
        'winrt\_winrt_windows_devices_bluetooth_genericattributeprofile.cp312-win_amd64.pyd',
        'winrt\_winrt_windows_devices_enumeration.cp312-win_amd64.pyd',
        'winrt\_winrt_windows_storage_streams.cp312-win_amd64.pyd',
        'winrt\_winrt_windows_foundation.cp312-win_amd64.pyd',
        'winrt\_winrt_windows_foundation_collections.cp312-win_amd64.pyd')
    foreach ($relative in $required) { if (-not (Test-Path -LiteralPath (Join-Path $Runtime $relative) -PathType Leaf)) {$r.missing+=$relative} }
    $files=@(Get-ChildItem -LiteralPath $Runtime -File -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^(python312\.dll|base_library\.zip|_[a-z0-9_]+\.pyd|lib(?:ssl|crypto).+\.dll)$' })
    foreach ($folder in @('winrt','ovb_rc003','shiboken6')) {
        $path=Join-Path $Runtime $folder
        if (Test-Path -LiteralPath $path) { $files+=@(Get-ChildItem -LiteralPath $path -File -Recurse | Where-Object Extension -in @('.pyd','.dll')) }
    }
    foreach ($pattern in @('PySide6\QtCore.pyd','PySide6\Qt6Core.dll')) { $path=Join-Path $Runtime $pattern;if(Test-Path -LiteralPath $path){$files+=Get-Item -LiteralPath $path} }
    foreach ($file in @($files | Sort-Object FullName -Unique)) {
        try {
            $r.files+=[pscustomobject]@{file=$file.FullName.Substring($Runtime.Length).TrimStart('\');bytes=$file.Length;
                sha256=(Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash;file_version=$file.VersionInfo.FileVersion}
        } catch { $r.errors+=@(Safe-Error $_.Exception) }
    }
    if ($r.errors.Count -or $r.missing.Count) {$r.state='incomplete'}
    return [pscustomobject]$r
}
function Capture-ScanSample([uint32]$TargetPid,$Exe,$Scope,[long]$Elapsed,$Owned,[IntPtr]$Job) {
    $script:CaptureSequence++
    $prefix=('{0}-{1:d2}' -f $Scope,$script:CaptureSequence)
    $r=[ordered]@{state='running';scope=$Scope;pid=$TargetPid;observed_at=[DateTimeOffset]::Now.ToString('o');elapsed_ms=$Elapsed;owned=[bool]$Owned;artifacts=@()}
    $process=$null
    try {
        $process=Get-Process -Id $TargetPid -ErrorAction Stop
        $started=$process.StartTime.ToUniversalTime().Ticks
        if (-not [RemoteMicHangCapture]::Matches($TargetPid,$Exe,$started)) {$r.state='target_changed_or_exited';return [pscustomobject]$r}
        $r.started_at=$process.StartTime.ToUniversalTime().ToString('o')
        $r.cpu_ms=[long]$process.TotalProcessorTime.TotalMilliseconds;$r.private_bytes=$process.PrivateMemorySize64
        $threads=@($process.Threads);$r.thread_count=$threads.Count
        $targetKey=([string]$TargetPid+':'+[string]$started)
        if (-not $script:CaptureTargets.ContainsKey($targetKey)) { $script:CaptureTargets[$targetKey]=@{small=$false;heap=$false} }
        $target=$script:CaptureTargets[$targetKey]
        # Preserve native registers/stacks before attempting a higher-level read.
        $heap=($Owned -and $Elapsed -ge 5000 -and -not $target.heap)
        if (-not $target.small -or $heap) {
            $dumpPath=Join-Path $script:CaptureRoot ($prefix+$(if($heap){'-heap.dmp'}else{'-threads.dmp'}))
            $drive=New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($dumpPath))
            if ($heap -and $drive.AvailableFreeSpace -lt 1073741824) {$r.dump=[ordered]@{state='insufficient_disk_space';required_free_bytes=1073741824}}
            else {
                $dump=[RemoteMicHangCapture]::Dump($TargetPid,$Exe,$started,$dumpPath,$heap)
                $r.dump=[ordered]@{state=$dump.state;winerror=$dump.winerror;elapsed_ms=$dump.elapsedMs;heap=$heap;bytes=$dump.bytes}
                if($dump.state -eq 'success') {
                    $r.artifacts+=Register-CaptureArtifact $dumpPath 'minidump' $Scope
                    $target.small=$true;if($heap){$target.heap=$true}
                }
            }
        }
        $stack=[RemoteMicHangCapture]::Stack($script:StackTool,$TargetPid,$Exe,$started,$Job,[bool]$Owned,3000)
        $r.stack=[ordered]@{state=$stack.state;native=[bool]$Owned;nonblocking=(-not $Owned);exit_code=$stack.exitCode;winerror=$stack.winerror;elapsed_ms=$stack.elapsedMs;truncated=$stack.truncated}
        if ($stack.state -eq 'success' -and -not $stack.truncated) {
            try {
                $parsed=$stack.stdout | ConvertFrom-Json
                $traces=@($parsed)
                if ($traces.Count -eq 0 -or @($traces | Where-Object { $_.pid -ne $TargetPid -or @($_.frames).Count -eq 0 }).Count) {throw 'Invalid stack target or frames'}
                $r.stack.threads=$traces.Count
                $r.artifacts+=Write-CaptureJson ($prefix+'-stack.json') $traces 'stack' $Scope
            } catch {$r.stack.state='invalid_stack';$r.stack.errors=@(Safe-Error $_.Exception)}
        }
        if ($stack.stderr) {
            # Tool error text may contain paths: keep only in the explicitly private ZIP.
            $errorPath=Join-Path $script:CaptureRoot ($prefix+'-stack-error.txt')
            [IO.File]::WriteAllText($errorPath,$stack.stderr,(New-Object Text.UTF8Encoding($false)))
            $r.artifacts+=Register-CaptureArtifact $errorPath 'stack_error_private' $Scope
        }
        $modules=[RemoteMicHangCapture]::Modules($TargetPid,$Exe,$started)
        $tcp=[RemoteMicHangCapture]::Tcp($TargetPid,$Exe,$started)
        $moduleRows=@()
        foreach ($module in $modules.modules) {
            $row=[ordered]@{file=(Safe-ModulePath $module.path $Exe);base=('0x{0:x}' -f $module.baseAddress);mapped_bytes=$module.bytes}
            try {
                if (-not $script:ModuleHashes.ContainsKey($module.path)) {
                    $f=Get-Item -LiteralPath $module.path
                    $script:ModuleHashes[$module.path]=[pscustomobject]@{bytes=$f.Length;sha256=(Get-FileHash -LiteralPath $module.path -Algorithm SHA256).Hash;version=$f.VersionInfo.FileVersion}
                }
                $row.file_info=$script:ModuleHashes[$module.path]
            } catch {$row.errors=@(Safe-Error $_.Exception)}
            $moduleRows+=[pscustomobject]$row
        }
        $r.module_state=$modules.state;$r.module_error=$modules.winerror
        $waits=@()
        foreach ($thread in @($threads | Select-Object -First 8)) {$waits+=[RemoteMicHangCapture]::Wait([uint32]$thread.Id,300)}
        $r.wait_threads_checked=$waits.Count;$r.wait_threads_omitted=[Math]::Max(0,$threads.Count-$waits.Count)
        $r.artifacts+=Write-CaptureJson ($prefix+'-native.json') ([ordered]@{pid=$TargetPid;started_at=$r.started_at;module_state=$modules.state;module_error=$modules.winerror;
            modules=$moduleRows;waits=$waits;loopback_tcp=$tcp;wait_scope='first_eight_threads_no_object_names';native_symbol_limit='export_names_may_be_approximate_without_matching_PDB'}) 'native_metadata' $Scope
        $r.state=if($r.stack.state -eq 'success'){'captured'}else{'partial'}
    } catch {$r.state='capture_failed';$r.errors=@(Safe-Error $_.Exception)}
    finally {if($null -ne $process){$process.Dispose()}}
    return [pscustomobject]$r
}
function Watch-LiveScan($Exe,$ApplicationRecord) {
    $r=[ordered]@{state='watching';samples=@();scan_processes=@();watch_ms=0;errors=@()}
    $ApplicationRecord.live_capture=$r;Save-Step $ApplicationRecord
    $parents=@();$helperJob=[RemoteMicReportChild]::NewCaptureJob()
    try {
        if($helperJob -eq [IntPtr]::Zero){throw 'Cannot create profiler cleanup guard'}
        $contextPath=Join-Path $env:REMOTE_MIC_REPORT_WORK 'context.json'
        if(Test-Path -LiteralPath $contextPath) {
            $context=Get-Content -LiteralPath $contextPath -Raw -Encoding UTF8 | ConvertFrom-Json
            foreach ($item in @($context.main_processes)) {
                try {
                    $p=Get-Process -Id $item.pid -ErrorAction Stop
                    if ($p.Path -ieq $Exe) {$parents+=[uint32]$p.Id}
                } catch {}
            }
        }
        if($parents.Count -eq 0){$r.state='no_matching_main_window';return [pscustomobject]$r}
        $filter=(@($parents | Select-Object -Unique | ForEach-Object {'ParentProcessId='+$_}) -join ' OR ')
        $watch=[Diagnostics.Stopwatch]::StartNew();$seen=@{};$firstSeen=$null
        while($watch.ElapsedMilliseconds -lt 25000) {
            $children=@(Get-CimInstance Win32_Process -Filter $filter -OperationTimeoutSec 2)
            foreach($child in $children) {
                if($child.ExecutablePath -ine $Exe -or [string]$child.CommandLine -notmatch '(?:^|\s)--list-remote-devices(?:\s|$)'){continue}
                $key=[string]$child.ProcessId
                if(-not $seen.ContainsKey($key)) {
                    if($seen.Count -ge 2){continue}
                    $seen[$key]=@{at=$watch.ElapsedMilliseconds;count=0}
                    $r.scan_processes+=[pscustomobject]@{pid=$child.ProcessId;parent_pid=$child.ParentProcessId;started_at=$child.CreationDate.ToString('o')}
                    if($null -eq $firstSeen){$firstSeen=$watch.ElapsedMilliseconds}
                }
                $entry=$seen[$key];$elapsed=$watch.ElapsedMilliseconds-$entry.at
                if($entry.count -lt 3 -and $elapsed -ge @(0,3000,6500)[$entry.count]) {
                    $entry.count++
                    $r.samples+=Capture-ScanSample ([uint32]$child.ProcessId) $Exe 'original_gui_child' $elapsed $false $helperJob
                    Save-Step $ApplicationRecord
                }
            }
            if($null -ne $firstSeen -and $watch.ElapsedMilliseconds-$firstSeen -ge 11000){break}
            Start-Sleep -Milliseconds 200
        }
        $r.watch_ms=$watch.ElapsedMilliseconds
        $r.state=if($r.scan_processes.Count){'finished'}else{'no_scan_observed'}
    } catch {$r.state='watch_failed';$r.errors=@(Safe-Error $_.Exception)}
    finally {[RemoteMicReportChild]::CloseCaptureJob($helperJob)}
    return [pscustomobject]$r
}
function Read-CaptureEnvironment($Exe) {
    $r=[ordered]@{state='success';security_products=@();relevant_events=@();event_queries=@();runtime_overrides=@();checks=@();environment_scope='collector_inherited_environment_not_original_process'}
    try {
        $r.security_products=@(Get-CimInstance -Namespace root/SecurityCenter2 -ClassName AntiVirusProduct -OperationTimeoutSec 3 |
            ForEach-Object {[pscustomobject]@{name=$_.displayName;state=$_.productState}})
    } catch {$r.security_products_state='unavailable';$r.security_products_errors=@(Safe-Error $_.Exception)}
    foreach($name in @('__COMPAT_LAYER','PYTHONHOME','PYTHONPATH','_PYI_ARCHIVE_FILE','_PYI_APPLICATION_HOME_DIR','REMOTE_MIC_ISOLATED_TEST','QT_QPA_PLATFORM','_NT_SYMBOL_PATH')) {
        $value=[Environment]::GetEnvironmentVariable($name)
        if($value){$r.runtime_overrides+=[pscustomobject]@{name=$name;present=$true}}
    }
    $since=[DateTime]::Now.AddMinutes(-20)
    foreach($channel in @('Microsoft-Windows-CodeIntegrity/Operational','Microsoft-Windows-AppLocker/EXE and DLL','Microsoft-Windows-Windows Defender/Operational')) {
        $query=[ordered]@{channel=$channel;state='running';checked=0;matched=0}
        try {
            $events=@(Get-WinEvent -FilterHashtable @{LogName=$channel;StartTime=$since} -MaxEvents 100 -ErrorAction Stop)
            foreach($event in $events) {
                $query.checked++;$xml=[xml]$event.ToXml();$fields=@($xml.Event.EventData.Data | ForEach-Object {[string]$_.'#text'})
                if(@($fields | Where-Object {$_ -and $_.IndexOf([IO.Path]::GetDirectoryName($Exe),[StringComparison]::OrdinalIgnoreCase) -ge 0}).Count) {
                    $query.matched++
                    $codes=@();$moduleFiles=@()
                    foreach($data in @($xml.Event.EventData.Data)) {
                        $value=[string]$data.'#text'
                        if($data.Name -match '^(?:Status|StatusCode|Error|ErrorCode|ResultCode|HRESULT)$' -and $value -match '^(?:0x[0-9a-fA-F]{1,8}|-?\d{1,10})$') {
                            $codes+=[pscustomobject]@{name=[string]$data.Name;value=$value}
                        }
                        if($value -and $value.IndexOf([IO.Path]::GetDirectoryName($Exe),[StringComparison]::OrdinalIgnoreCase) -ge 0) {
                            $leaf=[IO.Path]::GetFileName($value)
                            if($leaf -match '^[A-Za-z_0-9.-]{1,128}\.(?:dll|pyd|exe|zip)$'){$moduleFiles+=$leaf}
                        }
                    }
                    $r.relevant_events+=[pscustomobject]@{channel=$channel;id=$event.Id;time=$event.TimeCreated.ToString('o');record_id=$event.RecordId;codes=$codes;files=@($moduleFiles | Select-Object -Unique)}
                }
            }
            $query.state='success';$query.sample_limit=100
        } catch {
            $query.state=if($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*'){'no_matching_events'}else{'unavailable'}
            $query.errors=@(Safe-Error $_.Exception)
        }
        $r.event_queries+=[pscustomobject]$query
    }
    # Check only diagnostic work-directory access. Never write the client directory.
    $test=Join-Path $env:REMOTE_MIC_REPORT_WORK ('io-'+[guid]::NewGuid().ToString('N'))
    try {[IO.File]::WriteAllText($test,'diagnostic');$r.checks+=[pscustomobject]@{name='temporary_file_roundtrip';success=([IO.File]::ReadAllText($test) -eq 'diagnostic')}}
    catch {$r.checks+=[pscustomobject]@{name='temporary_file_roundtrip';success=$false;errors=@(Safe-Error $_.Exception)}}
    finally {if(Test-Path -LiteralPath $test){Remove-Item -LiteralPath $test -Force}}
    $r.event_limit='missing_events_do_not_exclude_third_party_security_interference'
    return [pscustomobject]$r
}
