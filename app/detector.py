"""Odamni topish: D-FINE small (Hugging Face, Apache-2.0), OpenVINO orqali.

Nano modeli tezroq, lekin qorong'i va to'silgan odamlarni topmadi (ishonch 0,3-0,4);
small o'sha kadrda 0,7-0,8 berdi. DirectML (onnxruntime) noto'g'ri natija beradi, ishlatilmaydi.
"""
import time

import cv2
import numpy as np

from .config import DATA, MODELS
from .geometry import iou

PERSON = 0


def _prep(frame: np.ndarray, size: int = 640) -> np.ndarray:
    x = cv2.resize(frame, (size, size), interpolation=cv2.INTER_LINEAR)
    x = cv2.cvtColor(x, cv2.COLOR_BGR2RGB)
    return np.ascontiguousarray(x.transpose(2, 0, 1)[None], dtype=np.float32) / 255.0


def _inside(a, b) -> float:
    """a ramkaning qancha qismi b ichida (0..1). Bosh va tana alohida ramka bo'lib chiqqanda ishlatiladi."""
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    area = (a[2] - a[0]) * (a[3] - a[1])
    return ix * iy / area if area > 0 else 0.0


class _Net:
    def __init__(self, core, model, device: str):
        self.device = device
        self.c = core.compile_model(model, device, {"PERFORMANCE_HINT": "LATENCY"})
        self.req = self.c.create_infer_request()
        self.li = self.bi = None
        for i, o in enumerate(self.c.outputs):
            last = o.partial_shape[-1]
            n = last.get_length() if last.is_static else -1
            if "logits" in o.names or n == 80:
                self.li = i
            elif "pred_boxes" in o.names or n == 4:
                self.bi = i
        if self.li is None or self.bi is None:
            raise RuntimeError("model chiqishlari topilmadi")

    def run(self, x):
        self.req.infer({0: x})
        return self.req.get_output_tensor(self.li).data[0], self.req.get_output_tensor(self.bi).data[0]


class Detector:
    def __init__(self, device: str = "AUTO", model: str = "dfine_s.onnx", size: int = 544, min_score: float = 0.25):
        import openvino as ov
        self.min_score = min_score
        self.size = size
        core = ov.Core()
        cache = DATA / "ov_cache"
        cache.mkdir(parents=True, exist_ok=True)
        core.set_property({"CACHE_DIR": str(cache)})
        m = core.read_model(str(MODELS / model))
        m.reshape({m.inputs[0].any_name: [1, 3, size, size]})
        device = device.strip() or "AUTO"
        choice = cache / f"{model}.{size}.device"   # avvalgi tanlov: keyingi safar sinovsiz, tez yuklanadi
        if device.upper() == "AUTO" and choice.exists():
            device = choice.read_text().strip()
        try:
            self.net = _Net(core, m, device) if device.upper() != "AUTO" else self._pick(core, m, size)
        except Exception:  # noqa: BLE001
            choice.unlink(missing_ok=True)
            self.net = self._pick(core, m, size)
        choice.write_text(self.net.device)
        self.backend = f"openvino:{self.net.device}"

    @staticmethod
    def _pick(core, m, size) -> _Net:
        """Har qurilmani sinab, to'g'ri natija beradigan eng tezini tanlaydi."""
        sample = MODELS / "test.jpg"   # bo'lmasa tasodifiy kadr bilan sinaladi (ogohlantirishsiz)
        img = cv2.imread(str(sample)) if sample.exists() else None
        x = _prep(img, size) if img is not None else np.random.rand(1, 3, size, size).astype(np.float32)
        best, best_ms, ref = None, 1e9, None
        for dev in ["CPU"] + [d for d in core.available_devices if d != "CPU"]:
            try:
                net = _Net(core, m, dev)
                net.run(x)
                t = time.perf_counter()
                for _ in range(5):
                    logits, _ = net.run(x)
                ms = (time.perf_counter() - t) / 5 * 1000
                top = float(logits.max())
                if ref is None:
                    ref = top
                good = abs(top - ref) < 0.5
                print(f"[detector] {dev}: {ms:.0f} ms, {'to`g`ri' if good else 'NOTO`G`RI natija'}")
                if good and ms < best_ms:
                    best, best_ms = net, ms
            except Exception as e:  # noqa: BLE001
                print(f"[detector] {dev}: ishlamadi ({str(e)[:80]})")
        if best is None:
            raise RuntimeError("hech bir qurilmada model ishlamadi")
        print(f"[detector] tanlandi: {best.device} ({best_ms:.0f} ms)")
        return best

    def detect(self, frame: np.ndarray) -> list[tuple[float, float, float, float, float]]:
        """BGR kadr -> [(x1, y1, x2, y2, score)] piksellarda, faqat odamlar."""
        h, w = frame.shape[:2]
        logits, boxes = self.net.run(_prep(frame, self.size))
        score = 1.0 / (1.0 + np.exp(-logits[:, PERSON].astype(np.float32)))
        keep = score >= self.min_score
        dets = sorted(((float((cx - bw / 2) * w), float((cy - bh / 2) * h), float((cx + bw / 2) * w),
                        float((cy + bh / 2) * h), float(s)) for (cx, cy, bw, bh), s in zip(boxes[keep], score[keep])),
                      key=lambda d: -d[4])
        out: list = []
        for d in dets:  # bir odamga tushgan takroriy ramkalarni olib tashlash
            if all(iou(d, o) < 0.7 and not (d[4] < 0.6 and _inside(d, o) > 0.85) for o in out):
                out.append(d)
        return out
