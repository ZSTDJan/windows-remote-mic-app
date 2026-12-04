param([Parameter(Mandatory=$true)][string]$Config)
$ErrorActionPreference='Stop'
$case=Get-Content -LiteralPath $Config -Raw -Encoding UTF8 | ConvertFrom-Json
$env:REMOTE_MIC_REPORT_SELF=$case.source
$env:REMOTE_MIC_REPORT_WORK=$case.work
$env:REMOTE_MIC_REPORT_MODE='application'
$text=[IO.File]::ReadAllText($case.source,[Text.Encoding]::UTF8)
$marker=[regex]::Match($text,'(?m)^# POWERSHELL_PAYLOAD\r?$')
$payload=$text.Substring($marker.Index+$marker.Length)
. ([scriptblock]::Create($payload.Substring(0,$payload.IndexOf('if ($env:REMOTE_MIC_REPORT_MODE) {'))))
$script:ReportTools=$case.tools
if($case.mode -ne 'pipeline') {
    Initialize-ReportNative
    . (Join-Path $script:ReportTools 'device_read_capture.ps1')
    Initialize-HangCapture
}
$result=$null
switch($case.mode) {
    'sample' {
        $job=[RemoteMicReportChild]::NewCaptureJob()
        try {
            $result=@()
            foreach($elapsed in $case.samples) {$result+=Capture-ScanSample ([uint32]$case.target_pid) $case.exe 'owned_private' $elapsed $true $job}
        } finally {[RemoteMicReportChild]::CloseCaptureJob($job)}
    }
    'run' {
        if($case.event_fixture) {
            Add-Type -TypeDefinition 'using System.Threading; class DiagnosticWaitFixture {static void Main(string[] args){new ManualResetEvent(false).WaitOne();}}' -OutputAssembly $case.exe -OutputType ConsoleApplication
        }
        if($case.isolated_error){$env:REMOTE_MIC_ISOLATED_TEST='1'}
        $script:samples=@()
        $callback=[Action[uint32,long]]{
            param($targetPid,$elapsed)
            [IO.File]::WriteAllText((Join-Path $case.work 'target.pid'),[string]$targetPid)
            $script:samples+=Capture-ScanSample $targetPid $case.exe 'owned_private' $elapsed $true ([RemoteMicReportChild]::CaptureJob)
            [IO.File]::WriteAllText((Join-Path $case.work 'samples.json'),($script:samples | ConvertTo-Json -Depth 18))
        }
        $result=[RemoteMicReportChild]::Run($case.exe,(Join-Path $case.work 'rows.private.json'),(Join-Path $case.work 'diagnostic.private.json'),$case.timeout_ms,$true,$callback)
    }
    'application' {
        # Only discovery context is changed: no file is written into the artifact.
        $env:REMOTE_MIC_REPORT_SELF=Join-Path ([IO.Path]::GetDirectoryName($case.exe)) 'diagnostic-source-location.cmd'
        Run-Application
        $result=Get-Content -LiteralPath (Join-Path $case.work 'application.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    'mismatch' {
        $process=Get-Process -Id $case.target_pid
        $result=[ordered]@{wrong_exe=[RemoteMicHangCapture]::Matches($case.target_pid,($case.exe+'.wrong'),$process.StartTime.ToUniversalTime().Ticks);
            wrong_time=[RemoteMicHangCapture]::Matches($case.target_pid,$case.exe,1)}
    }
    'export' {
        $report=[ordered]@{schema='remote_mic_device_read_report_3';sections=[ordered]@{
            winrt=[pscustomobject]@{state='success'};application=[pscustomobject]@{state='timeout'};context=[pscustomobject]@{}}}
        $work=$case.work
        $begin=$payload.IndexOf('$artifactRows=@();$artifactManifest=')
        $end=$payload.IndexOf('Write-Host $destination',$begin)+'Write-Host $destination'.Length
        . ([scriptblock]::Create($payload.Substring($begin,$end-$begin)))
        $retained=Join-Path $case.work 'exported-diagnostic.zip'
        Move-Item -LiteralPath $destination -Destination $retained
        $result=@{zip=$retained;state=$report.capture_state}
    }
    'parent' {
        $arguments='-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "'+$PSCommandPath+'" -Config "'+$case.child_config+'"'
        $worker=[RemoteMicReportChild]::StartWorker((Join-Path $PSHOME 'powershell.exe'),$arguments,$case.work)
        try {$result=@{exited=$worker.WaitForExit(60000)}}finally{$worker.Dispose()}
    }
    'pipeline' {
        # Exercise the exact distributed master body after its privilege gate.
        # Non-admin refusal is independently checked through the actual CMD.
        # This fixture owns its scan process, so the lower token can capture it.
        $begin=$payload.IndexOf("foreach(`$name in @('device_read_capture.ps1'")
        . ([scriptblock]::Create($payload.Substring($begin)))
        $retained=Join-Path $case.work 'pipeline.zip'
        Move-Item -LiteralPath $destination -Destination $retained
        $result=@{zip=$retained;state=$report.capture_state}
    }
    'live' {
        $fixture=@'
using System;
using System.IO;
using System.Diagnostics;
using System.Reflection;
using System.Threading;
class LiveScanFixture {
 static void Main(string[] args) {
  if(args.Length>0 && args[0]=="--list-remote-devices"){new ManualResetEvent(false).WaitOne();return;}
  File.WriteAllText(args[0],Process.GetCurrentProcess().Id.ToString());
  Process.Start(new ProcessStartInfo {FileName=Assembly.GetExecutingAssembly().Location,Arguments="--list-remote-devices",UseShellExecute=false,CreateNoWindow=true});
  new ManualResetEvent(false).WaitOne();
 }
}
'@
        Add-Type -TypeDefinition $fixture -OutputAssembly $case.exe -OutputType ConsoleApplication
        $markerFile=Join-Path $case.work 'parent.pid'
        $parent=[RemoteMicReportChild]::StartWorker($case.exe,('"'+$markerFile+'"'),$case.work)
        try {
            $deadline=[DateTime]::UtcNow.AddSeconds(8)
            while(-not (Test-Path -LiteralPath $markerFile) -and [DateTime]::UtcNow -lt $deadline){Start-Sleep -Milliseconds 50}
            $parentId=[uint32][IO.File]::ReadAllText($markerFile)
            [IO.File]::WriteAllText((Join-Path $case.work 'context.json'),(@{main_processes=@(@{pid=$parentId})} | ConvertTo-Json))
            $record=[ordered]@{state='running';phase='live_fixture'}
            $live=Watch-LiveScan $case.exe $record
            $result=@{live=$live;parent_untouched=(-not $parent.HasExited)}
        } finally {$parent.Dispose()}
    }
    default {throw 'Unknown diagnostic test case'}
}
[IO.File]::WriteAllText((Join-Path $case.work 'result.json'),($result | ConvertTo-Json -Depth 24),(New-Object Text.UTF8Encoding($false)))
