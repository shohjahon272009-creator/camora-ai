"""Tahlil oqimi: topish -> kuzatish -> qoidalar -> chizish -> bufer."""
import threading
import time
from collections import deque

import cv2
import numpy as np

from .capture import Capture
from .detector import Detector
from .rules import RuleEngine, ZoneCfg
from .tracker import Tracker

BUFFER_SEC = 27.0  # "ketib qoldi" mehmon turganidan 15 s keyin ma'lum bo'ladi, klip esa 8 s oldindan boshlanadi
STREAM_W = 960
MODEL_RETRY_SEC = 60.0  # model yuklanmasa shuncha kutib qayta uriniladi
ERR_LOG_SEC = 10.0      # bir xil xato logni to'ldirmasin: shuncha soniyada bir marta yoziladi
C_BOX = (238, 211, 34)  # logodagi havorang #22D3EE (BGR)
C_ZONE = {"BOSH": (160, 160, 160), "TINCH": (160, 160, 160), "KUTMOQDA": (0, 200, 255),
          "XIZMATDA": (90, 200, 90), "SIGNAL": (70, 70, 240), "NAVBAT": (70, 70, 240)}
LABEL = {"BOSH": "Bo'sh", "TINCH": "Tinch", "KUTMOQDA": "Kutmoqda", "XIZMATDA": "Xizmatda",
         "SIGNAL": "SIGNAL", "NAVBAT": "NAVBAT"}


def _ascii(s: str) -> str:
    s = s.replace("\u2019", "'").replace("\u02bb", "'").replace("\u2018", "'")
    return s.encode("ascii", "replace").decode()


def mmss(sec: float) -> str:
    sec = int(max(0, sec))
    return f"{sec // 60:02d}:{sec % 60:02d}"


class Analyzer:
    def __init__(self, capture: Capture, make_detector, zones: list[dict], demo: bool, fps: float, on_event,
                 stages: dict | None = None):
        self.capture = capture
        self.make_detector = make_detector  # model tahlil oqimida yuklanadi, server kutib qolmaydi
        self.detector: Detector | None = None
        self.model_error: str | None = None
        self.loop_error: str | None = None  # oxirgi kadr tahlilidagi xato; toza kadrdan keyin None
        self.cfgs = [self._cfg(z) for z in zones]
        self.fps_target = fps
        self.on_event = on_event            # callable(dict), boshqa oqimdan chaqiriladi
        self.engine = RuleEngine(list(self.cfgs), demo, stages)
        self.tracker = Tracker()
        self.demo = demo
        self.buffer: deque = deque()        # (ts, jpeg bytes), chizilgan kadrlar
        self.latest_jpeg: bytes | None = None
        self.latest_clean: np.ndarray | None = None
        self.latest: tuple | None = None    # (ts, toza kadr, [(iz raqami, ramka)]), kiyim tekshiruvi uchun
        self.marks: dict[int, list | None] = {}  # iz raqami -> kiyim kamchiliklari ([] hammasi joyida)
        self.extra: list[dict] = []         # jonli sahifadagi qo'shimcha holat qatorlari
        self.fps = 0.0
        self.det_ms = 0.0   # modelning o'rtacha vaqti
        self.loop_ms = 0.0  # bitta kadrning to'liq tahlil vaqti
        self.state: list[dict] = []
        self._lock = threading.Lock()
        self._pending_zones = None
        self._pending_demo = None
        self._pending_stages = None
        self._stop = False
        self._err_at = 0.0                  # oxirgi sikl xatosi logga yozilgan vaqt
        self._thread = threading.Thread(target=self._run, daemon=True, name="analyzer")

    @staticmethod
    def _cfg(z: dict) -> ZoneCfg:
        return ZoneCfg(id=z["id"], name=z["name"], kind=z["kind"], polygon=z["polygon"], wait_sec=z.get("wait_sec"),
                       seat_sec=z.get("seat_sec"), queue_n=z.get("queue_n"), queue_sec=z.get("queue_sec"))

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop = True

    def set_zones(self, zones: list[dict]):
        with self._lock:
            self._pending_zones = [self._cfg(z) for z in zones]

    def set_demo(self, flag: bool):
        with self._lock:
            self._pending_demo = flag

    def set_stages(self, stages: dict):
        with self._lock:
            self._pending_stages = stages

    def frames_between(self, t0: float, t1: float) -> list[tuple[float, bytes]]:
        with self._lock:
            return [(t, j) for t, j in self.buffer if t0 <= t <= t1]

    def _load_model(self) -> bool:
        """Model yuklanguncha qayta uriniladi; `stop()` bo'lsa False. Kutish kichik bo'laklarda: to'xtatish tez ishlasin."""
        while not self._stop:
            try:
                self.detector = self.make_detector()
                self.model_error = None
                return True
            except Exception as e:  # noqa: BLE001
                self.model_error = repr(e)
                print(f"[analyzer] model yuklanmadi, {MODEL_RETRY_SEC:g} soniyadan keyin qayta uriniladi: {e!r}")
            end = time.time() + MODEL_RETRY_SEC
            while not self._stop and time.time() < end:
                time.sleep(min(0.2, max(0.0, end - time.time())))
        return False

    def _run(self):
        if not self._load_model():
            return
        last_seq, last_start = -1, 0.0
        interval = 1.0 / self.fps_target
        ema = None
        while not self._stop:
            frame, ts, seq = self.capture.get()
            now = time.time()
            # yangi kadr kelganda va oldingi tahlildan yetarli vaqt o'tganda ishlaydi
            if frame is None or seq == last_seq or now - last_start < interval * 0.75:
                time.sleep(0.004)
                continue
            if last_start:
                period = now - last_start
                ema = period if ema is None or period > 2 else ema * 0.9 + period * 0.1
                self.fps = round(1.0 / ema, 1)
            last_start = now
            last_seq = seq
            with self._lock:
                if self._pending_zones is not None:
                    self.cfgs = self._pending_zones
                    self.engine.set_zones(list(self.cfgs))
                    self._pending_zones = None
                if self._pending_demo is not None:
                    self.demo = self._pending_demo
                    self.engine.set_demo(self.demo)
                    self._pending_demo = None
                if self._pending_stages is not None:
                    self.engine.set_stages(self._pending_stages)
                    self._pending_stages = None
            try:
                t_det = time.perf_counter()
                dets = self.detector.detect(frame)
                self.det_ms = round(self.det_ms * 0.9 + (time.perf_counter() - t_det) * 100, 1)
            except Exception as e:  # noqa: BLE001
                self.loop_error = repr(e)
                if time.time() - self._err_at >= ERR_LOG_SEC:
                    self._err_at = time.time()
                    print(f"[analyzer] topishda xato: {e!r}")
                time.sleep(0.2)
                continue
            err, events = None, []
            try:
                h, w = frame.shape[:2]
                tracks = self.tracker.update(dets, ts)
                events = self.engine.update(tracks, ts, w, h)
                state = self.engine.snapshot(ts)
                vis = self._draw(frame, tracks, state)
                ok, jpg = cv2.imencode(".jpg", vis, [cv2.IMWRITE_JPEG_QUALITY, 78])
                with self._lock:
                    self.latest_clean = frame
                    self.latest = (ts, frame, [(t.id, t.box) for t in tracks])
                    self.state = state
                    if ok:
                        self.latest_jpeg = jpg.tobytes()
                        self.buffer.append((ts, self.latest_jpeg))
                        while self.buffer and ts - self.buffer[0][0] > BUFFER_SEC:
                            self.buffer.popleft()
            except Exception as e:  # noqa: BLE001
                err = e                                 # kutilmagan xato oqimni o'ldirmasin
            # qoidalar hodisani bir marta chiqaradi: chizish yoki bitta hodisadagi xato qolganlarini yo'qotmasin
            for ev in events:
                try:
                    ev["demo"] = self.demo
                    if ev["type"] in ("wait_notice", "wait_alert", "wait_escalate", "queue_alert"):
                        ev["frame"] = frame
                        ev["polygon"] = next((z.polygon for z in self.engine_zones() if z.id == ev["zone_id"]), None)
                    self.on_event(ev)
                except Exception as e:  # noqa: BLE001
                    err = e
            if err is not None:
                self.loop_error = repr(err)             # panel kamerani "tahlil ishlamayapti" deb ko'rsatadi
                if time.time() - self._err_at >= ERR_LOG_SEC:
                    self._err_at = time.time()
                    print(f"[analyzer] kadrni tahlil qilishda xato: {err!r}")
                time.sleep(0.2)
                continue
            self.loop_error = None
            self.loop_ms = round(self.loop_ms * 0.9 + (time.time() - now) * 100, 1)

    def engine_zones(self) -> list[ZoneCfg]:
        return self.cfgs

    def _draw(self, frame, tracks, state):
        h, w = frame.shape[:2]
        scale = STREAM_W / w if w > STREAM_W else 1.0
        vis = cv2.resize(frame, (int(w * scale), int(h * scale))) if scale != 1.0 else frame.copy()
        vh, vw = vis.shape[:2]
        st = {s["zone_id"]: s for s in state}
        for z in self.engine_zones():
            s = st.get(z.id, {})
            color = C_ZONE.get(s.get("state", ""), (160, 160, 160))
            pts = np.array([[int(x * vw), int(y * vh)] for x, y in z.polygon], np.int32)
            if len(pts) < 3:
                continue
            overlay = vis.copy()
            cv2.fillPoly(overlay, [pts], color)
            cv2.addWeighted(overlay, 0.15, vis, 0.85, 0, vis)
            cv2.polylines(vis, [pts], True, color, 2, cv2.LINE_AA)
            text = f"{_ascii(z.name)}: {LABEL.get(s.get('state', ''), '')}"
            if s.get("wait_sec") is not None:
                text += f" {mmss(s['wait_sec'])}"
            elif z.kind == "queue":
                text += f" ({s.get('people', 0)})"
            x0, y0 = int(pts[:, 0].min()), max(22, int(pts[:, 1].min()) - 8)
            (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
            cv2.rectangle(vis, (x0, y0 - th - 8), (x0 + tw + 10, y0 + 4), (32, 28, 22), -1)
            cv2.putText(vis, text, (x0 + 5, y0 - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2, cv2.LINE_AA)
        for t in tracks:
            x1, y1, x2, y2 = (int(v * scale) for v in t.box)
            mark = self.marks.get(t.id)
            color = C_BOX if mark is None else C_ZONE["SIGNAL"] if mark else C_ZONE["XIZMATDA"]
            text = f"#{t.id}" + ("" if mark is None else " " + ", ".join(mark) if mark else " Qoidada")
            cv2.rectangle(vis, (x1, y1), (x2, y2), color, 3 if mark else 2)
            cv2.putText(vis, text, (max(2, x1 + 4), max(16, y1 + 18)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2, cv2.LINE_AA)
        return vis
