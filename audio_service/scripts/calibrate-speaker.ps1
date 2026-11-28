param(
    [string]$RobotIp = '192.168.137.235'
)
$ErrorActionPreference = 'Stop'
if ($RobotIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') {
    throw 'RobotIp must be an IPv4 address.'
}
$knownHosts = Join-Path $PSScriptRoot '..\..\.tools\robot_known_hosts'
if (-not (Test-Path -LiteralPath $knownHosts)) { throw "Missing known_hosts: $knownHosts" }
$knownHosts = (Resolve-Path -LiteralPath $knownHosts).Path.Replace('\', '/')
$remoteCommand = 'env LD_LIBRARY_PATH=/middleware/pub/lib OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 PYTHONIOENCODING=utf-8 /userdata/audio_service/.venv/bin/python /userdata/audio_service/scripts/calibrate_speaker.py interactive'
Write-Host 'Connecting to robot speaker calibration. Select a speaker, then press Enter when ready.'
& ssh -tt -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=yes `
    -o HostKeyAlias=192.168.137.132 -o "UserKnownHostsFile=$knownHosts" `
    "root@$RobotIp" $remoteCommand
if ($LASTEXITCODE -ne 0) {
    throw 'Calibration disconnected. Reconnect and run the same command to resume and restore services on exit.'
}
