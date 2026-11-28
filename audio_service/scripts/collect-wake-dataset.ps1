param([string]$RobotIp='192.168.137.169', [ValidateSet('calibration','validation')][string]$Split='validation', [switch]$Evaluate)
$ErrorActionPreference='Stop'
if ($RobotIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw 'Invalid robot IPv4 address' }
$repo=(Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$hosts=(Join-Path $repo '.tools/robot_known_hosts').Replace('\','/')
$options=@('-o','BatchMode=yes','-o','ConnectTimeout=8','-o','StrictHostKeyChecking=yes','-o','HostKeyAlias=192.168.137.235','-o',"UserKnownHostsFile=$hosts")
$stamp=[DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
$remote="/userdata/audio_service/diagnostics/wake-$Split-$stamp"
& scp @options (Join-Path $PSScriptRoot 'collect_wake_dataset.py') "root@${RobotIp}:/userdata/audio_service/scripts/collect_wake_dataset.py"
if ($LASTEXITCODE -ne 0) { throw 'Cannot upload the interactive recorder' }
$command="env LD_LIBRARY_PATH=/middleware/pub/lib:/app/joyin/lib:/app/joyin/lib/thirdparty PYTHONIOENCODING=utf-8 /userdata/audio_service/.venv/bin/python /userdata/audio_service/scripts/collect_wake_dataset.py --output $remote --split $Split"
& ssh -tt @options "root@$RobotIp" $command
if ($LASTEXITCODE -ne 0) { throw "Recording ended; retained samples remain at $remote" }
Write-Host "Robot dataset directory: $remote"
if ($Evaluate) {
    $active=(& ssh @options "root@$RobotIp" 'cat /userdata/developer/audio-agent/run/active-release').Trim()
    if ($LASTEXITCODE -ne 0 -or $active -notmatch '^[A-Za-z0-9._-]+$') { throw 'Cannot determine active Agent release' }
    $model='/userdata/developer/audio-agent/data/cache/models/wake-word/sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20'
    $evaluateCommand="env LD_LIBRARY_PATH=/middleware/pub/lib:/app/joyin/lib:/app/joyin/lib/thirdparty OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 /userdata/audio_service/.venv/bin/python /userdata/developer/audio-agent/releases/$active/examples/m1-robot/evaluate-wake-word.py --manifest $remote/manifest.json --model $model --asr-model /userdata/developer/audio-agent/data/cache/models/wake-asr/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17 --output $remote/evaluation.json"
    & ssh @options "root@$RobotIp" $evaluateCommand
    if ($LASTEXITCODE -eq 2) { Write-Warning 'Dataset did not pass the acceptance criteria; inspect evaluation.json.' }
    elseif ($LASTEXITCODE -ne 0) { throw 'Offline evaluation failed' }
    Write-Host "Evaluation report: $remote/evaluation.json"
}
