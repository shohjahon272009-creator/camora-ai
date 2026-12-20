"""Kiyim qoidalari: oshxona kamerasida fartuk, oyoq kiyim va bosh kiyim (TZ F-29).

Faqat turi "Oshxona" bo'lgan kamerada ishlaydi. Bitta kadrga ishonilmaydi: har xodim va har qoida uchun
bir necha kadr olinadi, deyarli hammasi "qoidada emas" desagina hodisa yaratiladi. Kadr olish AI javobini
kutmaydi: xodim 5 soniya ko'rinib ketsa ham, olingan kadrlar keyin navbat bilan tekshiriladi.
"""
import asyncio
import logging
import time
from collections import deque

import cv2
import numpy as np

from .config import CLIPS
from .db import iso
from .events import encode_clip, public
from .geometry import iou

log = logging.getLogger("camora.uniform")
# qoida -> (ramkadagi yozuv, hodisa matni). Tartib: avval birinchisi tekshirib bo'linadi
RULES = {"apron": ("Fartuk yo'q", "Xodim fartuksiz ishlayapti"),
         "shoes": ("Ochiq shippak", "Xodim ochiq shippakda ishlayapti"),
         "head": ("Bosh kiyim yo'q", "Xodim bosh kiyimsiz ishlayapti")}
VOTES = 5               # xulosa uchun kerakli kadrlar soni
NO_SHARE = 0.9          # shuncha ulushi "yo'q" bo'lsa, qoida buzilgan
CLEAR = 3               # boshidan shuncha kadr "joyida" desa, qolgani so'ralmaydi
PERIOD, DEMO_PERIOD = 2.0, 0.6          # bitta xodimdan olinadigan kadrlar oralig'i, s
SWAP = 45.0             # ustki kiyim rangi (Lab) shuncha o'zgarsa, iz boshqa odamga o'tgan
QUEUE = 20              # har qoida uchun navbatdagi kadrlar chegarasi (xotira uchun)
RECHECK = 20.0          # xulosa chiqqach, shuncha soniyada bir qayta tekshiriladi
COOLDOWN, DEMO_COOLDOWN = 1800.0, 60.0  # bitta kameradan keyingi hodisagacha, s
FORGET_SEC = 60.0       # iz shuncha ko'rinmasa, ovozlari o'chiriladi
MIN_H, MIN_SHAPE = 0.25, 1.5            # odam bo'yi (kadrga nisbatan) va bo'y/en: tana to'liq ko'rinsin
PRE_SEC, POST_SEC = 6.0, 3.0


def verdict(votes: list[bool]) -> bool | None:
    """True: qoidada, False: buzilgan, None: hali noma'lum."""
    if len(votes) < VOTES:
        return True if len(votes) >= CLEAR and all(votes) else None
    last = votes[-2 * VOTES:]
    no = last.count(False) / len(last)
    return False if no >= NO_SHARE else True if no <= 0.5 else None


def usable(box, others, w: int, h: int) -> bool:
    """Tana to'liq ko'rinadigan, boshqa odam to'smagan ramkalargina so'raladi."""
    x1, y1, x2, y2 = box
    bw, bh = x2 - x1, y2 - y1
    if bw <= 0 or bh < MIN_H * h or bh < 120 or bh < MIN_SHAPE * bw:
        return False
    if (x1 < 3 or x2 > w - 3) and bw < 0.45 * bh:   # kadr chetida yarim ko'ringan
        return False
    return all(iou(box, o) < 0.2 for o in others)


def shirt(frame, box) -> np.ndarray:
    """Ustki kiyimning o'rtacha rangi. Iz raqami bir odamdan boshqasiga o'tib ketganini bilish uchun."""
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1
    p = frame[int(y1 + 0.22 * h):int(y1 + 0.42 * h), int(x1 + 0.3 * w):int(x2 - 0.3 * w)]
    return np.median(cv2.cvtColor(p, cv2.COLOR_BGR2LAB).reshape(-1, 3), axis=0)


def crop_part(frame, box, rule: str) -> bytes | None:
    """Qoidaga kerakli qism: fartuk uchun butun tana, qolganiga faqat bosh yoki oyoq (butun tanada model adashadi)."""
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = box
    bw, bh = x2 - x1, y2 - y1
    if rule == "head":
        if y1 < 2:
            return None                                 # boshi kadrdan tashqarida
        a = (x1 - 10, y1 - 0.06 * bh, x2 + 10, y1 + 0.24 * bh)
    elif rule == "shoes":
        if y2 > h - 0.01 * h:
            return None                                 # oyog'i kadrdan tashqarida
        a = (x1 - 10, y2 - 0.2 * bh, x2 + 10, y2 + 0.04 * bh)
    else:
        a = (x1 - 0.12 * bw, y1 - 0.05 * bh, x2 + 0.12 * bw, y2 + 0.05 * bh)
    c = frame[int(max(0, a[1])):int(min(h, a[3])), int(max(0, a[0])):int(min(w, a[2]))]
    m = max(c.shape[:2])
    k = 768 / m if rule == "apron" and m > 768 else 1.0 if rule == "apron" else min(640 / m, max(1.0, 320 / m))
    if k != 1.0:
        c = cv2.resize(c, None, fx=k, fy=k, interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_CUBIC)
    return cv2.imencode(".jpg", c, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes()


class UniformService:
    def __init__(self, db, cams, vlm, notifier, hub, get_demo, ready):
        self.db, self.cams, self.vlm, self.notifier, self.hub = db, cams, vlm, notifier, hub
        self.get_demo, self.ready = get_demo, ready     # ready(): Ollama ishlayaptimi
        self.votes: dict[tuple, list[bool]] = {}        # (kamera, iz, qoida) -> javoblar
        self.taken: dict[tuple, float] = {}             # oxirgi kadr olingan vaqt
        self.queue: deque = deque()                     # (kalit, ts, kesilgan rasm, to'liq kadr, ramka)
        self.held: dict[tuple[int, int], list] = {}     # xodim ko'ringan paytdagi klip kadrlari
        self.seen: dict[tuple[int, int], float] = {}    # (kamera, iz) -> oxirgi ko'ringan vaqt
        self.alerted: dict[tuple[int, str], float] = {} # (kamera, qoida) -> oxirgi hodisa vaqti
        self.color: dict[tuple[int, int], np.ndarray] = {}  # xodimning ustki kiyim rangi
        self._tasks: set = set()

    @property
    def rules(self) -> list[str]:
        on = self.db.get_setting("uniform") or {}
        return [r for r in RULES if on.get(r, r != "head")]     # bosh kiyim hali jonli sinalmagan: boshida o'chiq

    def kitchens(self) -> dict:
        return {cid: u for cid, u in list(self.cams.units.items()) if u.cam["kind"] == "kitchen"}

    def result(self, cid: int, tid: int) -> dict:
        """Bitta xodim: qoida -> xulosa."""
        return {r: verdict(self.votes.get((cid, tid, r), [])) for r in self.rules}

    def mark(self, cid: int, tid: int):
        """Ramka yozuvi: kamchiliklar ro'yxati, [] hammasi joyida, None hali noma'lum."""
        res = self.result(cid, tid)
        bad = [RULES[r][0] for r, v in res.items() if v is False]
        return bad if bad or True in res.values() else None

    def rows(self, cid: int, now: float | None = None) -> list[dict]:
        """Jonli sahifadagi holat qatori."""
        now = now or time.time()
        live = [k[1] for k, t in self.seen.items() if k[0] == cid and now - t < 2]
        bad = [RULES[r][0] for r in self.rules if any(self.result(cid, t)[r] is False for t in live)]
        if not self.rules:
            text = "Tekshiruv o'chiq"
        elif not self.ready():
            text = "AI ulanmagan"
        elif not live:
            text = "Xodim ko'rinmayapti"
        elif bad:
            text = ", ".join(bad)
        elif any(self.mark(cid, t) is None for t in live):
            text = "Tekshirilmoqda"
        else:
            text = "Qoidada"
        return [{"zone_id": -cid, "name": "Kiyim qoidasi", "kind": "rule", "state": text, "hot": bool(bad),
                 "wait_sec": None, "people": len(live)}]

    async def loop(self):
        async def every(step, pause):
            while True:
                try:
                    busy = await step()
                except Exception:  # noqa: BLE001
                    log.exception("kiyim tekshiruvida xato")
                    busy = False
                await asyncio.sleep(0 if busy else pause)
        await asyncio.gather(every(self.sample, 0.2), every(self.ask, 0.2))

    def _forget(self, k):
        self.held.pop(k, None)
        self.color.pop(k, None)
        self.queue = deque(q for q in self.queue if q[0][:2] != k)
        for d in (self.votes, self.taken):
            for x in [x for x in d if x[:2] == k]:
                del d[x]

    def _need(self, key, now, period) -> bool:
        """Shu xodim va qoida uchun yana kadr kerakmi."""
        v, wait = self.votes.get(key, []), sum(q[0] == key for q in self.queue)
        gap = now - self.taken.get(key, 0)
        if verdict(v) is not None:
            return gap >= RECHECK and not wait
        return gap >= period and (len(v) + wait < VOTES or not wait)

    async def sample(self):
        """Ko'rinib turgan xodimlardan kadr oladi. AI javobini kutmaydi."""
        now, units = time.time(), self.kitchens()
        waiting = {q[0][:2] for q in self.queue}
        for k in [k for k, t in self.seen.items() if k[0] not in units or now - t > FORGET_SEC and k not in waiting]:
            del self.seen[k]
            self._forget(k)
        if not self.rules or not self.ready() or any(q[0][0] not in units or q[0][2] not in self.rules for q in self.queue):
            self.queue.clear()
        # AI navbati klip buferidan (27 s) uzoqroq cho'zilishi mumkin: kadrlar hoziroq olib qo'yiladi
        first = {}
        for q in self.queue:
            first.setdefault(q[0][:2], q[1])
        for k, ts in first.items():
            if k not in self.held and now > ts + POST_SEC:
                self.held[k] = units[k[0]].analyzer.frames_between(ts - PRE_SEC, ts + POST_SEC)
        for k in [k for k in self.held if k not in first and now - self.seen.get(k, 0) > 5]:
            del self.held[k]
        for cid, u in units.items():
            shot = u.analyzer.latest
            if not self.rules or not self.ready():
                u.analyzer.marks, u.analyzer.extra = {}, self.rows(cid, now)
                continue
            if shot and now - shot[0] < 3:
                ts, frame, people = shot
                h, w = frame.shape[:2]
                period, full = DEMO_PERIOD if self.get_demo() else PERIOD, None
                for tid, box in people:
                    self.seen[(cid, tid)] = now
                    if not usable(box, [o for t, o in people if t != tid], w, h):
                        continue
                    try:
                        c = shirt(frame, box)
                    except cv2.error:
                        continue                        # bitta xodimdagi xato qolganlarni to'xtatmasin
                    if np.linalg.norm(c - self.color.setdefault((cid, tid), c)) > SWAP:
                        self._forget((cid, tid))        # iz boshqa odamga o'tgan: ovozlar aralashmasin
                        self.color[(cid, tid)] = c
                    for rule in self.rules:
                        key = (cid, tid, rule)
                        if sum(q[0][2] == rule for q in self.queue) >= QUEUE or not self._need(key, now, period):
                            continue
                        self.taken[key] = now
                        jpg = await asyncio.to_thread(crop_part, frame, box, rule)
                        if jpg:
                            full = full or (await asyncio.to_thread(cv2.imencode, ".jpg", frame))[1].tobytes()
                            self.queue.append((key, ts, jpg, full, box))
            u.analyzer.marks = {t: self.mark(cid, t) for c, t in self.seen if c == cid}
            u.analyzer.extra = self.rows(cid)

    async def ask(self) -> bool:
        """Navbatdagi bitta kadr: avval muhimroq qoida, unda xulosaga eng yaqin xodim. Savol bo'lsa True."""
        for q in [q for q in self.queue if len(self.votes.get(q[0], [])) < VOTES and verdict(self.votes.get(q[0], []))]:
            self.queue = deque(x for x in self.queue if x is not q)     # hammasi joyida, ortiqcha kadr
        if not self.queue:
            return False
        order = list(RULES)
        # yaqinda signal bergan qoida navbat oxiriga o'tadi, aks holda qolgan qoidalarga navbat yetmaydi
        q = min(self.queue, key=lambda q: (self._quiet(q[0]), order.index(q[0][2]), -len(self.votes.get(q[0], [])), q[1]))
        key, ts, jpg, full, box = q
        ok = await self.vlm.check(key[2], jpg)
        if not any(x is q for x in self.queue):
            return True                                 # javob kelguncha iz boshqa odamga o'tgan
        self.queue = deque(x for x in self.queue if x is not q)
        u = self.kitchens().get(key[0])
        if ok is None or not u:
            return False
        v = self.votes.setdefault(key, [])
        v.append(ok)
        del v[:-2 * VOTES]
        if verdict(v) is False:
            self._maybe_alert(key[0], u, key, ts, full, box)
        return True

    def _quiet(self, key) -> bool:
        """Shu kamerada shu qoida bo'yicha yaqinda signal chiqqanmi."""
        return time.time() - self.alerted.get((key[0], key[2]), 0) < (DEMO_COOLDOWN if self.get_demo() else COOLDOWN)

    def _maybe_alert(self, cid, u, key, ts, full, box):
        # xodim kadrdan chiqib qaytsa yangi raqam oladi: bir odam uchun ketma-ket xabar bormasin
        if self._quiet(key):
            return
        self.alerted[(cid, key[2])] = time.time()
        u.analyzer.marks = {**u.analyzer.marks, key[1]: self.mark(cid, key[1])}     # klipda ramka qizil bo'lsin
        t = asyncio.create_task(self._alert(u, key, list(self.votes[key]), ts, full, box, self.get_demo()))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _alert(self, u, key, votes, ts, full, box, demo):
        try:
            rule, now, held = key[2], time.time(), self.held.get(key[:2], [])
            e = self.db.event_create(
                zone_id=0, zone_name=u.cam["name"], kind="uniform", created_at=iso(ts), people=1,
                note=RULES[rule][1], demo=int(demo))
            eid, shot = e["id"], cv2.imdecode(np.frombuffer(full, np.uint8), cv2.IMREAD_COLOR)
            x1, y1, x2, y2 = (int(v) for v in box)
            cv2.rectangle(shot, (x1, y1), (x2, y2), (70, 70, 240), max(3, shot.shape[1] // 300))
            snap = f"{eid}.jpg" if await asyncio.to_thread(cv2.imwrite, str(CLIPS / f"{eid}.jpg"), shot) else None
            if now - self.seen.get(key[:2], 0) < 2:     # xodim hali kadrda: qizil ramkali yangi klip
                await asyncio.sleep(POST_SEC + 0.3)
                frames = u.analyzer.frames_between(now - PRE_SEC, now + POST_SEC)
            else:                                       # ketib qolgan: u ko'ringan paytdagi klip
                frames = u.analyzer.frames_between(ts - PRE_SEC, ts + POST_SEC)
                frames = frames if len(frames) >= len(held) else held
            clip = f"{eid}.mp4" if await asyncio.to_thread(encode_clip, frames, str(CLIPS / f"{eid}.mp4")) else None
            e = self.db.event_update(eid, clip=clip, snapshot=snap,
                                     vlm={"rule": rule, "seen": len(votes), "no": votes.count(False)})
            await self.hub.broadcast({"type": "event_new", "event": public(e)})
            targets = await self.notifier.send_event(
                e, str(CLIPS / clip) if clip else None, str(CLIPS / snap) if snap else None)
            if targets:
                self.db.event_update(eid, tg_targets=[list(t) for t in targets])
        except Exception:  # noqa: BLE001
            log.exception("kiyim hodisasini yozishda xato")
