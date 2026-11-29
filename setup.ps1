<#
.SYNOPSIS
    Installe et configure git-sqlite dans un dépôt Git (Windows / PowerShell).
.EXAMPLE
    .\setup.ps1 -RepoPath C:\Projets\MonAppDotNet -CopyIntoRepo -Renormalize
#>
param(
    [ValidateSet("filter", "binary")]
    [string]$Mode = "filter",
    [string]$RepoPath = ".",
    [switch]$CopyIntoRepo,
    [switch]$Renormalize
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pyScript = Join-Path $scriptDir "git_sqlite.py"

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    $python = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $python) {
    Write-Error "Python 3 est requis (aucune dépendance externe nécessaire)."
    exit 1
}

$cmdArgs = @($pyScript, "install", "--mode", $Mode, "--repo", $RepoPath)
if ($CopyIntoRepo) { $cmdArgs += "--copy-into-repo" }
if ($Renormalize)  { $cmdArgs += "--renormalize" }

& $python.Source @cmdArgs
exit $LASTEXITCODE
