# Camora'ni ishga tushirish. Dashboard: http://127.0.0.1:8000
Set-Location $PSScriptRoot
if (-not (Test-Path .env)) { Copy-Item .env.example .env; Write-Host ".env yaratildi: DASHBOARD_PASSWORD ni to'ldiring." }
# Sozlamani dastur o'qigandek o'qiydi (app/config.py): muhit o'zgaruvchisi ustun, " #" dan keyin izoh, qo'shtirnoq olinadi
function Get-CamoraSetting($name, $default) {
    $v = [Environment]::GetEnvironmentVariable($name)
    if (-not $v) {
        $m = Select-String -Path .env -Pattern ("^\s*" + $name + "\s*=(.*)$") | Select-Object -First 1
        if ($m) { $v = (($m.Matches[0].Groups[1].Value -split ' #', 2)[0]).Trim().Trim('"').Trim("'") }
    }
    if ($v) { return $v }
    return $default
}
if (-not (Get-CamoraSetting 'DASHBOARD_PASSWORD' '')) { Write-Host "DASHBOARD_PASSWORD bo'sh. .env fayliga parol yozing va qayta ishga tushiring: notepad .env" -ForegroundColor Yellow; exit 1 }
$model = Join-Path 'models' (Get-CamoraSetting 'DETECTOR_MODEL' 'dfine_s.onnx')
if (-not (Test-Path $model)) { Write-Host "Model topilmadi: $model. Avval yuklang: .\.venv\Scripts\python tools\model_yukla.py" -ForegroundColor Yellow; exit 1 }
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) { Write-Host "Diqqat: ffmpeg topilmadi, signal klipi yozilmaydi." -ForegroundColor Yellow }
# Camora o'z Ollama nusxasini 11435-portda, rasm keshisiz ishga tushiradi (kesh 8 GB RAM'da modelni to'xtatib qo'yadi)
$ollama = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
$busy = Get-NetTCPConnection -LocalPort 11435 -State Listen -ErrorAction SilentlyContinue
if ((Test-Path $ollama) -and -not $busy) {
    $env:OLLAMA_HOST = "127.0.0.1:11435"; $env:LLAMA_ARG_CACHE_RAM = "0"; $env:OLLAMA_NUM_PARALLEL = "1"
    Start-Process $ollama -ArgumentList "serve" -WindowStyle Hidden
}
& .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
