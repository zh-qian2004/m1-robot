param(
    [string]$RobotIp = '192.168.137.120',
    [string]$Distances = '1.5,3,5'
)

$ErrorActionPreference = 'Stop'
if ($RobotIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw 'RobotIp must be an IPv4 address' }
if ($Distances -notmatch '^\d+(\.\d+)?(,\d+(\.\d+)?){0,5}$') { throw 'Distances must be 1-6 comma-separated positive numbers' }

$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$hosts = (Join-Path $repo '.tools/robot_known_hosts').Replace('\', '/')
$options = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'StrictHostKeyChecking=yes',
    '-o', "UserKnownHostsFile=$hosts")
$stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
$remoteScript = '/userdata/audio_service/scripts/collect_hearing_distance.py'
$remoteOutput = "/userdata/audio_service/diagnostics/hearing-distance-$stamp"
$localRoot = Join-Path $repo 'artifacts/hearing-distance-20261204/sessions'
New-Item -ItemType Directory -Path $localRoot -Force | Out-Null

& scp @options (Join-Path $PSScriptRoot 'collect_hearing_distance.py') "root@${RobotIp}:$remoteScript"
if ($LASTEXITCODE -ne 0) { throw "Cannot upload test script; check SSH to $RobotIp" }

$runtime = 'env LD_LIBRARY_PATH=/middleware/pub/lib:/app/joyin/lib:/app/joyin/lib/thirdparty PYTHONIOENCODING=utf-8'
& ssh @options "root@$RobotIp" "$runtime /userdata/audio_service/.venv/bin/python $remoteScript --help >/dev/null"
if ($LASTEXITCODE -ne 0) { throw 'Robot Python dependencies are unavailable; no recording started' }

$command = "$runtime /userdata/audio_service/.venv/bin/python $remoteScript --output $remoteOutput --distances $Distances"
& ssh -tt @options "root@$RobotIp" $command
$captureCode = $LASTEXITCODE
& ssh @options "root@$RobotIp" "test -d $remoteOutput"
if ($LASTEXITCODE -ne 0) {
    if ($captureCode -eq 0) { Write-Host 'Test canceled before sampling; no files were created.'; exit 0 }
    throw "Test exited with code $captureCode before any samples were created"
}
if ($captureCode -ne 0) { Write-Warning "Test exited with code $captureCode; retrieving saved samples." }

& scp -r @options "root@${RobotIp}:$remoteOutput" $localRoot
if ($LASTEXITCODE -ne 0) { throw "Download failed; any completed samples remain on robot at $remoteOutput" }
$download = Join-Path $localRoot "hearing-distance-$stamp"
Write-Host "Saved locally: $download"
if ($captureCode -ne 0) { throw "Test ended with code $captureCode; inspect saved samples" }
