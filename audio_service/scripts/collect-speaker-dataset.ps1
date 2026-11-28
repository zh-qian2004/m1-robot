param(
    [string]$RobotIp = '192.168.137.169',
    [string]$SessionId
)
$ErrorActionPreference = 'Stop'
if ($RobotIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw 'Invalid robot IPv4 address.' }
if (-not $SessionId) {
    $SessionId = 'session-' + [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffZ') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 6)
}
if ($SessionId -notmatch '^session-[A-Za-z0-9-]{1,80}$') { throw 'Invalid SessionId.' }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$hosts = (Resolve-Path (Join-Path $repo '.tools/robot_known_hosts')).Path.Replace('\', '/')
$options = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'StrictHostKeyChecking=yes',
    '-o', 'HostKeyAlias=192.168.137.132', '-o', "UserKnownHostsFile=$hosts")
$remote = "/userdata/audio_service/data/speaker-datasets/$SessionId"
$local = Join-Path $repo 'artifacts/speaker-datasets'
Write-Host 'User-controlled speaker dataset capture. Recording starts only after confirmation in the program.'
Write-Host 'The recorder does not edit services or speaker libraries; online Agent/learning still run normally.'
Write-Host 'q exits; Ctrl+C cancels the current clip. Offline replay uses an isolated speaker library.'
Write-Host "SessionId: $SessionId (pass -SessionId to resume this session)"
& ssh @options "root@$RobotIp" "umask 077; mkdir -p $remote"
if ($LASTEXITCODE -ne 0) { throw 'Could not prepare the session directory.' }
& scp @options (Join-Path $PSScriptRoot 'collect_speaker_dataset.py') "root@${RobotIp}:$remote/collect_speaker_dataset.py"
if ($LASTEXITCODE -ne 0) { throw 'Could not upload the interactive recorder.' }
$command = "env LD_LIBRARY_PATH=/middleware/pub/lib PYTHONIOENCODING=utf-8 /userdata/audio_service/.venv/bin/python $remote/collect_speaker_dataset.py --output $remote"
$captureExit = 0
try {
    & ssh -tt @options "root@$RobotIp" $command
    $captureExit = $LASTEXITCODE
}
finally {
    New-Item -ItemType Directory -Force -Path $local | Out-Null
    & scp -r @options "root@${RobotIp}:$remote" $local
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Download failed. Retained samples remain at $remote; rerun with -SessionId $SessionId."
    }
    else {
        Write-Host "Local dataset: $local\$SessionId\dataset.json"
    }
}
if ($captureExit -ne 0) { throw "Capture ended with exit $captureExit. SessionId: $SessionId" }
