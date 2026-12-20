"""Kameralar: IP manzildan oqim manzilini yasash, ulanishni tekshirish, har kameraga alohida tahlil (TZ F-01, F-04)."""
from __future__ import annotations

import base64
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

import cv2
import numpy as np

from .capture import WEBCAM_API, Capture
from .pipeline import Analyzer

MAX_CAMERAS = 4                 # bitta noutbuk GPU'si uchun chegara
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")

# Ishlab chiqaruvchilarning standart yo'llari: sxema, port, asosiy oqim, yengil oqim. {ch} = kanal raqami
BRANDS = {
    "hikvision": ("rtsp", 554, "/Streaming/Channels/{ch}01", "/Streaming/Channels/{ch}02"),
    "dahua": ("rtsp", 554, "/cam/realmonitor?channel={ch}&subtype=0", "/cam/realmonitor?channel={ch}&subtype=1"),
    "tapo": ("rtsp", 554, "/stream1", "/stream2"),
    "phone": ("http", 8080, "/video", "/video"),        # Android "IP Webcam" ilovasi
    "other": ("rtsp", 554, None, None),                 # yo'lni foydalanuvchi yozadi
}


def _bad_ip(s: str) -> bool:
    """Faqat raqam va nuqtadan iborat, lekin IPv4 emas."""
    p = s.split(".")
    return re.fullmatch(r"[\d.]+", s) is not None and not (
        len(p) == 4 and all(x.isdigit() and int(x) < 256 for x in p))


def build_source(c: dict) -> str:
    """Forma maydonlaridan oqim manzili. Xatoda ValueError, matni foydalanuvchiga ko'rsatiladi."""
    if c["mode"] == "manual":
        s = (c.get("source") or "").strip()
        if s.isdigit() or re.fullmatch(r"(rtsps?|https?)://\S+", s) or (s and "://" not in s and Path(s).is_file()):
            return s
        raise ValueError("Veb-kamera raqami, rtsp:// manzil yoki mavjud video fayl yo'lini kiriting")
    host = (c.get("host") or "").strip()
    if not HOST_RE.fullmatch(host) or _bad_ip(host):
        raise ValueError("IP manzil noto'g'ri. Namuna: 192.168.1.64")
    scheme, port, main, light = BRANDS[c["brand"]]
    path = (c.get("path") or "").strip() if main is None else (light if c.get("light") else main)
    if main is None and not re.fullmatch(r"/\S*", path):
        raise ValueError("Oqim yo'lini / bilan boshlab yozing. Namuna: /live/ch0")
    auth = ""
    if c.get("user"):
        auth = quote(c["user"], safe="")
        if c.get("password"):
            auth += ":" + quote(c["password"], safe="")
        auth += "@"
    return f"{scheme}://{auth}{host}:{c.get('port') or port}{path.replace('{ch}', str(c.get('channel') or 1))}"


def mask(source: str) -> str:
    """Ekranga parolsiz ko'rinish."""
    return re.sub(r"(://[^:/@\s]*):[^/\s]*@", r"\1:***@", source)


def public(cam: dict) -> dict:
    conf = {k: v for k, v in cam["conf"].items() if k != "password"}
    if "source" in conf:
        conf["source"] = mask(conf["source"])
    return {"id": cam["id"], "name": cam["name"], "kind": cam["kind"], "conf": conf,
            "has_password": bool(cam["conf"].get("password")), "address": mask(cam["source"])}


def as_image(jpg: bytes) -> dict:
    return {"ok": True, "image": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()}


def _fail(text: str) -> dict:
    return {"ok": False, "error": text}


def probe(source: str, timeout: float = 12.0) -> dict:
    """Kameradan bitta kadr olib ko'radi, xato bo'lsa sababini oddiy so'z bilan aytadi."""
    if source.isdigit():
        cap = cv2.VideoCapture(int(source), WEBCAM_API)
        ok, frame = cap.read() if cap.isOpened() else (False, None)
        cap.release()
        if not ok:
            return _fail("Veb-kamera ochilmadi. Uni boshqa dastur ishlatayotgan bo'lishi mumkin.")
        return as_image(cv2.imencode(".jpg", frame)[1].tobytes())

    if "://" in source:
        u = urlsplit(source)
        try:
            port = u.port or {"http": 80, "https": 443}.get(u.scheme, 554)
            socket.create_connection((u.hostname, port), timeout=4).close()
        except socket.gaierror:
            return _fail("Bunday manzil topilmadi. IP manzilni tekshiring.")
        except (OSError, ValueError):
            return _fail("Kamera javob bermadi. IP manzil va portni tekshiring, kamera va kompyuter bitta tarmoqda bo'lsin.")
    opts = ["-rtsp_transport", "tcp"] if source.startswith("rtsp") else []
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", *opts, "-i", source, "-frames:v", "1",
                            "-vf", "scale='min(960,iw)':-2", "-f", "image2pipe", "-c:v", "mjpeg", "-"],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return _fail("Kamera ulandi, lekin tasvir yubormadi. Kamera turi va kanal raqamini tekshiring.")
    if r.stdout and cv2.imdecode(np.frombuffer(r.stdout, np.uint8), cv2.IMREAD_COLOR) is not None:
        return as_image(r.stdout)
    err = r.stderr.decode(errors="replace")         # ichida manzil va parol bo'lishi mumkin: tashqariga chiqmaydi
    if re.search(r"\b40[13]\b|nauthorized", err):
        return _fail("Login yoki parol noto'g'ri.")
    if re.search(r"\b404\b|Not Found", err):
        return _fail("Kamera topildi, lekin oqim yo'li mos kelmadi. Kamera turi va kanal raqamini tekshiring.")
    return _fail("Qurilma javob berdi, lekin tasvir o'qilmadi. Kamera turini tekshiring.")


class SharedDetector:
    """Model xotiraga bir marta yuklanadi, kameralar uni navbat bilan ishlatadi."""

    def __init__(self, make):
        self._make, self._lock = make, threading.Lock()
        self.net, self.error = None, None

    def get(self):
        with self._lock:
            if self.net is None:  # xato eslab qolinmaydi: tahlil oqimi 60 s dan keyin qayta so'raydi
                try:
                    self.net = self._make()
                    self.error = None
                except Exception as e:  # noqa: BLE001
                    self.error = repr(e)
                    raise
        return self

    def detect(self, frame):
        with self._lock:
            return self.net.detect(frame)

    @property
    def backend(self) -> str:
        return self.net.backend if self.net else ("xato" if self.error else "yuklanmoqda")


class Cameras:
    """Har kameraga bitta kadr oluvchi va bitta tahlilchi. Baza o'zgarsa `reload()` farqni qo'llaydi."""

    def __init__(self, db, make_detector, get_demo, get_stages, fps: float, on_event):
        self.db, self.get_demo, self.get_stages = db, get_demo, get_stages
        self.fps, self.on_event = fps, on_event
        self.detector = SharedDetector(make_detector)
        self.units: dict[int, SimpleNamespace] = {}

    def reload(self):
        cams = {c["id"]: c for c in self.db.cameras()}
        zones: dict[int, list] = {cid: [] for cid in cams}
        for z in self.db.zones():
            zones.setdefault(z["camera_id"], []).append(z)
        for cid in [c for c in self.units if c not in cams]:
            u = self.units.pop(cid)
            u.analyzer.stop()
            u.capture.stop()
        for cid, c in cams.items():
            u = self.units.get(cid)
            if u is None:
                cap = Capture(c["source"])
                an = Analyzer(cap, self.detector.get, zones[cid], self.get_demo(), self.fps,
                              on_event=self.on_event, stages=self.get_stages())
                self.units[cid] = SimpleNamespace(cam=c, capture=cap, analyzer=an)
                cap.start()
                an.start()
                continue
            u.cam = c
            u.analyzer.set_zones(zones[cid])
            if u.capture.source != c["source"]:
                u.capture.set_source(c["source"])

    def stop(self):
        for u in self.units.values():
            u.analyzer.stop()
            u.capture.stop()

    def set_demo(self, flag: bool):
        for u in self.units.values():
            u.analyzer.set_demo(flag)

    def set_stages(self, stages: dict):
        for u in self.units.values():
            u.analyzer.set_stages(stages)

    def _of_zone(self, zone_id: int):
        z = next((z for z in self.db.zones() if z["id"] == zone_id), None)
        return self.units.get(z["camera_id"]) if z else None

    def frames_between(self, zone_id: int, t0: float, t1: float) -> list[tuple[float, bytes]]:
        u = self._of_zone(zone_id)
        return u.analyzer.frames_between(t0, t1) if u else []

    def latest_clean(self, zone_id: int):
        u = self._of_zone(zone_id)
        return u.analyzer.latest_clean if u else None

    @property
    def ready(self) -> bool:
        """Model yuklandi yoki yuklanmasligi aniq bo'ldi."""
        return self.detector.backend != "yuklanmoqda"

    def state(self) -> list[dict]:
        out = []
        for cid, u in self.units.items():
            a, on = u.analyzer, u.capture.connected
            out.append({"id": cid, "name": u.cam["name"], "kind": u.cam["kind"], "connected": on,
                        "fps": a.fps if on else 0.0, "det_ms": a.det_ms, "loop_ms": a.loop_ms,
                        "error": bool(a.loop_error or a.model_error),   # tahlil ishlamayapti (matni faqat logda)
                        "zones": a.state + (a.extra if u.cam["kind"] == "kitchen" else [])})
        return out

    def down(self, sec: float) -> dict[int, str]:
        """sec soniyadan uzoq uzilgan kameralar: raqami va nomi."""
        now = time.time()
        return {cid: u.cam["name"] for cid, u in self.units.items()
                if u.capture.disconnected_since and now - u.capture.disconnected_since > sec}
