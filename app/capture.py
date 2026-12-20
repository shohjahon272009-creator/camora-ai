"""Kadr oluvchi: alohida oqim, faqat eng yangi kadrni saqlaydi."""
import os
import threading
import time

import cv2

# DirectShow faqat Windows'da bor; Linux va macOS'da OpenCV o'zi tanlaydi
WEBCAM_API = cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_ANY


class Capture:
    def __init__(self, source: str):
        self.source = source
        self.frame = None
        self.ts = 0.0
        self.seq = 0
        self.connected = False
        self.disconnected_since: float | None = time.time()
        self._lock = threading.Lock()
        self._stop = False
        self._reopen = False
        self._thread = threading.Thread(target=self._run, daemon=True, name="capture")

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop = True

    def set_source(self, source: str):
        self.source = source
        self._reopen = True

    def get(self):
        with self._lock:
            return self.frame, self.ts, self.seq

    def _open(self):
        s = self.source.strip()
        if s.isdigit():
            cap = cv2.VideoCapture(int(s), WEBCAM_API)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
            return cap, False
        is_file = "://" not in s
        if is_file:
            return cv2.VideoCapture(s, cv2.CAP_FFMPEG), True
        # uzilgan IP-kamera oqimni osib qo'ymasin: 5 s javob bo'lmasa, qayta ulanadi
        return cv2.VideoCapture(s, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000,
                                                    cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000]), False

    def _run(self):
        while not self._stop:
            self._reopen = False
            cap, is_file = self._open()
            if not cap.isOpened():
                cap.release()
                self._down()
                self._pause()
                continue
            fps = cap.get(cv2.CAP_PROP_FPS) or 25
            delay = 1.0 / fps if is_file and 1 < fps < 121 else 0.0
            fails = 0
            while not self._stop and not self._reopen:
                t = time.time()
                ok, frame = cap.read()
                if not ok or frame is None:
                    if is_file:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)  # faylni boshidan
                        fails += 1
                        if fails > 3:
                            break
                        continue
                    fails += 1
                    if fails > 20:
                        break
                    time.sleep(0.05)
                    continue
                fails = 0
                with self._lock:
                    self.frame, self.ts, self.seq = frame, time.time(), self.seq + 1
                self.connected = True
                self.disconnected_since = None
                if delay:
                    time.sleep(max(0.0, delay - (time.time() - t)))
            cap.release()
            if self._reopen:            # boshqa manbaga o'tildi: eski kadr ko'rinib qolmasin
                with self._lock:
                    self.frame = None
                self._down()
            elif not self._stop:
                self._down()
                self._pause()

    def _pause(self):
        """Qayta ulanishdan oldin 5 s; manzil o'zgarsa yoki to'xtatilsa kutmaydi."""
        end = time.time() + 5
        while time.time() < end and not self._stop and not self._reopen:
            time.sleep(0.1)

    def _down(self):
        self.connected = False
        if self.disconnected_since is None:
            self.disconnected_since = time.time()
