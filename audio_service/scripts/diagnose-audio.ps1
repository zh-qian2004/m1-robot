param([string]$RobotIp='192.168.137.169')
$ErrorActionPreference='Stop'
if ($RobotIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw 'Invalid robot IPv4 address' }
$repoRoot=(Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$knownHosts=(Join-Path $repoRoot '.tools\robot_known_hosts').Replace('\','/')
$stamp=[DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
$remote="/userdata/audio_service/diagnostics/manual-input-$stamp"
$sshOptions=@('-o','BatchMode=yes','-o','ConnectTimeout=8','-o','StrictHostKeyChecking=yes','-o','HostKeyAlias=192.168.137.132','-o',"UserKnownHostsFile=$knownHosts")
$command="env LD_LIBRARY_PATH=/middleware/pub/lib PYTHONIOENCODING=utf-8 /userdata/audio_service/.venv/bin/python /userdata/audio_service/scripts/diagnose_audio.py --output $remote"
& ssh -tt @sshOptions "root@$RobotIp" $command
if ($LASTEXITCODE -ne 0) { throw "Capture disconnected; saved audio remains at $remote" }
$local=Join-Path $repoRoot 'artifacts\audio-diagnostics'
New-Item -ItemType Directory -Force -Path $local | Out-Null
& scp -r @sshOptions "root@${RobotIp}:$remote" $local
if ($LASTEXITCODE -ne 0) { throw "Download failed; audio remains at $remote" }
Write-Host "Saved locally: $local\manual-input-$stamp"
