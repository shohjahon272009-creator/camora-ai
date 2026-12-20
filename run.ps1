# Camora'ni ishga tushirish. Dashboard: http://127.0.0.1:8000
Set-Location $PSScriptRoot
if (-not (Test-Path .env)) { Copy-Item .env.example .env; Write-Host ".env yaratildi: DASHBOARD_PASSWORD ni to'ldiring." }
# Camora o'z Ollama nusxasini 11435-portda, rasm keshisiz ishga tushiradi (kesh 8 GB RAM'da modelni to'xtatib qo'yadi)
$ollama = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
$busy = Get-NetTCPConnection -LocalPort 11435 -State Listen -ErrorAction SilentlyContinue
if ((Test-Path $ollama) -and -not $busy) {
    $env:OLLAMA_HOST = "127.0.0.1:11435"; $env:LLAMA_ARG_CACHE_RAM = "0"; $env:OLLAMA_NUM_PARALLEL = "1"
    Start-Process $ollama -ArgumentList "serve" -WindowStyle Hidden
}
& .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
