"""AI tekshiruv: Ollama orqali stol rasmini tekshirish (LLTD 5.8)."""
import asyncio
import base64
import json
import logging
import time

import httpx

PROMPT = (
    "Restaurant table photo. Answer in JSON. guests_seated: is at least one "
    "customer sitting at the table? staff_at_table: is a waiter or staff member "
    "standing at the table serving it? people_count: how many people are visible?"
)

# qwen3-vl:2b javobdan oldin uzoq "o'ylaydi" (12 s dan ko'p) va "think": false buni o'chirmaydi.
# Javob boshini o'zimiz yozib bersak, o'ylashni tashlab, JSON'ni davom ettiradi (taxminan 1 s).
# Kiyim qoidalari: savol va JSON kaliti, true = qoidada. Oshxona videosida sinalgan (tools/kamchilik_sinov.py).
# "Shippakmi?" deb so'ralsa model yopiq poyabzalni ham shippak deydi, teskari savolda adashmadi.
CHECKS = {
    "apron": ("Crop from a restaurant kitchen video. Look at the clothes of the person in the center. "
              "Is this person wearing an apron tied over the clothes? Answer only JSON with key apron (true or false).", "apron"),
    "shoes": ("Photo of feet. Do the shoes fully cover the feet like sneakers or boots? "
              "Answer only JSON with key covered (true or false).", "covered"),
    "head": ("Photo of a person's head. Is the person wearing a cap, hat, scarf or other head covering? "
             "Answer only JSON with key covered (true or false).", "covered"),
}

JSON_START = '{"guests_seated":'
OPTIONS = {"temperature": 0, "num_ctx": 2048, "num_predict": 80}  # kichik kontekst: 8 GB RAM
KEEP_ALIVE = "30m"
RECYCLE_EVERY = 200


class Vlm:
    def __init__(self, url: str, model: str, timeout: float = 10.0):
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._calls = 0
        self._last = -1e9
        self._bg: asyncio.Task | None = None

    async def ok(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.get(f"{self.url}/api/tags")
                r.raise_for_status()
                models = r.json().get("models", [])
            names = set()
            for m in models:
                for key in ("name", "model"):
                    if m.get(key):
                        names.add(m[key])
            return self.model in names
        except Exception:
            return False

    async def warm(self) -> None:
        """Modelni yuklab, isitadi. Rasm har safar yangi: bir xil rasm keshdan olinib, hech narsa isimaydi."""
        import cv2
        import numpy as np
        _, jpg = cv2.imencode(".jpg", np.random.randint(0, 255, (480, 480, 3), np.uint8))
        async with self._lock:
            await self._ask(jpg.tobytes(), timeout=180)

    async def prewarm(self) -> None:
        """Mehmon o'tirganda chaqiriladi: uzoq bo'sh turgan model signalgacha isib ulgursin."""
        if not self._lock.locked() and time.monotonic() - self._last > 20:
            await self.warm()

    async def _recycle(self) -> None:
        """Ollama har rasm uchun ~130 MB kesh yig'adi. 8 GB RAM to'lmasligi uchun model qayta yuklanadi."""
        async with self._lock:
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    await client.post(f"{self.url}/api/generate", json={"model": self.model, "keep_alive": 0})
            except Exception as e:
                logging.warning("VLM keshini tozalab bo'lmadi: %r", e)
        await self.warm()

    async def verify_table(self, jpeg: bytes) -> dict | None:
        try:
            async with asyncio.timeout(self.timeout):
                async with self._lock:
                    out = await self._ask(jpeg, self.timeout)
        except TimeoutError:
            logging.warning("VLM %s s ichida javob bermadi", self.timeout)
            return None
        self._maybe_recycle()
        return out

    async def check(self, rule: str, jpeg: bytes) -> bool | None:
        """Bitta kiyim qoidasi: True qoidada, False buzilgan. Stol tekshiruvi muhimroq, model band bo'lsa kutilmaydi."""
        if self._lock.locked():
            return None
        prompt, key = CHECKS[rule]
        try:
            async with asyncio.timeout(self.timeout):
                async with self._lock:
                    data = await self._chat(jpeg, prompt, f'{{"{key}":', self.timeout)
            if not isinstance(data[key], bool):
                raise ValueError("boolean emas")
            out = data[key]
        except Exception as e:
            logging.warning("Kiyim tekshiruvi muvaffaqiyatsiz: %r", e)
            return None
        self._maybe_recycle()
        return out

    def _maybe_recycle(self):
        if self._calls >= RECYCLE_EVERY:
            self._calls = 0
            self._bg = asyncio.create_task(self._recycle())

    async def _chat(self, jpeg: bytes, prompt: str, start: str, timeout: float) -> dict:
        body = {
            "model": self.model,
            "stream": False,
            "options": OPTIONS,
            "keep_alive": KEEP_ALIVE,
            "messages": [{
                "role": "user",
                "images": [base64.b64encode(jpeg).decode("ascii")],
                "content": prompt,
            }, {"role": "assistant", "content": "</think>\n\n" + start}],
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(f"{self.url}/api/chat", json=body)
            r.raise_for_status()
            self._calls += 1
            self._last = time.monotonic()
            content = r.json()["message"]["content"]
        if start not in content:
            content = start + content
        return json.JSONDecoder().raw_decode(content[content.index("{"):])[0]

    async def _ask(self, jpeg: bytes, timeout: float) -> dict | None:
        try:
            data = await self._chat(jpeg, PROMPT, JSON_START, timeout)
            guests = data["guests_seated"]
            staff = data["staff_at_table"]
            if not isinstance(guests, bool) or not isinstance(staff, bool):
                raise ValueError("boolean emas")
            count = data.get("people_count")
            if isinstance(count, bool) or not isinstance(count, int):
                count = None
            return {"guests_seated": guests, "staff_at_table": staff, "people_count": count}
        except Exception as e:
            logging.warning("VLM tekshiruvi muvaffaqiyatsiz: %r", e)
            return None

    @staticmethod
    def should_send(v: dict | None) -> bool:
        if v is None:
            return True
        return bool(v.get("guests_seated")) and not v.get("staff_at_table")
