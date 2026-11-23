param(
    [string]$WorkRoot = (Join-Path $PSScriptRoot '.build-work'),
    [ValidateSet('windows', 'linux')][string]$TargetOS = 'windows',
    [ValidateSet('amd64', 'arm64')][string]$TargetArch = 'amd64',
    [switch]$Race
)

$ErrorActionPreference = 'Stop'
$taskPreviousEnvironment = @{}
foreach ($taskName in @('GOCACHE', 'GOTMPDIR', 'GOPATH', 'GOMODCACHE', 'APPDATA', 'XDG_CONFIG_HOME', 'GOENV', 'GOTOOLCHAIN', 'CGO_ENABLED', 'GOOS', 'GOARCH')) {
    $taskPreviousEnvironment[$taskName] = [Environment]::GetEnvironmentVariable($taskName, 'Process')
}
$taskBuildWork = [IO.Path]::GetFullPath($WorkRoot)
foreach ($taskDirectory in @('go-build', 'go-tmp', 'go', 'go-config')) {
    New-Item -ItemType Directory -Path (Join-Path $taskBuildWork $taskDirectory) -Force | Out-Null
}
$env:GOCACHE = Join-Path $taskBuildWork 'go-build'
$env:GOTMPDIR = Join-Path $taskBuildWork 'go-tmp'
$env:GOPATH = Join-Path $taskBuildWork 'go'
$env:GOMODCACHE = Join-Path $taskBuildWork 'go/pkg/mod'
$env:APPDATA = Join-Path $taskBuildWork 'go-config'
$env:XDG_CONFIG_HOME = $env:APPDATA
$env:GOENV = 'off'
$env:GOTOOLCHAIN = 'go1.27.4'

function Invoke-CheckedGo {
    param([string[]]$TaskArguments)
    & go @TaskArguments
    if ($LASTEXITCODE -ne 0) { throw 'Go build/check failed' }
}

Push-Location $PSScriptRoot
try {
    Invoke-CheckedGo -TaskArguments @('telemetry', 'off')
    $taskGoVersion = & go env GOVERSION
    if ($LASTEXITCODE -ne 0 -or $taskGoVersion.Trim() -ne 'go1.27.4') {
        throw 'The verified Go 1.27.4 toolchain is required'
    }
    $taskHostOS = & go env GOHOSTOS
    $taskHostArch = & go env GOHOSTARCH
    if ($LASTEXITCODE -ne 0) { throw 'Go host target unavailable' }
    $env:GOOS = $taskHostOS.Trim()
    $env:GOARCH = $taskHostArch.Trim()
    Invoke-CheckedGo -TaskArguments @('mod', 'verify')
    Invoke-CheckedGo -TaskArguments @('vet', './...')
    if ($Race) {
        $env:CGO_ENABLED = '1'
        Invoke-CheckedGo -TaskArguments @('test', '-race', './...')
    } else {
        $env:CGO_ENABLED = '0'
        Invoke-CheckedGo -TaskArguments @('test', './...')
    }
    $env:CGO_ENABLED = '0'
    $env:GOOS = $TargetOS
    $env:GOARCH = $TargetArch
    New-Item -ItemType Directory -Path (Join-Path $PSScriptRoot 'bin') -Force | Out-Null
    $taskOutputName = if ($TargetOS -eq 'windows') { 'breakout-gateway.exe' } else { 'breakout-gateway-linux-' + $TargetArch }
    $taskOutputPath = Join-Path $PSScriptRoot ('bin/' + $taskOutputName)
    Invoke-CheckedGo -TaskArguments @('build', '-trimpath', '-buildvcs=false', '-ldflags=-s -w', '-o', $taskOutputPath, './cmd/breakout-gateway')
    Invoke-CheckedGo -TaskArguments @('version', '-m', $taskOutputPath)
    $taskBinary = Get-Item -LiteralPath $taskOutputPath
    $taskManifest = [ordered]@{
        protocol_version = 1
        go_version = $taskGoVersion.Trim()
        target_os = $TargetOS
        target_arch = $TargetArch
        cgo_enabled = $false
        file = $taskOutputName
        bytes = $taskBinary.Length
        sha256 = (Get-FileHash -LiteralPath $taskOutputPath -Algorithm SHA256).Hash.ToLowerInvariant()
        websocket_version = 'v1.8.15'
    } | ConvertTo-Json
    [IO.File]::WriteAllText($taskOutputPath + '.build.json', $taskManifest, [Text.UTF8Encoding]::new($false))
} finally {
    Pop-Location
    foreach ($taskName in $taskPreviousEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($taskName, $taskPreviousEnvironment[$taskName], 'Process')
    }
}
