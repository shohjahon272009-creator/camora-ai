"""ByteTrack uslubidagi oddiy kuzatuvchi (LLTD 5.2). Faqat IoU."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .geometry import iou

HISTORY_SEC = 5.0


@dataclass
class Track:
    id: int
    box: tuple
    score: float
    first_seen: float
    last_seen: float
    hits: int = 1
    confirmed: bool = False
    history: deque = field(default_factory=deque)  # (ts, x, y)

    @property
    def anchor(self) -> tuple[float, float]:
        return ((self.box[0] + self.box[2]) / 2.0, self.box[3])

    def _push(self, ts: float) -> None:
        ax, ay = self.anchor
        self.history.append((ts, ax, ay))
        while self.history and self.history[0][0] < ts - HISTORY_SEC:
            self.history.popleft()

    def is_stationary(self, now: float, window: float = 3.0, ratio: float = 0.35) -> bool:
        pts = [p for p in self.history if p[0] >= now - window]
        if not pts:
            return False
        if now - pts[0][0] < 0.6 * window:
            return False
        width = max(1.0, self.box[2] - self.box[0])
        x0, y0 = pts[0][1], pts[0][2]
        move = max(((p[1] - x0) ** 2 + (p[2] - y0) ** 2) ** 0.5 for p in pts)
        return move < ratio * width


class Tracker:
    def __init__(self, high=0.5, low=0.25, iou_thr=0.3, confirm_hits=3, max_lost_sec=3.0):
        self.high = high
        self.low = low
        self.iou_thr = iou_thr
        self.confirm_hits = confirm_hits
        self.max_lost_sec = max_lost_sec
        self.tracks: dict[int, Track] = {}
        self._next_id = 1

    def _match(self, tracks: list[Track], dets: list[tuple]):
        pairs = []
        for ti, t in enumerate(tracks):
            for di, d in enumerate(dets):
                v = iou(t.box, d[:4])
                if v >= self.iou_thr:
                    pairs.append((v, ti, di))
        pairs.sort(reverse=True)
        used_t, used_d, out = set(), set(), []
        for _, ti, di in pairs:
            if ti in used_t or di in used_d:
                continue
            used_t.add(ti)
            used_d.add(di)
            out.append((ti, di))
        return out, used_t, used_d

    def _apply(self, t: Track, d: tuple, ts: float) -> None:
        t.box = tuple(d[:4])
        t.score = d[4]
        t.last_seen = ts
        t.hits += 1
        if t.hits >= self.confirm_hits:
            t.confirmed = True
        t._push(ts)

    def update(self, dets: list[tuple], ts: float) -> list[Track]:
        high = [d for d in dets if d[4] >= self.high]
        low = [d for d in dets if self.low <= d[4] < self.high]
        tracks = list(self.tracks.values())

        m1, used_t1, used_d1 = self._match(tracks, high)
        for ti, di in m1:
            self._apply(tracks[ti], high[di], ts)

        rest = [t for i, t in enumerate(tracks) if i not in used_t1]
        m2, used_t2, _ = self._match(rest, low)
        for ti, di in m2:
            self._apply(rest[ti], low[di], ts)
        matched_ids = {tracks[ti].id for ti, _ in m1} | {rest[ti].id for ti, _ in m2}

        for di, d in enumerate(high):
            if di in used_d1:
                continue
            t = Track(id=self._next_id, box=tuple(d[:4]), score=d[4], first_seen=ts,
                      last_seen=ts, hits=1, confirmed=self.confirm_hits <= 1)
            self._next_id += 1
            t._push(ts)
            self.tracks[t.id] = t
            matched_ids.add(t.id)

        for tid in list(self.tracks):
            t = self.tracks[tid]
            if tid in matched_ids:
                continue
            if not t.confirmed or ts - t.last_seen > self.max_lost_sec:
                del self.tracks[tid]

        return [t for t in self.tracks.values() if t.last_seen == ts and t.confirmed]
