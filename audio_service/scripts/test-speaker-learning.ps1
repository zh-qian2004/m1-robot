param(
    [string]$Manifest,
    [string]$RobotIp = '192.168.137.169',
    [string]$SeedRegistry
)
$ErrorActionPreference = 'Stop'
Write-Host 'Offline speaker test: existing WAV files only; no microphone capture or cloud requests.'
Write-Host 'A new isolated test library is created. Agent and production services keep running. Ctrl+C stops the test.'
if (-not $Manifest) {
    $Manifest = Read-Host 'Dataset JSON path (empty to exit)'
    if (-not $Manifest) { return }
}
if ($RobotIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw 'RobotIp must be an IPv4 address.' }
$manifestPath = (Resolve-Path -LiteralPath $Manifest).Path
$manifestDir = Split-Path -Parent $manifestPath
$dataset = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $dataset.clips -or $dataset.clips.Count -eq 0) { throw 'Dataset has no clips.' }
$scriptPath = Join-Path $PSScriptRoot 'test_speaker_learning.py'
$knownHosts = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../../.tools/robot_known_hosts')).Path.Replace('\', '/')
$sshOptions = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', 'StrictHostKeyChecking=yes',
    '-o', 'HostKeyAlias=192.168.137.132', '-o', "UserKnownHostsFile=$knownHosts")
$runId = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssfffZ') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 6)
$remoteDir = "/userdata/audio_service/data/speaker-tests/upload-$runId"
$localStage = Join-Path ([System.IO.Path]::GetTempPath()) "m1-speaker-test-$runId"
New-Item -ItemType Directory -Path $localStage | Out-Null
# Use fixed remote filenames, so user-provided file paths never enter shell commands.
$index = 0
foreach ($clip in $dataset.clips) {
    $source = $clip.path
    if (-not [System.IO.Path]::IsPathRooted($source)) { $source = Join-Path $manifestDir $source }
    $source = (Resolve-Path -LiteralPath $source).Path
    $filename = 'clip-{0:D4}.wav' -f $index
    Copy-Item -LiteralPath $source -Destination (Join-Path $localStage $filename)
    $clip.path = $filename
    $index++
}
$dataset | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath (Join-Path $localStage 'dataset.json') -Encoding UTF8
Copy-Item -LiteralPath $scriptPath -Destination (Join-Path $localStage 'test_speaker_learning.py')
$seedArgument = ''
if ($SeedRegistry) {
    Copy-Item -LiteralPath (Resolve-Path -LiteralPath $SeedRegistry).Path -Destination (Join-Path $localStage 'seed.json')
    $seedArgument = " --seed-registry $remoteDir/seed.json"
}
Write-Host "Uploading $index existing WAV files to $RobotIp ..."
& ssh @sshOptions "root@$RobotIp" "umask 077; mkdir -p $remoteDir"
if ($LASTEXITCODE -ne 0) { throw 'Could not create remote test directory.' }
$uploads = @(Get-ChildItem -LiteralPath $localStage -File | ForEach-Object { $_.FullName })
& scp @sshOptions @uploads "root@${RobotIp}:$remoteDir/"
if ($LASTEXITCODE -ne 0) { throw 'Test upload failed.' }
$remoteCommand = "env LD_LIBRARY_PATH=/middleware/pub/lib OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 PYTHONIOENCODING=utf-8 /userdata/audio_service/.venv/bin/python $remoteDir/test_speaker_learning.py --service-root /userdata/audio_service --manifest $remoteDir/dataset.json --output $remoteDir/result$seedArgument"
& ssh @sshOptions "root@$RobotIp" $remoteCommand
$testExit = $LASTEXITCODE
$resultDir = Join-Path (Join-Path $PSScriptRoot '../../artifacts/speaker-learning-tests') $runId
New-Item -ItemType Directory -Path $resultDir -Force | Out-Null
& scp @sshOptions -r "root@${RobotIp}:$remoteDir/result" $resultDir
if ($LASTEXITCODE -ne 0) { throw "Could not download results. Remote files: $remoteDir" }
Write-Host "Results: $resultDir\result"
if ($testExit -ne 0) { throw "Speaker test failed (exit $testExit). See failure.json and events.jsonl." }
$report = Get-Content -LiteralPath (Join-Path $resultDir 'result/report.json') -Raw -Encoding UTF8 | ConvertFrom-Json
Write-Host "Auto registrations: $($report.registrations.Count); evaluation performed: $($report.evaluation_performed)"
if ($report.evaluation_performed) {
    Write-Host "Frozen evaluation library unchanged: $($report.evaluation_registry_unchanged)"
}
$report.metrics | Format-List
