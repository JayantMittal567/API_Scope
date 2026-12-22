param(
    [string]$Python
)

$ErrorActionPreference = "Stop"
$AgentRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$RepoRoot = (Resolve-Path (Join-Path $AgentRoot "..")).Path
if (-not $Python) { $Python = Join-Path $RepoRoot ".venv\Scripts\python.exe" }
$Python = (Resolve-Path $Python).Path
$Version = (Get-Content -Raw -LiteralPath (Join-Path $AgentRoot "src\apiscope_agent\__init__.py") |
    Select-String -Pattern '__version__\s*=\s*"([^"]+)"').Matches.Groups[1].Value
if (-not $Version) { throw "Could not read apiscope-agent version." }
$Architecture = & $Python -c "import platform; print(platform.machine().lower())"
if ($LASTEXITCODE -ne 0 -or $Architecture -notin @("amd64", "x86_64")) {
    throw "Build this release from a 64-bit Windows Python environment."
}

$Release = Join-Path $AgentRoot "release"
$Build = Join-Path $AgentRoot "build\windows-x64"
New-Item -ItemType Directory -Force -Path $Release, $Build | Out-Null
$Name = "ApiScope-Agent-$Version-windows-x64"
Push-Location $AgentRoot
try {
    & $Python -m PyInstaller --clean --noconfirm --onefile `
        --name $Name `
        --distpath $Release `
        --workpath $Build `
        --specpath $Build `
        --paths (Join-Path $AgentRoot "src") `
        --paths (Join-Path $RepoRoot "src") `
        (Join-Path $AgentRoot "src\apiscope_agent\cli.py")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE." }
} finally {
    Pop-Location
}

$Executable = Join-Path $Release "$Name.exe"
$Hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Executable).Hash.ToLowerInvariant()
Set-Content -NoNewline -Encoding ascii -LiteralPath "$Executable.sha256" -Value "$Hash  $Name.exe`n"
Write-Host "Executable: $Executable"
Write-Host "SHA-256: $Hash"
