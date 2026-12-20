"""Hodisa xizmati: klip, AI tekshiruv, baza, Telegram, dashboard (LLTD 5.7, 5.8)."""
import asyncio
import contextlib
import json
from datetime import datetime
import logging
import subprocess
import time

import cv2

from .config import CLIPS
from .db import Db, iso
from .geometry import polygon_bbox
from .rules import DEF_STAGES
from .vlm import Vlm

log = logging.getLogger("camora.events")
PRE_SEC, POST_SEC = 8.0, 2.0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def public(e: dict | None) -> dict | None:
    """Hodisaning dashboardga beriladigan ko'rinishi."""
    if e is None:
        return None
    return {k: v for k, v in e.items() if k != "tg_targets"}


def encode_clip(frames: list[tuple[float, bytes]], out_path: str) -> bool:
    if len(frames) < 5:
        return False
    span = frames[-1][0] - frames[0][0]
    fps = max(2.0, min(30.0, (len(frames) - 1) / span)) if span > 0 else 10.0
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "image2pipe", "-c:v", "mjpeg", "-framerate", f"{fps:.2f}",
           "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
           "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-movflags", "+faststart", out_path]
    try:
        r = subprocess.run(cmd, input=b"".join(j for _, j in frames), capture_output=True, timeout=30,
                           creationflags=NO_WINDOW)
        if r.returncode != 0:
            log.error("ffmpeg xatosi: %s", r.stderr.decode(errors="replace")[:300])
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        log.error("ffmpeg ishlamadi: %r", e)
        return False


def crop_table(frame, polygon, factor: float = 1.6, max_side: int = 768) -> bytes | None:
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = polygon_bbox([(x * w, y * h) for x, y in polygon])
    cx, cy, bw, bh = (x1 + x2) / 2, (y1 + y2) / 2, (x2 - x1) * factor, (y2 - y1) * factor
    a, b = max(0, int(cx - bw / 2)), max(0, int(cy - bh / 2))
    c, d = min(w, int(cx + bw / 2)), min(h, int(cy + bh / 2))
    if c - a < 16 or d - b < 16:
        return None
    crop = frame[b:d, a:c]
    m = max(crop.shape[:2])
    if m > max_side:
        crop = cv2.resize(crop, (int(crop.shape[1] * max_side / m), int(crop.shape[0] * max_side / m)))
    ok, jpg = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return jpg.tobytes() if ok else None


class Hub:
    """Dashboard WebSocket ulanishlari."""

    def __init__(self):
        self.clients: set = set()

    async def broadcast(self, msg: dict):
        data = json.dumps(msg, ensure_ascii=False)
        for ws in list(self.clients):
            try:
                await ws.send_text(data)
            except Exception:  # noqa: BLE001
                self.clients.discard(ws)


class _Wait:
    """Bitta o'tirish: xabarlar navbati va holati."""

    def __init__(self, sid: int):
        self.sid = sid
        self.eid: int | None = None             # kutish hodisasi
        self.alive = True                       # mehmon hali xizmatsiz kutyaptimi
        self.lock = asyncio.Lock()              # bosqichlar tartib bilan yuboriladi
        self.notice: list[tuple[int, int]] = [] # 1-bosqich xabarlari


class EventService:
    def __init__(self, db: Db, cams, vlm: Vlm, notifier, hub: Hub, get_stages=lambda: DEF_STAGES):
        self.get_stages = get_stages
        self.db, self.cams, self.vlm, self.notifier, self.hub = db, cams, vlm, notifier, hub
        self.waits: dict[int, _Wait] = {}       # zone_id -> o'tirish
        self.open: dict[tuple[str, int], int] = {}  # (kind, zone_id) -> event_id
        self.ollama_ok = False
        self.loop: asyncio.AbstractEventLoop | None = None

    # tahlil oqimidan chaqiriladi
    def submit(self, ev: dict):
        if self.loop is not None:
            asyncio.run_coroutine_threadsafe(self._safe(ev), self.loop)

    async def _safe(self, ev: dict):
        try:
            await self.handle(ev)
        except Exception:  # noqa: BLE001
            log.exception("hodisani qayta ishlashda xato: %s", ev.get("type"))

    async def handle(self, ev: dict):
        t, zid, ts = ev["type"], ev["zone_id"], ev["ts"]
        if t == "session_start":
            self.waits[zid] = _Wait(self.db.session_start(zid, ts, ev.get("demo", False)))
            if self.ollama_ok:
                self._prewarm = asyncio.create_task(self.vlm.prewarm())
        elif t == "served":
            w = self.waits.get(zid)
            if w:
                w.alive = False         # keyingi bosqichlar bekor
                self.db.session_served(w.sid, ts, ev["wait_sec"])
            await self._resolve(("wait", zid), ts, ev["wait_sec"], w)
        elif t == "unserved":
            await self._unserve(zid)
        elif t == "session_end":
            w = self.waits.pop(zid, None)
            if w:
                w.alive = False
                self.db.session_end(w.sid, ts)
            await self._resolve(("wait", zid), ts, None)
            if ev.get("unserved"):
                # xizmat ko'rsatilmagan stolda chek bo'lmaydi, shuning uchun chek tekshirilmaydi
                await self._left(ev, w)
            elif w:
                await self._receipt_check(zid, w.sid, ts, ev.get("demo", False))
        elif t == "queue_end":
            await self._resolve(("queue", zid), ts, ev.get("duration"))
        elif t == "wait_notice":
            await self._notice(ev)
        elif t == "wait_escalate":
            await self._escalate(ev)
        elif t == "wait_remind":
            await self._remind(ev)
        elif t in ("wait_alert", "queue_alert"):
            await self._alert(ev)

    async def _receipt_check(self, zid, sid, ts, demo):
        """Ombor/POS moduli ulangan bo'lsa: mehmon ketdi, chek bormi."""
        inv = getattr(self, "inventory", None)
        if inv is None or not inv.enabled:
            return
        zone = next((z for z in self.db.zones() if z["id"] == zid), None)
        sess = self.db.session_get(sid)
        if not zone or not sess:
            return
        seated = datetime.fromisoformat(sess["seated_at"].replace("Z", "+00:00")).timestamp()
        frame = self.cams.latest_clean(zid)
        asyncio.create_task(inv.check_receipt(zone, seated, ts, demo, frame))

    async def _resolve(self, key, ts, response_sec, w=None):
        # ofitsiantlar guruhiga faqat 1-bosqich ketgan bo'lishi mumkin, ular ham javob vaqtini ko'radi
        notice, eid = (w.notice if w else []), self.open.pop(key, None)
        if w:
            w.notice = []
        e = None
        if eid is not None:
            e = self.db.event_update(eid, resolved_at=iso(ts), response_sec=response_sec)
            await self.hub.broadcast({"type": "event_update", "event": public(e)})
        if response_sec is None:
            return
        targets = notice + ([tuple(x) for x in e["tg_targets"]] if e and e["status"] != "ai_rejected" else [])
        if targets:
            await self.notifier.send_resolved(e or {"kind": "wait", "response_sec": response_sec}, targets)

    async def _unserve(self, zid):
        """"Xodim" aslida mehmon ekan: kutish davom etadi, keyingi bosqichlar yana ishlaydi."""
        w = self.waits.get(zid)
        if w is None:
            return
        w.alive = True
        self.db.session_unserve(w.sid)
        if w.eid is not None:
            self.open[("wait", zid)] = w.eid
            e = self.db.event_update(w.eid, resolved_at=None, response_sec=None)
            await self.hub.broadcast({"type": "event_update", "event": public(e)})

    # --- klip va AI tekshiruv
    async def _clip(self, zid: int, t0: float, name: str) -> str | None:
        await asyncio.sleep(max(0.0, t0 + POST_SEC + 0.3 - time.time()))
        frames = self.cams.frames_between(zid, t0 - PRE_SEC, t0 + POST_SEC)
        return name if await asyncio.to_thread(encode_clip, frames, str(CLIPS / name)) else None

    async def _verify(self, ev: dict) -> dict | None:
        if ev.get("frame") is None or not ev.get("polygon") or not self.ollama_ok:
            return None
        jpg = await asyncio.to_thread(crop_table, ev["frame"], ev["polygon"])
        return await self.vlm.verify_table(jpg) if jpg else None

    def _zone_name(self, zid) -> str:
        return next((z["name"] for z in self.db.zones() if z["id"] == zid), f"Zona {zid}")

    def _roles(self, stage: int) -> list[str]:
        return self.get_stages()["stages"][stage - 1]["to"]

    # --- bosqichlar (TZ F-25, F-26)
    async def _notice(self, ev: dict):
        """1-bosqich: klipsiz qisqa xabar, hodisa yaratilmaydi."""
        w = self.waits.get(ev["zone_id"])
        if w is None:
            return
        async with w.lock:
            if not Vlm.should_send(await self._verify(ev)) or not w.alive:
                return
            w.notice = await self.notifier.send_notice(
                self._zone_name(ev["zone_id"]), ev["wait_sec"], self._roles(1), ev.get("demo", False))

    async def _alert(self, ev: dict):
        kind = "wait" if ev["type"] == "wait_alert" else "queue"
        zid, t0 = ev["zone_id"], ev["ts"]
        w = self.waits.get(zid) if kind == "wait" else None
        e = self.db.event_create(
            zone_id=zid, zone_name=self._zone_name(zid), session_id=w.sid if w else None,
            kind=kind, created_at=iso(t0), value_sec=round(ev.get("wait_sec", ev.get("duration", 0.0)), 1),
            people=ev.get("people", 0), demo=int(ev.get("demo", False)), stage=ev.get("stage"))
        eid = e["id"]
        self.open[(kind, zid)] = eid
        if w:
            w.eid = eid
        async with w.lock if w else contextlib.nullcontext():
            frame, snap = ev.get("frame"), None
            if frame is not None and await asyncio.to_thread(cv2.imwrite, str(CLIPS / f"{eid}.jpg"), frame):
                snap = f"{eid}.jpg"

            async def check():
                return await self._verify(ev) if kind == "wait" else None

            clip, verdict = await asyncio.gather(self._clip(zid, t0, f"{eid}.mp4"), check())
            send = Vlm.should_send(verdict)
            e = self.db.event_update(eid, clip=clip, snapshot=snap, vlm=verdict,
                                     status="new" if send else "ai_rejected")
            await self.hub.broadcast({"type": "event_new", "event": public(e)})
            if not send:
                log.info("hodisa %s AI tomonidan rad etildi: %s", eid, verdict)
                return
            targets = await self.notifier.send_event(
                e, str(CLIPS / clip) if clip else None, str(CLIPS / snap) if snap else None,
                self._roles(ev["stage"]) if kind == "wait" else None)
            if targets:
                e = self.db.event_update(eid, tg_targets=[list(t) for t in targets])
                if e["resolved_at"] and e["response_sec"] is not None:  # yuborilguncha xodim kelib bo'ldi
                    await self.notifier.send_resolved(e, targets)

    async def _escalate(self, ev: dict):
        """Keyingi bosqich: o'sha hodisa yuqoriroq odamga yangi klip bilan ketadi."""
        w = self.waits.get(ev["zone_id"])
        if w is None or w.eid is None:
            return
        async with w.lock:
            tmp = f"esc_{w.eid}.mp4"
            clip, verdict = await asyncio.gather(self._clip(ev["zone_id"], ev["ts"], tmp), self._verify(ev))
            try:
                e = self.db.event(w.eid)
                # xodim keldi, menejer "noto'g'ri" dedi yoki AI mehmonni ko'rmadi: yuborilmaydi
                if not w.alive or e["status"] == "false" or not Vlm.should_send(verdict):
                    return
                upd = {"stage": ev["stage"]}
                if e["status"] == "ai_rejected":
                    upd.update(status="new", vlm=verdict)
                e = self.db.event_update(w.eid, **upd)
                await self.hub.broadcast({"type": "event_update", "event": public(e)})
                shown = {**e, "value_sec": ev["wait_sec"], "created_at": iso(ev["ts"]), "vlm": verdict}
                targets = await self.notifier.send_event(
                    shown, str(CLIPS / clip) if clip else None,
                    str(CLIPS / e["snapshot"]) if e["snapshot"] else None, self._roles(ev["stage"]))
                if targets:
                    e = self.db.event(w.eid)
                    e = self.db.event_update(w.eid, tg_targets=e["tg_targets"] + [list(t) for t in targets])
                    if e["resolved_at"] and e["response_sec"] is not None:
                        await self.notifier.send_resolved(e, targets)
            finally:
                (CLIPS / tmp).unlink(missing_ok=True)

    async def _remind(self, ev: dict):
        w = self.waits.get(ev["zone_id"])
        if w is None or w.eid is None:
            return
        async with w.lock:
            e = self.db.event(w.eid)
            if w.alive and e["status"] not in ("false", "ai_rejected"):
                await self.notifier.send_reminder(e, ev["wait_sec"], self._roles(2), [tuple(t) for t in e["tg_targets"]])

    async def _left(self, ev: dict, w):
        """TZ F-27: mehmon xizmat olmasdan ketdi. left_at: u oxirgi marta ko'ringan payt."""
        t0, zid = ev["left_at"], ev["zone_id"]
        waited = self.db.event(w.eid) if w and w.eid is not None else None
        # kutish signali yolg'on deb topilgan bo'lsa, "ketish" ham yolg'on
        bad = waited is not None and waited["status"] in ("false", "ai_rejected")
        e = self.db.event_create(
            zone_id=zid, zone_name=self._zone_name(zid), session_id=w.sid if w else None, kind="left",
            created_at=iso(t0), resolved_at=iso(t0), value_sec=round(ev["wait_sec"], 1), people=ev.get("people", 0),
            demo=int(ev.get("demo", False)), status="ai_rejected" if bad else "new")
        eid, snap = e["id"], None
        frames = self.cams.frames_between(zid, t0 - PRE_SEC, t0 + POST_SEC)
        if frames:
            _, jpg = min(frames, key=lambda f: abs(f[0] - (t0 - 1)))
            await asyncio.to_thread((CLIPS / f"{eid}.jpg").write_bytes, jpg)
            snap = f"{eid}.jpg"
        clip = await self._clip(zid, t0, f"{eid}.mp4")
        e = self.db.event_update(eid, clip=clip, snapshot=snap)
        await self.hub.broadcast({"type": "event_new", "event": public(e)})
        if bad:
            return
        targets = await self.notifier.send_event(
            e, str(CLIPS / clip) if clip else None, str(CLIPS / snap) if snap else None)
        if targets:
            self.db.event_update(eid, tg_targets=[list(t) for t in targets])

    async def feedback(self, eid: int, status: str, by: str) -> dict | None:
        e = self.db.event_feedback(eid, status, by)
        if e:
            await self.hub.broadcast({"type": "event_update", "event": public(e)})
        return e

    # fon vazifalari
    def state(self, demo: bool) -> dict:
        return {"cameras": self.cams.state(), "demo": demo, "ollama": self.ollama_ok,
                "model": self.cams.detector.backend}

    async def watch(self, get_demo, keep_days: int):
        """Har soniyada holat; kamera uzilishi; Ollama; eski kliplarni tozalash."""
        warned: dict[int, str] = {}     # uzilgani aytilgan kameralar
        warmed, n = False, 0
        while True:
            try:
                await self.hub.broadcast({"type": "state", **self.state(get_demo())})
                off, long_off = self.cams.down(0), self.cams.down(60)
                for cid in [c for c in warned if c not in off]:
                    name = warned.pop(cid)
                    if cid in self.cams.units:      # o'chirilgan kamera haqida yozilmaydi
                        await self.notifier.send_text(f"{name} kamerasi qayta ulandi.")
                for cid in [c for c in long_off if c not in warned]:
                    warned[cid] = long_off[cid]
                    await self.notifier.send_text(f"{long_off[cid]} kamerasi bilan aloqa uzildi. Camora qayta ulanishga urinmoqda.")
                if n % 60 == 0:
                    self.ollama_ok = await self.vlm.ok()
                    if not self.ollama_ok:
                        warmed = False
                # odam topish modeli yuklangach isitiladi: aks holda qurilma tanlash sinovi buziladi
                if self.ollama_ok and not warmed and self.cams.ready:
                    warmed = True
                    self._warm = asyncio.create_task(self.vlm.warm())
                if n % 3600 == 0:
                    await asyncio.to_thread(self.cleanup, keep_days)
                n += 1
            except Exception:  # noqa: BLE001
                log.exception("kuzatuv vazifasida xato")
            await asyncio.sleep(1)

    def cleanup(self, keep_days: int):
        for r in self.db.old_media(iso(time.time() - keep_days * 86400)):
            for name in (r["clip"], r["snapshot"]):
                if name:
                    (CLIPS / name).unlink(missing_ok=True)
            self.db.event_update(r["id"], clip=None, snapshot=None)
