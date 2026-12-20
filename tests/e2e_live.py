"""To'liq zanjir sinovi: haqiqiy model, haqiqiy Ollama, video manba, vaqtinchalik baza.

Asosiy bazaga tegmaydi, Telegram'ga hech narsa yubormaydi. Ishga tushirish (asosiy server o'chiq holda):
    python tests/e2e_live.py
"""
import os, shutil, statistics, sys, tempfile, threading, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="camora_e2e_"))
from app import config
config.DATA, config.CLIPS = TMP, TMP / "clips"
if (ROOT / "data/ov_cache").exists():
    shutil.copytree(ROOT / "data/ov_cache", TMP / "ov_cache")
os.environ.update(TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_IDS="", DASHBOARD_PASSWORD="e2e-sinov", SECRET_KEY="e2e",
                  CAMERA_SOURCE=str(ROOT / "data/demo/kassa_demo.mp4"), POS_PROVIDER="mock",
                  POS_MOCK_PATH=str(TMP / "pos.json"), DETECT_SIZE=sys.argv[1] if len(sys.argv) > 1 else "480")
from app import inventory, main
inventory.MIN_SESSION_SEC, inventory.RECEIPT_GRACE_SEC = 10, 0   # chek signali chiqsa, darhol ko'rinsin
import httpx, uvicorn
srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=8010, log_level="warning"))
threading.Thread(target=srv.run, daemon=True).start()
c = httpx.Client(base_url="http://127.0.0.1:8010/api", timeout=20)
fails = []

def until(what, fn, limit):
    t = time.time()
    while time.time() - t < limit:
        try:
            r = fn()
            if r:
                print(f"OK   {what}: {time.time()-t:.1f} s", flush=True)
                return r
        except (httpx.HTTPError, KeyError, IndexError):
            pass
        time.sleep(0.25)
    print(f"XATO {what}: {limit} s da bo'lmadi", c.get("/state").json(), flush=True)
    fails.append(what)

def event(kind):
    return lambda: next((e for e in c.get("/events").json() if e["kind"] == kind and (e["clip"] or kind == "no_receipt")), None)

def fps():
    v = []
    for _ in range(12):
        s = c.get("/state").json()["cameras"][0]; v.append((s["fps"], s["det_ms"], s["loop_ms"])); time.sleep(1)
    m = [round(statistics.median(x), 1) for x in zip(*v)]
    print(f"     tezlik: {m[0]} kadr/s, model {m[1]} ms, kadr {m[2]} ms", flush=True)

try:
    until("server va kirish", lambda: c.post("/login", json={"password": "e2e-sinov"}).status_code == 200, 60)
    until("model va kamera", lambda: (s := c.get("/state").json())["model"].startswith("openvino") and s["cameras"][0]["fps"] > 0, 150)
    c.put("/settings", json={"demo": True})
    q = c.post("/zones", json={"name": "Kassa", "kind": "queue", "queue_n": 1, "queue_sec": 10,
                               "polygon": [[0, .48], [.62, .48], [.62, .74], [0, .74]]}).json()
    e = until("kassa videosida navbat signali", event("queue"), 60)
    if e: print("     ", {k: e[k] for k in ("people", "value_sec", "status", "clip")}); shutil.copy(TMP / "clips" / e["clip"], ROOT / "data/diag/e2e_navbat.mp4")
    until("Ollama isidi", lambda: main.service.ollama_ok and main.service._warm.done(), 200)
    fps()
    c.delete(f"/zones/{q['id']}")
    c.post("/zones", json={"name": "Stol 4", "kind": "table", "pos_table": "4",
                           "polygon": [[.147, .477], [.319, .477], [.332, .979], [.1225, .979]]})
    cam = c.get("/cameras").json()[0]["id"]
    c.put(f"/cameras/{cam}", json={"name": "Zal", "kind": "hall", "mode": "manual", "source": str(ROOT / "data/demo/stol_demo.mp4")})
    e = until("mehmon kutyapti signali", event("wait"), 120)
    if e:
        print("     ", {k: e[k] for k in ("people", "value_sec", "status", "clip", "vlm")}); shutil.copy(TMP / "clips" / e["clip"], ROOT / "data/diag/e2e_stol.mp4")
        if e["vlm"] is None: fails.append("AI tekshiruv javob bermadi")
        if c.post(f"/events/{e['id']}/feedback", json={"status": "confirmed"}).json().get("status") != "confirmed": fails.append("tasdiqlash")
    # videoda xodim kelmaydi: mehmon xizmatsiz ketgan bo'ladi ("chek yo'q" tests/test_stages.py da sinaladi)
    e = until("mehmon ketib qoldi signali", event("left"), 120)
    if e: print("     ", {k: e[k] for k in ("value_sec", "status", "clip")})
    if c.get("/events", params={"kind": "no_receipt"}).json(): fails.append("xizmatsiz ketgan mehmonga chek yo'q signali chiqdi")
finally:
    srv.should_exit = True; time.sleep(2)
print("NATIJA:", "hammasi o'tdi" if not fails else f"o'tmadi: {fails}")
sys.stdout.flush(); os._exit(bool(fails))
