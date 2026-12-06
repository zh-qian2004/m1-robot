param([string]$RobotIp = '192.168.137.181')

$ErrorActionPreference = 'Stop'
if ($RobotIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw 'RobotIp must be an IPv4 address' }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$hostsFile = (Join-Path $repo '.tools/robot_known_hosts').Replace('\', '/')
$options = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'StrictHostKeyChecking=yes', '-o', 'HostKeyAlias=192.168.137.120', '-o', "UserKnownHostsFile=$hostsFile")
$stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
$remoteScriptDir = '/userdata/vision_service/scripts'
$remoteOutput = "/userdata/vision_service/diagnostics/hand-gesture-$stamp"
$localOutputRoot = Join-Path $repo 'artifacts/hand-gesture-sessions'

& ssh @options "root@$RobotIp" "test -f /middleware/humble/setup.sh && (test -x /userdata/vision_service/.venv/bin/python || test -x /userdata/developer/dashboard/.venv/bin/python) && mkdir -p /userdata/vision_service/diagnostics"
if ($LASTEXITCODE -ne 0) { throw 'Robot unavailable or ROS runtime missing; no sampling started' }
& scp @options (Join-Path $PSScriptRoot 'collect-hand-gesture.py') (Join-Path $PSScriptRoot 'collect-hand-gesture.sh') "root@${RobotIp}:$remoteScriptDir/"
if ($LASTEXITCODE -ne 0) { throw 'Could not upload collection scripts; no sampling started' }

& ssh -tt @options "root@$RobotIp" "/bin/bash $remoteScriptDir/collect-hand-gesture.sh $remoteOutput"
$captureCode = $LASTEXITCODE
& ssh @options "root@$RobotIp" "test -d $remoteOutput"
if ($LASTEXITCODE -ne 0) { throw "Collection exited with code $captureCode before creating output" }
New-Item -ItemType Directory -Path $localOutputRoot -Force | Out-Null
& scp -r @options "root@${RobotIp}:$remoteOutput" $localOutputRoot
if ($LASTEXITCODE -ne 0) { throw "Download failed; robot files remain at $remoteOutput" }
$localOutput = Join-Path $localOutputRoot "hand-gesture-$stamp"
Write-Host "Saved locally: $localOutput"
if ($captureCode -ne 0) { throw "Collection stopped early (exit code $captureCode); inspect saved files" }
