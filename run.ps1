# One-click runner: loads .env (LLM_BASE_URL / LLM_API_KEY) and runs boss-filter.
# Usage:  .\run.ps1 --max-jobs 30
#         .\run.ps1 --score-only
param([Parameter(ValueFromRemainingArguments = $true)] $Rest)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$envFile = Join-Path $PSScriptRoot ".env"
if (-not (Test-Path $envFile)) {
    Write-Host "[!] .env not found. Create it (see .env.example)." -ForegroundColor Red
    exit 1
}

Get-Content $envFile -Encoding UTF8 | ForEach-Object {
    $line = $_.Trim()
    if ($line -eq "" -or $line.StartsWith("#")) { return }
    $idx = $line.IndexOf("=")
    if ($idx -lt 1) { return }
    $name = $line.Substring(0, $idx).Trim()
    $val = $line.Substring($idx + 1).Trim().Trim('"').Trim("'")
    Set-Item -Path "env:$name" -Value $val
}

if ($env:LLM_API_KEY -match "[^\x00-\x7F]") {
    Write-Host "[!] LLM_API_KEY in .env contains non-ASCII chars (maybe a masked key with bullets was pasted). Put the real key in .env." -ForegroundColor Red
    exit 1
}

python -m src.main @Rest
