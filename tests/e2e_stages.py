"""Bosqichli xabar zanjiri haqiqiy vaqtda (TZ T-12, T-14), kamera, GPU va Ollama'siz.

Haqiqiy: server, tahlil oqimi, kuzatuvchi, qoidalar, ffmpeg klip, baza, xabar matnlari va qabul qiluvchilar.
Soxta: odamni topish (yozilgan ramkalar) va Telegram serveri. Bazaning nusxasida ishlaydi.
    python tests/e2e_stages.py [baza.db] [--serve]
"""
import os, sqlite3, sys, tempfile, threading, time
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp(prefix="camora_stages_"))
args = [a for a in sys.argv[1:] if a != "--serve"]
if args:                                        # haqiqiy bazaning nusxasi: migratsiya ham sinaladi
    a, b = sqlite3.connect(f"file:{args[0]}?mode=ro", uri=True), sqlite3.connect(TMP / "camora.db")
    a.backup(b); a.close(); b.close()
import cv2, numpy as np
vid = cv2.VideoWriter(str(TMP / "v.mp4"), cv2.VideoWriter_fourcc(*"mp4v"), 10, (640, 480))
for i in range(100):
    f = np.full((480, 640, 3), 70, np.uint8); cv2.rectangle(f, (i * 5, 20), (i * 5 + 30, 50), (90, 160, 90), -1); vid.write(f)
vid.release()
from app import config
config.DATA, config.CLIPS = TMP, TMP / "clips"
os.environ.update(TELEGRAM_BOT_TOKEN="1:soxta", TELEGRAM_STAFF_CHAT_IDS="-100", TELEGRAM_MANAGER_CHAT_IDS="11",
                  TELEGRAM_OWNER_CHAT_IDS="22", DASHBOARD_PASSWORD="e2e-sinov", SECRET_KEY="e2e", DETECT_FPS="10",
                  POS_PROVIDER="mock", OLLAMA_URL="http://127.0.0.1:9")
from app import bot, detector
SEAT = [None, None]                             # mehmon o'tirgan oraliq


class FakeDetector:
    backend = "soxta"
    def __init__(self, *a): pass
    def detect(self, frame):
        on = SEAT[0] and SEAT[0] <= time.time() < SEAT[1]
        return [(290, 150, 350, 300, .9)] if on else []


SENT = []
class FakeBot:
    """Telegram serveri o'rnida: nima, kimga, qachon ketganini yozadi."""
    async def _rec(self, kind, chat, text, **k):
        if kind == "video": assert Path(k["file"].path).stat().st_size > 1000
        SENT.append(SimpleNamespace(t=time.time() - (SEAT[0] or 0), kind=kind, chat=chat, text=text, reply=k.get("reply_to_message_id"), kb=bool(k.get("reply_markup"))))
        return SimpleNamespace(message_id=len(SENT))
    async def send_message(self, chat, text, **k): return await self._rec("matn", chat, text, **k)
    async def send_video(self, chat, f, caption, **k): return await self._rec("video", chat, caption, file=f, **k)
    async def send_photo(self, chat, f, caption, **k): return await self._rec("surat", chat, caption, **k)


async def start(self): self.bot = FakeBot()
async def stop(self): self.bot = None
detector.Detector = FakeDetector
bot.Notifier.start, bot.Notifier.stop = start, stop
from app import main
import httpx, uvicorn
srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=8011, log_level="warning"))
threading.Thread(target=srv.run, daemon=True).start()
c = httpx.Client(base_url="http://127.0.0.1:8011/api", timeout=20)
for _ in range(100):
    try:
        c.post("/login", json={"password": "e2e-sinov"}).raise_for_status(); break
    except httpx.HTTPError: time.sleep(.2)
old = sum(main.db._all("SELECT COUNT(*) n FROM events")[0].values())
print("eski hodisalar saqlangan:", old)
for x in c.get("/cameras").json(): c.delete(f"/cameras/{x['id']}")     # zonalari bilan
cam = c.post("/cameras", json={"name": "Zal", "kind": "hall", "mode": "manual", "source": str(TMP / "v.mp4")}).json()
c.post("/zones", json={"name": "Stol 4", "kind": "table", "camera_id": cam["id"], "polygon": [[.4, .5], [.6, .5], [.6, .7], [.4, .7]]}).raise_for_status()
c.put("/settings", json={"demo": True}).raise_for_status()
bad = c.get("/settings").json()["stages"]; bad["stages"][2]["sec"] = 60
fails = [] if c.put("/settings", json={"stages": bad}).status_code == 422 else ["noto'g'ri bosqich vaqti qabul qilindi"]
# kassa dasturi dashboarddan ulanadi: token qaytarilmaydi, boshqa manzilga ketmaydi
import http.server, json
SEEN = []
class Pos(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        SEEN.append(str(self.headers)); self.send_response(200); self.end_headers()
        self.wfile.write(json.dumps({"orders": [{"external_id": "A1", "table_ref": "9", "total": 50000, "status": "open",
            "opened_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}], "stock": [{"external_id": "un", "name": "Un", "unit": "kg", "qty": 40}]}).encode())
    def log_message(self, *a): pass
hs = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Pos); threading.Thread(target=hs.serve_forever, daemon=True).start()
pos = {"provider": "webhook", "url": f"http://127.0.0.1:{hs.server_port}/camora", "token": "maxfiy-sinov"}
c.put("/pos/config", json={"provider": "none"})      # simulyatorning soxta cheki qolmasin
r = c.put("/pos/config", json=pos); d = r.json()
if not (d["status"]["connected"] and d["status"]["orders_today"] == 1 and d["has_token"]): fails.append(f"kassa ulanmadi: {d}")
if "maxfiy-sinov" in r.text + c.get("/pos/config").text + c.get("/settings").text: fails.append("token tashqariga chiqdi")
if not any("maxfiy-sinov" in h for h in SEEN): fails.append("token kassaga yuborilmadi")
n = len(SEEN); c.put("/pos/config", json={**pos, "url": pos["url"] + "2", "token": None})
if len(SEEN) == n or any("maxfiy-sinov" in h for h in SEEN[n:]): fails.append("eski token yangi manzilga ketdi")
d = c.put("/pos/config", json={"provider": "none"}).json()
if d["status"]["enabled"]: fails.append("kassa uzilmadi")
print("kassa ulash tekshirildi, xatolar:", len(fails))
time.sleep(2)
SEAT[:] = [time.time(), time.time() + 48]
end = time.time() + 80
while time.time() < end and not any("ketib qoldi" in s.text and s.chat == 22 for s in SENT): time.sleep(.3)
for s in SENT: print(f"{s.t:5.1f} s  {s.kind:5} -> {s.chat:>4} {'[tugmalar]' if s.kb else ''} {s.text!r}")
want = [("matn", -100, "yondashing", 12, 14), ("video", 11, "mehmon kutyapti", 20, 25), ("matn", 11, "Eslatma", 35, 37),
        ("video", 22, "mehmon kutyapti", 40, 45), ("video", 11, "ketib qoldi", 62, 68), ("video", 22, "ketib qoldi", 62, 68)]
if len(SENT) != len(want): fails.append(f"{len(want)} o'rniga {len(SENT)} xabar")
for s, (k, chat, txt, lo, hi) in zip(SENT, want):
    if not (s.kind == k and s.chat == chat and txt in s.text and lo <= s.t <= hi): fails.append((k, chat, txt, round(s.t, 1)))
if len(SENT) > 2 and SENT[2].reply != 2: fails.append("eslatma menejer xabariga javob emas")
ev = c.get("/events").json(); print([(e["kind"], e["stage"], e["value_sec"], e["clip"], e["status"]) for e in ev[:2]], "ketib qolgan:", c.get("/stats/today").json()["left"])
print("NATIJA:", "hammasi o'tdi" if not fails else f"o'tmadi: {fails}", flush=True)
if "--serve" in sys.argv:
    while True: time.sleep(1)
srv.should_exit = True; time.sleep(1); sys.stdout.flush(); os._exit(bool(fails))
