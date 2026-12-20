"""Stol FSM va navbat qoidalari (LLTD 5.3 - 5.6)."""
from __future__ import annotations

from dataclasses import dataclass

from .geometry import point_in_polygon, scale_polygon

SERVICE_SEC = 3
EMPTY_GRACE = 15
REOCCUPY_GRACE = 5
QUEUE_COOLDOWN = 300
QUEUE_DIP = 2
RING_FACTOR = 1.35
ARRIVE_SEC = 1.0  # iz halqaga kirguncha kamida shuncha vaqt tashqarida ko'ringan bo'lishi kerak
STATE_KEEP_SEC = 2.0  # iz bir necha kadr ko'rinmasa ham taymerlari saqlanadi

LEAVE_OVERLAP = 2.0  # xodim mehmon ko'rinmay qolishidan shuncha keyin kelsa ham tashrif hisoblanadi

DEF_SEAT, DEF_QN, DEF_QSEC = 20, 3, 30
DEMO_SEAT, DEMO_QSEC = 5, 10

# Bosqichli xabar (TZ F-25, F-26, F-28). 1-bosqich klipsiz, 2 va 3 klip bilan.
DEF_STAGES = {
    "stages": [
        {"on": True, "sec": 120, "demo_sec": 12, "to": ["staff"]},
        {"on": True, "sec": 180, "demo_sec": 20, "to": ["manager"]},
        {"on": True, "sec": 360, "demo_sec": 40, "to": ["owner"]},
    ],
    "remind": {"on": True, "sec": 120, "demo_sec": 15},
}


@dataclass
class ZoneCfg:
    id: int
    name: str
    kind: str  # 'table' | 'queue'
    polygon: list
    wait_sec: int | None = None
    seat_sec: int | None = None
    queue_n: int | None = None
    queue_sec: int | None = None


class _TS:
    """Bitta iz + bitta stol uchun taymerlar."""
    __slots__ = ("enter", "seat_start", "present_start", "guest", "last_seen", "arrived")

    def __init__(self):
        self.enter = None
        self.seat_start = None
        self.present_start = None
        self.guest = False
        self.last_seen = 0.0
        self.arrived = False  # halqaga tashqaridan yurib kelganmi (xodim belgisi)


class _Table:
    def __init__(self, cfg: ZoneCfg):
        self.cfg = cfg
        self.ts: dict[int, _TS] = {}
        self.reset()

    def reset(self):
        self.state = "BOSH"
        self.wait_start = None
        self.alert_emitted = False
        self.fired: set[int] = set()    # yuborilgan bosqichlar (1..3)
        self.remind_at = None           # menejerga eslatma vaqti
        self.empty_since = None
        self.visitors: set[int] = set()
        self.people = 0
        self.last_people = 0


class _Queue:
    def __init__(self, cfg: ZoneCfg):
        self.cfg = cfg
        self.above_since = None
        self.last_above = None
        self.active = False
        self.last_alert = None
        self.people = 0


class RuleEngine:
    def __init__(self, zones: list[ZoneCfg], demo: bool = False, stages: dict | None = None):
        self.demo = demo
        self.stages = stages or DEF_STAGES
        self._z: dict[int, object] = {}
        self.set_zones(zones)

    def set_demo(self, flag: bool) -> None:
        self.demo = bool(flag)

    def set_stages(self, stages: dict) -> None:
        self.stages = stages

    def set_zones(self, zones: list[ZoneCfg]) -> None:
        new: dict[int, object] = {}
        for cfg in zones:
            old = self._z.get(cfg.id)
            if old is not None and old.cfg.kind == cfg.kind:
                old.cfg = cfg
                new[cfg.id] = old
            else:
                new[cfg.id] = _Table(cfg) if cfg.kind == "table" else _Queue(cfg)
        self._z = new

    # ---- sozlamalar ----
    def _params(self, cfg: ZoneCfg):
        if self.demo:
            return DEMO_SEAT, cfg.queue_n or DEF_QN, DEMO_QSEC
        return (cfg.seat_sec if cfg.seat_sec is not None else DEF_SEAT,
                cfg.queue_n if cfg.queue_n is not None else DEF_QN,
                cfg.queue_sec if cfg.queue_sec is not None else DEF_QSEC)

    def _stage_times(self, cfg: ZoneCfg) -> tuple[dict[int, float], float | None]:
        """Yoqilgan bosqichlar vaqti va eslatma oralig'i.

        Zonada o'z kutish vaqti berilgan bo'lsa, u 2-bosqich vaqti bo'ladi, qolganlari shu nisbatda siljiydi.
        """
        key = "demo_sec" if self.demo else "sec"
        st, rm = self.stages["stages"], self.stages["remind"]
        k = 1.0 if self.demo or cfg.wait_sec is None else cfg.wait_sec / st[1]["sec"]
        times = {i + 1: s[key] * k for i, s in enumerate(st) if s["on"]}
        return times, (rm[key] * k if rm["on"] and 2 in times else None)

    # ---- asosiy ----
    def update(self, tracks, ts: float, frame_w: int, frame_h: int) -> list[dict]:
        ev: list[dict] = []
        for z in self._z.values():
            poly = [(p[0] * frame_w, p[1] * frame_h) for p in z.cfg.polygon]
            if isinstance(z, _Table):
                self._update_table(z, poly, tracks, ts, ev)
            else:
                self._update_queue(z, poly, tracks, ts, ev)
        return ev

    def _update_table(self, z: _Table, poly, tracks, ts, ev):
        cfg = z.cfg
        seat_sec, _, _ = self._params(cfg)
        ring = scale_polygon(poly, RING_FACTOR)
        seen: set[int] = set()
        guests: list[int] = []

        for t in tracks:
            a = t.anchor
            inz = point_in_polygon(a, poly)
            inr = inz or point_in_polygon(a, ring)
            st = z.ts.get(t.id)
            if st is None:
                if not inr:
                    continue
                st = _TS()
                # Halqa ichida paydo bo'lgan iz (qo'shni stol, stuldagi kiyim) xodim emas.
                st.arrived = ts - t.first_seen >= ARRIVE_SEC
                z.ts[t.id] = st
            st.last_seen = ts
            seen.add(t.id)

            st.enter = (st.enter if st.enter is not None else ts) if inz else None
            stationary = t.is_stationary(ts)
            if inz and stationary:
                if st.seat_start is None:
                    st.seat_start = ts
            else:
                st.seat_start = None
            if inr:
                if st.present_start is None:
                    st.present_start = ts
            else:
                st.present_start = None

            if not inz:
                st.guest = False
            elif not st.guest and stationary:
                if st.seat_start is not None and ts - st.seat_start >= seat_sec:
                    st.guest = True
                elif (z.state != "BOSH" and z.empty_since is not None
                      and ts - z.empty_since <= REOCCUPY_GRACE):
                    # iz raqami almashdi: o'tirish davom etadi
                    st.guest = True
            if st.guest and inz:
                guests.append(t.id)

        for tid in list(z.ts):
            if tid not in seen and ts - z.ts[tid].last_seen > STATE_KEEP_SEC:
                del z.ts[tid]

        # ---- sessiya ----
        z.people = len(guests)
        if guests:
            z.empty_since = None
            z.last_people = len(guests)
            if z.state == "BOSH":
                z.wait_start = min((z.ts[g].enter if z.ts[g].enter is not None else ts)
                                   for g in guests)
                z.state = "KUTMOQDA"
                z.alert_emitted = False
                z.fired, z.remind_at = set(), None
                z.visitors = set()
                ev.append({"type": "session_start", "zone_id": cfg.id, "ts": ts})
        elif z.state != "BOSH":
            if z.empty_since is None:
                z.empty_since = ts
            if ts - z.empty_since >= EMPTY_GRACE:
                unserved = z.state in ("KUTMOQDA", "SIGNAL")
                ev.append({"type": "session_end", "zone_id": cfg.id, "ts": ts, "unserved": unserved,
                           "left_at": z.empty_since, "people": z.last_people,
                           "wait_sec": z.empty_since - z.wait_start if unserved else None})
                z.reset()
                return

        # ---- bosqichli kutish signali (stol bo'shab turgan paytda chiqmaydi) ----
        if guests and z.state in ("KUTMOQDA", "SIGNAL"):
            waited = ts - z.wait_start
            times, remind = self._stage_times(cfg)
            due = sorted(n for n, t in times.items() if n not in z.fired and waited >= t)
            if 1 in due and (z.alert_emitted or len(due) > 1):
                due.remove(1)           # keyingi bosqich yetib kelgan: klipsiz xabar kechikdi
                z.fired.add(1)
            for n in due:
                z.fired.add(n)
                typ = "wait_notice" if n == 1 else "wait_escalate" if z.alert_emitted else "wait_alert"
                if n > 1:
                    z.state, z.alert_emitted = "SIGNAL", True
                if n == 2 and remind is not None:
                    z.remind_at = ts + remind
                ev.append({"type": typ, "stage": n, "zone_id": cfg.id, "ts": ts,
                           "wait_sec": waited, "people": len(guests)})
            if z.remind_at is not None and ts >= z.remind_at:
                z.remind_at = None
                ev.append({"type": "wait_remind", "zone_id": cfg.id, "ts": ts, "wait_sec": waited})

        # ---- xodim tashrifi ----
        staff = [tid for tid in seen
                 if not z.ts[tid].guest and z.ts[tid].arrived
                 and z.ts[tid].present_start is not None
                 and ts - z.ts[tid].present_start >= SERVICE_SEC
                 # mehmon ketgandan keyin stolni yig'ishtirgan xodim xizmat ko'rsatmagan
                 and (z.empty_since is None or z.ts[tid].present_start <= z.empty_since + LEAVE_OVERLAP)]
        if z.state in ("KUTMOQDA", "SIGNAL"):
            if staff:
                ev.append({"type": "served", "zone_id": cfg.id, "ts": ts,
                           "wait_sec": ts - z.wait_start, "alerted": z.alert_emitted})
                z.state = "XIZMATDA"
                z.visitors = set(staff)
        elif z.state == "XIZMATDA":
            z.visitors |= set(staff)
            if not staff and any(g in z.visitors for g in guests):
                # "xodim" aslida mehmon ekan
                z.state = "SIGNAL" if z.alert_emitted else "KUTMOQDA"
                z.visitors = set()
                ev.append({"type": "unserved", "zone_id": cfg.id, "ts": ts})

    def _update_queue(self, z: _Queue, poly, tracks, ts, ev):
        cfg = z.cfg
        _, n, tsec = self._params(cfg)
        cnt = sum(1 for t in tracks if point_in_polygon(t.anchor, poly))
        z.people = cnt
        if cnt >= n:
            z.last_above = ts
            if z.above_since is None:
                z.above_since = ts
            if (not z.active and ts - z.above_since >= tsec
                    and (z.last_alert is None or ts - z.last_alert >= QUEUE_COOLDOWN)):
                z.active = True
                z.last_alert = ts
                ev.append({"type": "queue_alert", "zone_id": cfg.id, "ts": ts,
                           "people": cnt, "duration": ts - z.above_since})
        elif z.above_since is not None and ts - z.last_above > QUEUE_DIP:
            if z.active:
                ev.append({"type": "queue_end", "zone_id": cfg.id, "ts": ts,
                           "duration": z.last_above - z.above_since})
            z.above_since = None
            z.last_above = None
            z.active = False

    def snapshot(self, ts: float) -> list[dict]:
        out = []
        for z in self._z.values():
            cfg = z.cfg
            if isinstance(z, _Table):
                w = max(0.0, ts - z.wait_start) if z.state in ("KUTMOQDA", "SIGNAL") else None
                out.append({"zone_id": cfg.id, "name": cfg.name, "kind": cfg.kind,
                            "state": z.state, "wait_sec": w, "people": z.people,
                            "stage": max(z.fired, default=0) if w is not None else 0})
            else:
                out.append({"zone_id": cfg.id, "name": cfg.name, "kind": cfg.kind,
                            "state": "NAVBAT" if z.active else "TINCH",
                            "wait_sec": None, "people": z.people})
        return out
