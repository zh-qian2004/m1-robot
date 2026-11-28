$ErrorActionPreference = 'Stop'
$repo = 'D:\projects\qwen-audio-agent-forked'
$node = 'D:\js\node.exe'
$config = 'D:\projects\m1-robot\deploy\m1-robot-debug-20261112-1536.config.json'
$logs = 'D:\projects\m1-robot\deploy\audio-agent-edge'

if (Get-NetTCPConnection -LocalPort 18888 -State Listen -ErrorAction SilentlyContinue) {
    Write-Output 'Cloud Gateway already listening on 18888'
    exit 0
}

$process = Start-Process -FilePath $node -ArgumentList @(
    'examples/m1-robot/start.mjs', '--config', $config, '--no-build'
) -WorkingDirectory $repo -WindowStyle Hidden -RedirectStandardOutput "$logs\cloud-restore.out.log" -RedirectStandardError "$logs\cloud-restore.err.log" -PassThru
Write-Output "Cloud launcher started: PID $($process.Id)"
