param([switch]$Verify)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$cli = $env:SHIPREADY_CODEX_EXE
if (!$cli -and $env:CODEX_ELECTRON_RESOURCES_PATH) {
    $cli = Join-Path $env:CODEX_ELECTRON_RESOURCES_PATH 'codex.exe'
}
if (!$cli) {
    $pkg = Get-AppxPackage -Name OpenAI.Codex -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pkg) { $cli = Join-Path $pkg.InstallLocation 'app\resources\codex.exe' }
}
if (!$cli) { $cli = (Get-Command codex.exe -ErrorAction Stop).Source }
$env:SHIPREADY_CODEX_EXE = (Get-Item -LiteralPath $cli).FullName
$ErrorActionPreference = 'Continue'
$status = & $env:SHIPREADY_CODEX_EXE login status 2>&1 | Out-String
$ErrorActionPreference = 'Stop'
if ($LASTEXITCODE -ne 0 -or $status -notmatch 'ChatGPT') { throw 'Please sign in to Codex with ChatGPT first.' }
$env:SHIPREADY_ENABLE_SOL = '1'
if ($Verify) {
    $env:SHIPREADY_AI04_INTEGRATION = '1'
    $env:SHIPREADY_D_REAL_BROWSER = '1'
    $env:SHIPREADY_ENABLE_SOL = '0'
    & $python -m unittest discover -s tests -p 'test_v2_local_analysis.py'
    $failed = $LASTEXITCODE
    & $python -m unittest discover -s tests -p 'test_deterministic_advisory_safety.py'
    $failed += $LASTEXITCODE
    & $python -m unittest discover -s tests -p 'test_sol_provider.py'
    $failed += $LASTEXITCODE
    $env:SHIPREADY_ENABLE_SOL = '1'
    & $python -m scripts.check_sol --all
    exit ($failed + $LASTEXITCODE)
}
Write-Host 'Checking gpt-6.2-sol with synthetic data only...'
& $python -m scripts.check_sol
if ($LASTEXITCODE -ne 0) { Write-Warning 'Sol preflight failed. Opening ShipReady for local testing.'; $env:SHIPREADY_ENABLE_SOL = '0' }
& $python -m scripts.launch
exit $LASTEXITCODE
