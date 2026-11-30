param(
    [switch] $Deploy,
    [string] $CloudRepo = 'D:\projects\qwen-audio-agent-forked',
    [string] $Robot = 'root@192.168.137.132'
)

$ErrorActionPreference = 'Stop'
$base = $PSScriptRoot
$bundle = Join-Path $base 'bundle'
$work = Join-Path $base '.sync-work'
$stage = Join-Path $work ('stage-' + [guid]::NewGuid().ToString('N'))
$knownHosts = 'D:/projects/m1-robot/.tools/robot_known_hosts'
$sshOptions = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', '-o', "UserKnownHostsFile=$knownHosts")

function Invoke-Checked([string] $program, [string[]] $arguments) {
    & $program @arguments
    if ($LASTEXITCODE -ne 0) { throw "$program failed with exit code $LASTEXITCODE" }
}

function Copy-Tree([string] $relative) {
    $from = Join-Path $CloudRepo $relative
    if (-not (Test-Path -LiteralPath $from)) { throw "Missing cloud source: $relative" }
    $to = Join-Path $stage $relative
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $to) | Out-Null
    Copy-Item -LiteralPath $from -Destination $to -Recurse
}

function Copy-File([string] $from, [string] $relative) {
    if (-not (Test-Path -LiteralPath $from -PathType Leaf)) { throw "Missing source: $from" }
    $to = Join-Path $stage $relative
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $to) | Out-Null
    Copy-Item -LiteralPath $from -Destination $to
}

if (-not (Test-Path -LiteralPath (Join-Path $CloudRepo '.git'))) {
    throw "Cloud repository not found: $CloudRepo"
}
New-Item -ItemType Directory -Force -Path $stage | Out-Null

try {
    foreach ($directory in @('cli/bin', 'cli/src', 'config', 'scripts/runtime',
        'server/src', 'shared', 'web/dist')) {
        Copy-Tree $directory
    }
    $m1 = Join-Path $CloudRepo 'examples/m1-robot'
    foreach ($file in Get-ChildItem -LiteralPath $m1 -File | Where-Object {
        $_.Extension -in @('.mjs', '.py')
    }) {
        Copy-File $file.FullName "examples/m1-robot/$($file.Name)"
    }
    Copy-File (Join-Path $m1 'm1-robot.config.json') 'examples/m1-robot/m1-robot.config.json'
    Copy-File (Join-Path $m1 'wake-asr-onnxruntime.conf') 'examples/m1-robot/wake-asr-onnxruntime.conf'
    Copy-File (Join-Path $m1 'profile/ASSISTANT.md') 'examples/m1-robot/profile/ASSISTANT.md'
    Copy-File (Join-Path $m1 'profile/frontend-profile.json') 'examples/m1-robot/profile/frontend-profile.json'
    # Keep the cloud connector integrations, but wire the repository-owned
    # approach lifecycle into the negotiated Gateway client-events channel.
    $repositoryRoot = (& git -C $base rev-parse --show-toplevel).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $repositoryRoot) { throw 'Cannot resolve m1-robot repository root' }
    $repositoryPrefix = [IO.Path]::GetFullPath($repositoryRoot).TrimEnd('\') + '\'
    $stageFullPath = [IO.Path]::GetFullPath($stage)
    if (-not $stageFullPath.StartsWith($repositoryPrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Release stage is outside the m1-robot repository'
    }
    $stageRelative = $stageFullPath.Substring($repositoryPrefix.Length).Replace('\', '/')
    Invoke-Checked 'git' @('-C', $repositoryRoot, 'apply', "--directory=$stageRelative",
        (Join-Path $base 'overlays/m1-main-approach-lifecycle.patch'))
    Invoke-Checked 'git' @('-C', $repositoryRoot, 'apply', "--directory=$stageRelative",
        (Join-Path $base 'overlays/wake-latency.patch'))
    Invoke-Checked 'git' @('-C', $repositoryRoot, 'apply', '--recount', "--directory=$stageRelative",
        (Join-Path $base 'overlays/local-approach-command.patch'))
    Invoke-Checked 'git' @('-C', $repositoryRoot, 'apply', '--unidiff-zero', "--directory=$stageRelative",
        (Join-Path $base 'overlays/local-approach-audio-feed.patch'))
    Invoke-Checked 'git' @('-C', $repositoryRoot, 'apply', "--directory=$stageRelative",
        (Join-Path $base 'overlays/wake-word-name.patch'))
    # Robot-specific behavior is versioned in this repository. Overlay these
    # files after importing the shared Qwen Agent source so a release can be
    # reproduced from the m1-robot commit that documents and tests it.
    Copy-File (Join-Path $bundle 'examples/m1-robot/robot-tools.mjs') 'examples/m1-robot/robot-tools.mjs'
    Copy-File (Join-Path $bundle 'examples/m1-robot/dashboard-client.mjs') 'examples/m1-robot/dashboard-client.mjs'
    Copy-File (Join-Path $bundle 'examples/m1-robot/approach-context.mjs') 'examples/m1-robot/approach-context.mjs'
    Copy-File (Join-Path $bundle 'examples/m1-robot/approach-lifecycle.mjs') 'examples/m1-robot/approach-lifecycle.mjs'
    Copy-File (Join-Path $bundle 'examples/m1-robot/approach-intent.mjs') 'examples/m1-robot/approach-intent.mjs'
    Copy-File (Join-Path $bundle 'examples/m1-robot/profile/ASSISTANT.md') 'examples/m1-robot/profile/ASSISTANT.md'
    Copy-File (Join-Path $bundle 'examples/m1-robot/m1-robot.config.edge.json') 'examples/m1-robot/m1-robot.config.edge.json'
    # A bounded HeadOnly + prelock + FullPlan request legitimately exceeds the
    # shared Gateway's historical five-second Client Action deadline.
    Copy-File (Join-Path $bundle 'server/src/client/client-action-port.mjs') 'server/src/client/client-action-port.mjs'
    foreach ($relative in @('package.json', 'package-lock.json', 'edge-health.mjs',
        'edge-preflight.mjs', 'verify-release.mjs', 'packages/webrtc/package.json')) {
        Copy-File (Join-Path $bundle $relative) $relative
    }

    $files = @(Get-ChildItem -LiteralPath $stage -File -Recurse | ForEach-Object {
        [pscustomobject]@{
            path = $_.FullName.Substring($stage.Length + 1).Replace('\', '/')
            sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $_.FullName).Hash.ToLowerInvariant()
        }
    } | Sort-Object path)
    $hashLines = ($files | ForEach-Object { "$($_.sha256) $($_.path)`n" }) -join ''
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try {
        $treeBytes = $sha256.ComputeHash([Text.Encoding]::UTF8.GetBytes($hashLines))
    } finally {
        $sha256.Dispose()
    }
    $tree = ([BitConverter]::ToString($treeBytes) -replace '-', '').ToLowerInvariant()
    $commit = (& git -C $CloudRepo rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[0-9a-f]{40}$') { throw 'Cannot read cloud Git commit' }
    $dirtyPaths = & git -C $CloudRepo status --porcelain -- cli config examples/m1-robot packages scripts server shared web/dist
    $dirty = [bool]$dirtyPaths
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read cloud Git status' }
    $release = 'edge-{0}-{1}-{2}' -f ((Get-Date).ToUniversalTime().ToString('yyyyMMdd-HHmmss')),
        $commit.Substring(0, 7), $tree.Substring(0, 8)
    $manifest = [ordered]@{
        schema = 'm1-edge-release/v1'
        release = $release
        sourceCommit = $commit
        sourceDirty = $dirty
        sourceTreeSha256 = $tree
        builtAtUtc = (Get-Date).ToUniversalTime().ToString('o')
        files = $files
    }
    $manifestJson = $manifest | ConvertTo-Json -Depth 5
    [IO.File]::WriteAllText(
        (Join-Path $stage 'release-manifest.json'),
        $manifestJson,
        (New-Object Text.UTF8Encoding($false))
    )
    Invoke-Checked 'D:/js/node.exe' @((Join-Path $bundle 'verify-release.mjs'), $stage)
    # Exercise the assembled release, including repository overlays, before
    # contacting the robot or publishing. A ready Gateway or a rejected call
    # alone cannot prove that the positive approach path is wired correctly.
    $replayReport = Join-Path $work "$release-approach-replay.json"
    Invoke-Checked 'D:/js/node.exe' @((Join-Path $base 'test/replay-approach-chain.mjs'),
        '--source-directory', (Join-Path $stage 'examples/m1-robot'),
        '--python', (Join-Path $repositoryRoot '.test-venv/Scripts/python.exe'),
        '--output', $replayReport)
    Write-Output "Offline approach integration passed: $replayReport"

    $activeName = (& ssh @sshOptions $Robot 'cat /userdata/developer/audio-agent/run/active-release 2>/dev/null || echo candidate-20261112').Trim()
    if ($LASTEXITCODE -ne 0 -or $activeName -notmatch '^[A-Za-z0-9._-]+$') {
        throw 'Cannot determine robot active release'
    }
    $remoteManifest = (& ssh @sshOptions $Robot "cat /userdata/developer/audio-agent/releases/$activeName/release-manifest.json 2>/dev/null || true") -join "`n"
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read robot release manifest' }
    $remoteVersion = if ($remoteManifest) { $remoteManifest | ConvertFrom-Json } else { $null }
    $remoteTree = $remoteVersion.sourceTreeSha256
    Write-Output "Cloud commit: $commit$(if ($dirty) { ' (working tree modified)' })"
    Write-Output "Local source tree: $tree ($($files.Count) files)"
    Write-Output "Robot active release: $activeName"
    Write-Output "Robot source tree: $(if ($remoteTree) { $remoteTree } else { 'unversioned' })"
    Write-Output "Robot source commit: $(if ($remoteVersion.sourceCommit) { $remoteVersion.sourceCommit } else { 'unversioned' })"
    if ($remoteTree -eq $tree -and $remoteVersion.sourceCommit -eq $commit -and
        $remoteVersion.sourceDirty -eq $dirty) {
        Write-Output 'Source versions are synchronized.'
        return
    }
    if (-not $Deploy) {
        Write-Output 'Source versions differ. Run sync-edge.ps1 -Deploy to publish this snapshot.'
        return
    }

    $archive = Join-Path $work "$release.tar.gz"
    Invoke-Checked 'tar.exe' @('-czf', $archive, '-C', $stage, '.')
    $archiveSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash.ToLowerInvariant()
    Invoke-Checked 'ssh' ($sshOptions + @($Robot,
        'mkdir -p /userdata/developer/audio-agent/run/uploads'))
    Invoke-Checked 'scp' ($sshOptions + @($archive,
        "${Robot}:/userdata/developer/audio-agent/run/uploads/$release.tar.gz"))
    foreach ($script in @('edge-run.sh', 'edge-service.sh', 'edge-supervisor.py', 'install-release.sh', 'activate-release.sh')) {
        Invoke-Checked 'scp' ($sshOptions + @((Join-Path $base $script),
            "${Robot}:/userdata/developer/audio-agent/scripts/$script"))
    }
    Invoke-Checked 'ssh' ($sshOptions + @($Robot,
        "chmod 700 /userdata/developer/audio-agent/scripts/edge-run.sh /userdata/developer/audio-agent/scripts/edge-service.sh /userdata/developer/audio-agent/scripts/install-release.sh /userdata/developer/audio-agent/scripts/activate-release.sh; bash /userdata/developer/audio-agent/scripts/install-release.sh $release $archiveSha"))
    Invoke-Checked 'ssh' ($sshOptions + @($Robot,
        "if test ! -f /userdata/developer/audio-agent/run/active-release; then printf '%s\n' candidate-20261112 > /userdata/developer/audio-agent/run/active-release; fi; bash /userdata/developer/audio-agent/scripts/activate-release.sh $release"))
    Write-Output "Published and activated: $release"
} finally {
    $rootPath = [IO.Path]::GetFullPath($work).TrimEnd('\') + '\'
    $stagePath = [IO.Path]::GetFullPath($stage)
    if ($stagePath.StartsWith($rootPath, [StringComparison]::OrdinalIgnoreCase) -and
        (Test-Path -LiteralPath $stagePath)) {
        Remove-Item -LiteralPath $stagePath -Recurse -Force
    }
}
