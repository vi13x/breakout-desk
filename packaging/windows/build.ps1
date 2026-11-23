param(
    [string]$Python = "python",
    [string]$InnoCompiler = "",
    [string]$Version = "1.0.0rc1",
    [string]$GoWorkRoot = ""
)
$ErrorActionPreference = "Stop"
$taskProject = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "../..")).Path
$taskDist = Join-Path $taskProject "dist/windows"
$taskWork = Join-Path $taskProject "build/windows"
if (-not $GoWorkRoot) { $GoWorkRoot = Join-Path $taskProject 'build/go' }
& (Join-Path $taskProject 'network/build.ps1') -WorkRoot $GoWorkRoot
if (-not $?) { throw "Pinned Go network helper build failed." }
& $Python -c "import PyInstaller, webview, walt_breakout; from walt_breakout.app_paths import resource_path; assert resource_path('config/paper-pro.toml').is_file()"
if ($LASTEXITCODE -ne 0) { throw "Offline build environment is incomplete. No packages were downloaded." }
& $Python -m PyInstaller --noconfirm --distpath $taskDist --workpath $taskWork (Join-Path $PSScriptRoot "BreakoutDesk.spec")
if ($LASTEXITCODE -ne 0) { throw "Application build failed." }
if (-not $InnoCompiler) {
    $taskCommand = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($taskCommand) { $InnoCompiler = $taskCommand.Source }
}
if (-not $InnoCompiler -or -not (Test-Path -LiteralPath $InnoCompiler)) {
    Write-Output "Application directory built. Installer not built: Inno Setup compiler is unavailable."
    exit 2
}
$taskApplication = Join-Path $taskDist "BreakoutDesk"
& $InnoCompiler "/DAppVersion=$Version" "/DAppBuildRoot=$taskApplication" (Join-Path $PSScriptRoot "BreakoutDesk.iss")
if ($LASTEXITCODE -ne 0) { throw "Installer build failed." }
Get-ChildItem -LiteralPath (Join-Path $taskProject "dist/installers") -Filter '*.exe' | ForEach-Object { Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256 }
