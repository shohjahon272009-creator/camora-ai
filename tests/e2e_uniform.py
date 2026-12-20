"""Kiyim qoidalari jonli zanjirda (TZ F-29): haqiqiy model, haqiqiy Ollama, oshxona videosi, vaqtinchalik baza.

Asosiy bazaga tegmaydi, Telegram'ga hech narsa yubormaydi. Ishga tushirish (asosiy server o'chiq holda):
    python tests/e2e_uniform.py "video.mp4"
Videodagi haqiqat: oq futbolkali xodim fartuksiz va ochiq shippakda, jigarrang kiyimli oshpaz fartukda va
yopiq poyabzalda, ikkalasida bosh kiyim bor.
"""
import os, shutil, sys, tempfile, threading, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="camora_kiyim_"))
from app import config
config.DATA, config.CLIPS = TMP, TMP / "clips"
if (ROOT / "data/ov_cache").exists():
    shutil.copytree(ROOT / "data/ov_cache", TMP / "ov_cache")
os.environ.update(TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_IDS="", DASHBOARD_PASSWORD="e2e-sinov", SECRET_KEY="e2e",
                  CAMERA_SOURCE=sys.argv[1], POS_PROVIDER="mock", POS_MOCK_PATH=str(TMP / "pos.json"), DETECT_SIZE="480")
from app import main
import httpx, uvicorn
srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=8010, log_level="warning"))
threading.Thread(target=srv.run, daemon=True).start()
c = httpx.Client(base_url="http://127.0.0.1:8010/api", timeout=20)
asks = []
real = main.vlm.check


async def check(rule, jpeg):
    t = time.time()
    r = await real(rule, jpeg)
    asks.append((rule, r, time.time() - t))
    n = len(asks)
    tid = next((q[0][1] for q in main.uniform.queue if q[2] is jpeg), 0)
    (OUT / f"{n:03d}_{rule}_{r}_iz{tid}.jpg").write_bytes(jpeg)
    return r

OUT = ROOT / "data/diag/kiyim"
OUT.mkdir(parents=True, exist_ok=True)
main.vlm.check = check
# har "qoida buzildi" xulosasi (xabar chiqmagani ham) kimga tegishli: oq futbolka = haqiqatan fartuksiz xodim
import cv2, numpy as np
from app import uniform
verdicts, alert = [], main.uniform._maybe_alert


def judged(cid, u, key, ts, full, box):
    light = uniform.shirt(cv2.imdecode(np.frombuffer(full, np.uint8), 1), box)[0] > 110
    verdicts.append((key[2], "oq (to'g'ri)" if light else "jigarrang (XATO)"))
    alert(cid, u, key, ts, full, box)


main.uniform._maybe_alert = judged


def wait(what, fn, limit):
    t = time.time()
    while time.time() - t < limit:
        try:
            if fn():
                print(f"OK   {what}: {time.time() - t:.1f} s", flush=True)
                return True
        except (httpx.HTTPError, KeyError, IndexError, AttributeError):
            pass
        time.sleep(0.25)
    print(f"XATO {what}", flush=True)


ok = True
try:
    ok &= bool(wait("server va kirish", lambda: c.post("/login", json={"password": "e2e-sinov"}).status_code == 200, 60))
    cam = c.get("/cameras").json()[0]["id"]
    c.put("/settings", json={"demo": True})
    ok &= bool(wait("model, kamera va Ollama", lambda: main.service.ollama_ok and main.service._warm.done()
                    and c.get("/state").json()["cameras"][0]["fps"] > 0, 240))
    r = c.put(f"/cameras/{cam}", json={"name": "Oshxona", "kind": "kitchen", "mode": "manual", "source": sys.argv[1]})
    print("kamera turi:", r.status_code, r.json().get("kind"), flush=True)
    t0, rows, fps = time.time(), [], []
    while time.time() - t0 < 170:                       # video 26 s, taxminan 6 marta aylanadi
        s = c.get("/state").json()["cameras"][0]
        fps.append(s["fps"])
        z = [(x["state"], x["hot"]) for x in s["zones"] if x["kind"] == "rule"]
        if z and (not rows or rows[-1][1] != z[0]):
            rows.append((round(time.time() - t0, 1), z[0]))
        time.sleep(0.5)
    time.sleep(5)
    ev = c.get("/events").json()
    print("holatlar:", rows)
    print("hodisalar:", [(e["kind"], e["zone_name"], e["note"], e["vlm"], e["clip"], e["snapshot"]) for e in ev])
    print("tezlik:", round(sum(fps) / len(fps), 1), "kadr/s; savollar:", len(asks),
          "o'rtacha", round(sum(a[2] for a in asks) / max(1, len(asks)), 2), "s; javobsiz:", sum(a[1] is None for a in asks))
    for k in ("apron", "shoes", "head"):
        a = [x[1] for x in asks if x[0] == k]
        print(f"  {k}: bor {a.count(True)}, yo'q {a.count(False)}")
    print("xulosalar:", {v: verdicts.count(v) for v in verdicts})
    ok &= not any("XATO" in v[1] for v in verdicts)
    for e in ev:
        for f in (e["clip"], e["snapshot"]):
            if f:
                shutil.copy(TMP / "clips" / f, OUT / f"hodisa_{e['id']}{Path(f).suffix}")
    notes = {e["note"] for e in ev}
    ok &= "Xodim fartuksiz ishlayapti" in notes
finally:
    srv.should_exit = True
    time.sleep(2)
print("NATIJA:", "o'tdi" if ok else "o'tmadi")
sys.stdout.flush()
os._exit(not ok)
