"""SQLite: zonalar, o'tirishlar, hodisalar, sozlamalar."""
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from .config import DATA

SCHEMA = """
CREATE TABLE IF NOT EXISTS cameras (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('hall','cash','kitchen')),
  source TEXT NOT NULL,              -- to'liq manzil, parol bilan; dashboardga parolsiz beriladi
  conf TEXT NOT NULL                 -- forma maydonlari (JSON)
);
CREATE TABLE IF NOT EXISTS zones (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, camera_id INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ('table','queue')),
  polygon TEXT NOT NULL,
  wait_sec INTEGER, seat_sec INTEGER, queue_n INTEGER, queue_sec INTEGER,
  pos_table TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
  id INTEGER PRIMARY KEY, zone_id INTEGER NOT NULL,
  seated_at TEXT NOT NULL, served_at TEXT, left_at TEXT,
  wait_sec REAL, demo INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, zone_id INTEGER NOT NULL, zone_name TEXT NOT NULL,
  session_id INTEGER,
  kind TEXT NOT NULL CHECK (kind IN ('wait','queue','no_receipt','low_stock','left','uniform')),
  created_at TEXT NOT NULL, resolved_at TEXT,
  value_sec REAL, people INTEGER, response_sec REAL, note TEXT,
  status TEXT NOT NULL DEFAULT 'new'
    CHECK (status IN ('new','confirmed','false','ai_rejected')),
  vlm TEXT, clip TEXT, snapshot TEXT, tg_targets TEXT,
  feedback_by TEXT, feedback_at TEXT, demo INTEGER NOT NULL DEFAULT 0,
  stage INTEGER                      -- kutish hodisasi yetgan eng yuqori bosqich (2 yoki 3)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stock_items (
  id INTEGER PRIMARY KEY, external_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  unit TEXT NOT NULL DEFAULT '', qty REAL NOT NULL DEFAULT 0, min_qty REAL,
  updated_at TEXT, low_alert_at TEXT
);
CREATE TABLE IF NOT EXISTS pos_orders (
  id INTEGER PRIMARY KEY, external_id TEXT NOT NULL UNIQUE, table_ref TEXT,
  opened_at TEXT, closed_at TEXT, total REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'closed', seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pos_orders_table ON pos_orders(table_ref, closed_at);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
CREATE INDEX IF NOT EXISTS idx_sessions_seated ON sessions(seated_at);
"""


def iso(ts: float | None = None) -> str:
    d = datetime.fromtimestamp(ts, timezone.utc) if ts is not None else datetime.now(timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def day_bounds(date: str | None = None) -> tuple[str, str, datetime]:
    """Mahalliy kun chegaralari UTC ISO ko'rinishida."""
    now = datetime.now().astimezone()
    try:
        if date:
            y, m, d = (int(x) for x in date.split("-"))
            start = now.replace(year=y, month=m, day=d, hour=0, minute=0, second=0, microsecond=0)
        else:
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return iso(start.timestamp()), iso(end.timestamp()), start
    except (OverflowError, OSError):
        raise ValueError("sana oralig'idan tashqari")  # 9999-12-31 kabi: vaqt tamg'asiga sig'maydi


class Db:
    def __init__(self, path=None):
        self.conn = sqlite3.connect(str(path or DATA / "camora.db"), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self._migrate()
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def _migrate(self):
        """Eski bazani yangi sxemaga keltiradi (ombor moduli, bosqichli xabar, kiyim qoidasi)."""
        c = self.conn
        row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
        if row and "'uniform'" not in row[0]:
            cols = [r[1] for r in c.execute("PRAGMA table_info(events)")]
            c.execute("ALTER TABLE events RENAME TO events_old")
            c.executescript(SCHEMA)
            c.execute(f"INSERT INTO events({','.join(cols)}) SELECT {','.join(cols)} FROM events_old")
            c.execute("DROP TABLE events_old")
        zc = [r[1] for r in c.execute("PRAGMA table_info(zones)")]
        if zc and "pos_table" not in zc:
            c.execute("ALTER TABLE zones ADD COLUMN pos_table TEXT")
        if zc and "camera_id" not in zc:
            c.execute("ALTER TABLE zones ADD COLUMN camera_id INTEGER")
        ec = [r[1] for r in c.execute("PRAGMA table_info(events)")]
        if ec and "note" not in ec:
            c.execute("ALTER TABLE events ADD COLUMN note TEXT")
        c.commit()

    def _run(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def _all(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    # --- sozlamalar
    def get_setting(self, key, default=None):
        r = self._all("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(r[0]["value"]) if r else default

    def set_setting(self, key, value):
        self._run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))

    # --- kameralar
    def cameras(self) -> list[dict]:
        rows = self._all("SELECT * FROM cameras ORDER BY id")
        for r in rows:
            r["conf"] = json.loads(r["conf"])
        return rows

    def camera_save(self, name: str, kind: str, source: str, conf: dict, cid: int | None = None) -> dict | None:
        vals = (name, kind, source, json.dumps(conf, ensure_ascii=False))
        if cid is None:
            cid = self._run("INSERT INTO cameras(name,kind,source,conf) VALUES(?,?,?,?)", vals).lastrowid
        else:
            self._run("UPDATE cameras SET name=?,kind=?,source=?,conf=? WHERE id=?", vals + (cid,))
        return next((c for c in self.cameras() if c["id"] == cid), None)

    def camera_delete(self, cid: int):
        self._run("DELETE FROM zones WHERE camera_id=?", (cid,))
        self._run("DELETE FROM cameras WHERE id=?", (cid,))

    def cameras_init(self, default_source: str):
        """Birinchi ishga tushirish: eski yagona kamera "Zal" bo'ladi, zonalar unga biriktiriladi."""
        if self.get_setting("cameras_ready"):
            return
        if not self.cameras():
            self.camera_save("Zal", "hall", default_source, {"mode": "manual", "source": default_source})
        self._run("UPDATE zones SET camera_id=? WHERE camera_id IS NULL", (self.cameras()[0]["id"],))
        self.set_setting("cameras_ready", True)

    # --- zonalar
    @staticmethod
    def _zone(r):
        r["polygon"] = json.loads(r["polygon"])
        return r

    def zones(self):
        return [self._zone(r) for r in self._all("SELECT * FROM zones ORDER BY id")]

    def zone_save(self, z: dict, zone_id: int | None = None) -> dict:
        vals = (z["name"], z["kind"], json.dumps(z["polygon"]), z.get("wait_sec"), z.get("seat_sec"),
                z.get("queue_n"), z.get("queue_sec"), z.get("pos_table") or None, z.get("camera_id"))
        if zone_id is None:
            zone_id = self._run("INSERT INTO zones(name,kind,polygon,wait_sec,seat_sec,queue_n,queue_sec,pos_table,camera_id) "
                                "VALUES(?,?,?,?,?,?,?,?,?)", vals).lastrowid
        else:
            self._run("UPDATE zones SET name=?,kind=?,polygon=?,wait_sec=?,seat_sec=?,queue_n=?,queue_sec=?,pos_table=?,camera_id=? "
                      "WHERE id=?", vals + (zone_id,))
        return next((x for x in self.zones() if x["id"] == zone_id), None)

    def zone_delete(self, zone_id: int):
        self._run("DELETE FROM zones WHERE id=?", (zone_id,))

    # --- o'tirishlar
    def session_start(self, zone_id, ts, demo) -> int:
        return self._run("INSERT INTO sessions(zone_id,seated_at,demo) VALUES(?,?,?)",
                         (zone_id, iso(ts), int(demo))).lastrowid

    def session_served(self, sid, ts, wait_sec):
        self._run("UPDATE sessions SET served_at=?, wait_sec=? WHERE id=? AND served_at IS NULL", (iso(ts), wait_sec, sid))

    def session_unserve(self, sid):
        """"Xodim" deb olingan odam mehmon bo'lib chiqdi: xizmat belgisi qaytarib olinadi."""
        self._run("UPDATE sessions SET served_at=NULL, wait_sec=NULL WHERE id=?", (sid,))

    def session_end(self, sid, ts):
        self._run("UPDATE sessions SET left_at=? WHERE id=?", (iso(ts), sid))

    # --- hodisalar
    @staticmethod
    def _event(r):
        r["vlm"] = json.loads(r["vlm"]) if r["vlm"] else None
        r["tg_targets"] = json.loads(r["tg_targets"]) if r["tg_targets"] else []
        r["demo"] = bool(r["demo"])
        return r

    def event_create(self, **f) -> dict:
        cols = ",".join(f)
        eid = self._run(f"INSERT INTO events({cols}) VALUES({','.join('?' * len(f))})", tuple(f.values())).lastrowid
        return self.event(eid)

    def event_update(self, eid, **f) -> dict:
        for k in ("vlm", "tg_targets"):
            if k in f and f[k] is not None:
                f[k] = json.dumps(f[k])
        self._run(f"UPDATE events SET {','.join(k + '=?' for k in f)} WHERE id=?", tuple(f.values()) + (eid,))
        return self.event(eid)

    def event(self, eid) -> dict | None:
        r = self._all("SELECT * FROM events WHERE id=?", (eid,))
        return self._event(r[0]) if r else None

    def events(self, date=None, kind=None, status=None, limit=500):
        a, b, _ = day_bounds(date)
        sql, args = "SELECT * FROM events WHERE created_at>=? AND created_at<?", [a, b]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if status:
            sql += " AND status=?"
            args.append(status)
        return [self._event(r) for r in self._all(sql + " ORDER BY id DESC LIMIT ?", args + [limit])]

    def event_feedback(self, eid, status, by) -> dict | None:
        cur = self._run("UPDATE events SET status=?, feedback_by=?, feedback_at=? WHERE id=? AND status='new'",
                        (status, by, iso(), eid))
        return self.event(eid) if cur.rowcount else None

    def old_media(self, before_iso):
        return self._all("SELECT id,clip,snapshot FROM events WHERE created_at<? AND (clip IS NOT NULL OR snapshot IS NOT NULL)",
                         (before_iso,))

    def session_get(self, sid) -> dict | None:
        r = self._all("SELECT * FROM sessions WHERE id=?", (sid,))
        return r[0] if r else None

    # --- ombor
    def pos_clear(self):
        """Simulyator o'chirilganda soxta cheklar va qoldiqlar o'chiriladi."""
        self._run("DELETE FROM stock_items")
        self._run("DELETE FROM pos_orders")

    def stock(self) -> list[dict]:
        rows = self._all("SELECT * FROM stock_items ORDER BY name")
        for r in rows:
            r["low"] = r["min_qty"] is not None and r["qty"] <= r["min_qty"]
        return rows

    def stock_upsert(self, items: list[tuple]):
        now = iso()
        with self.lock:
            self.conn.executemany(
                "INSERT INTO stock_items(external_id,name,unit,qty,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(external_id) DO UPDATE SET name=excluded.name, unit=excluded.unit, "
                "qty=excluded.qty, updated_at=excluded.updated_at",
                [(e, n, u, q, now) for e, n, u, q in items])
            self.conn.commit()

    def stock_set_min(self, item_id: int, min_qty: float | None) -> dict | None:
        self._run("UPDATE stock_items SET min_qty=?, low_alert_at=NULL WHERE id=?", (min_qty, item_id))
        return next((s for s in self.stock() if s["id"] == item_id), None)

    def stock_mark_alert(self, item_id: int, at: str):
        self._run("UPDATE stock_items SET low_alert_at=? WHERE id=?", (at, item_id))

    def pos_orders_upsert(self, orders: list[tuple]):
        now = iso()
        with self.lock:
            self.conn.executemany(
                "INSERT INTO pos_orders(external_id,table_ref,opened_at,closed_at,total,status,seen_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(external_id) DO UPDATE SET table_ref=excluded.table_ref, "
                "opened_at=excluded.opened_at, closed_at=excluded.closed_at, total=excluded.total, status=excluded.status",
                [(e, t, o, c, tot, st, now) for e, t, o, c, tot, st in orders])
            self.conn.commit()

    def pos_orders(self, date=None, limit=200) -> list[dict]:
        a, b, _ = day_bounds(date)
        return self._all("SELECT * FROM pos_orders WHERE COALESCE(closed_at, opened_at, seen_at)>=? "
                         "AND COALESCE(closed_at, opened_at, seen_at)<? ORDER BY COALESCE(closed_at, opened_at, seen_at) DESC LIMIT ?",
                         (a, b, limit))

    def pos_orders_count_today(self) -> int:
        return len(self.pos_orders())

    def pos_orders_for_table(self, table_ref: str, from_ts: float, to_ts: float) -> list[dict]:
        """Shu stol uchun oraliqda ochilgan yoki yopilgan, bekor qilinmagan cheklar."""
        a, b = iso(from_ts), iso(to_ts)
        return self._all("SELECT * FROM pos_orders WHERE table_ref=? AND status!='canceled' AND "
                         "((closed_at IS NOT NULL AND closed_at BETWEEN ? AND ?) OR "
                         " (opened_at IS NOT NULL AND opened_at BETWEEN ? AND ?))", (table_ref, a, b, a, b))

    # --- statistika
    def stats_today(self, demo: bool) -> dict:
        a, b, start = day_bounds()
        d = int(demo)
        ev = self._all("SELECT kind,status,created_at FROM events WHERE created_at>=? AND created_at<? AND demo=?", (a, b, d))
        se = self._all("SELECT seated_at,wait_sec FROM sessions WHERE seated_at>=? AND seated_at<? AND demo=?", (a, b, d))
        sent = [e for e in ev if e["status"] != "ai_rejected"]
        conf = sum(e["status"] == "confirmed" for e in sent)
        fal = sum(e["status"] == "false" for e in sent)
        waits = [s["wait_sec"] for s in se if s["wait_sec"] is not None]

        def hour(s):
            return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone().hour

        hourly = [{"hour": h, "sessions": 0, "alerts": 0, "avg_wait_sec": None, "_w": []} for h in range(24)]
        for s in se:
            hh = hourly[hour(s["seated_at"])]
            hh["sessions"] += 1
            if s["wait_sec"] is not None:
                hh["_w"].append(s["wait_sec"])
        for e in sent:
            hourly[hour(e["created_at"])]["alerts"] += 1
        for hh in hourly:
            w = hh.pop("_w")
            hh["avg_wait_sec"] = round(sum(w) / len(w), 1) if w else None
        return {
            "date": start.strftime("%Y-%m-%d"), "demo": demo,
            "alerts": len(sent), "confirmed": conf, "false": fal,
            "accuracy": round(conf / (conf + fal), 3) if conf + fal else None,
            "sessions": len(se),
            "avg_wait_sec": round(sum(waits) / len(waits), 1) if waits else None,
            "max_wait_sec": round(max(waits), 1) if waits else None,
            "queues": sum(e["kind"] == "queue" for e in sent),
            "left": sum(e["kind"] == "left" for e in sent),
            "hourly": hourly,
        }
