"""Tezlik o'lchovi: "oldin" (hozirgi holat). app/ ga tegilmaydi, faqat chaqiriladi.

Ishga tushirish (Git Bash):  PYTHONUTF8=1 .venv/Scripts/python.exe tools/tezlik_olchov.py
Baza faqat vaqtinchalik papkada. .env o'qilmaydi (standart sozlamalar: app/config.py). Server, Ollama, Telegram, tarmoq yo'q.
Jami vaqt chegarasi: 5 daqiqa (BUDGET). Har o'lchov kamida 3 marta; median va eng yomoni chiqariladi.
"""
import asyncio
import ctypes
import os
import platform
import random
import statistics as stt
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from app import uniform as uni  # noqa: E402
from app.cameras import SharedDetector  # noqa: E402
from app.db import Db, day_bounds, iso  # noqa: E402
from app.events import encode_clip  # noqa: E402
from app.pipeline import STREAM_W, Analyzer  # noqa: E402
from app.rules import ZoneCfg  # noqa: E402

BUDGET = 300.0
T0 = time.perf_counter()
VIDEO = ROOT / "data" / "demo" / "oshxona_kamera.mp4"
DET_SECONDS = 5.0     # 1-band: har holat uchun oyna (10 s dan oshmaydi)
REPS = 3


def left() -> float:
    return BUDGET - (time.perf_counter() - T0)


def stat(xs):
    xs = list(xs)
    return stt.median(xs), max(xs), min(xs)


def table(title, head, rows):
    print(f"\n### {title}")
    w = [max(len(str(x)) for x in col) for col in zip(head, *rows)]
    line = lambda r: "| " + " | ".join(str(c).ljust(n) for c, n in zip(r, w)) + " |"  # noqa: E731
    print(line(head))
    print("|" + "|".join("-" * (n + 2) for n in w) + "|")
    for r in rows:
        print(line(r))


# --- sharoit ---------------------------------------------------------------
def ram_gb():
    class M(ctypes.Structure):
        _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in
                    ("total", "avail", "pt", "pa", "vt", "va", "ext")]
    m = M()
    m.l = ctypes.sizeof(M)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.total / 2**30, m.avail / 2**30


def cpu_name():
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor).Name"],
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() or platform.processor()
    except Exception:  # noqa: BLE001
        return platform.processor()


def sample_frame(w=1280, h=720):
    """Haqiqiy demo videodan bitta kadr (w x h ga keltirilgan), fayl bo'lmasa tasodifiy rasm."""
    if VIDEO.exists():
        cap = cv2.VideoCapture(str(VIDEO))
        cap.set(cv2.CAP_PROP_POS_FRAMES, 60)
        ok, f = cap.read()
        cap.release()
        if ok:
            return cv2.resize(f, (w, h)), "demo video kadri"
    return np.random.randint(0, 255, (h, w, 3), dtype=np.uint8), "tasodifiy rasm"


# --- 1. detektor qulfi -----------------------------------------------------
def bench_detector(frame):
    from app.detector import Detector
    # app/main.py dagi kabi: Detector(detector_device, detector_model, detect_size); standart: AUTO, dfine_s.onnx, 544
    sd = SharedDetector(lambda: Detector("AUTO", "dfine_s.onnx", 544))
    t = time.perf_counter()
    sd.get()
    load_s = time.perf_counter() - t
    for _ in range(3):
        sd.detect(frame)
    rows, res = [], {}
    for n in (1, 2, 4):
        runs = []
        for _ in range(REPS):
            if left() < 100:
                break
            stop, counts, lats = threading.Event(), [0] * n, [[] for _ in range(n)]

            def work(i):
                while not stop.is_set():
                    a = time.perf_counter()
                    sd.detect(frame)
                    lats[i].append(time.perf_counter() - a)
                    counts[i] += 1
            th = [threading.Thread(target=work, args=(i,)) for i in range(n)]
            t = time.perf_counter()
            for x in th:
                x.start()
            time.sleep(DET_SECONDS)
            stop.set()
            for x in th:
                x.join()
            dur = time.perf_counter() - t
            flat = sorted(v for l in lats for v in l)
            runs.append({"fps": [c / dur for c in counts], "p95": flat[int(len(flat) * 0.95)] * 1000,
                         "max": flat[-1] * 1000, "total": sum(counts) / dur})
        if not runs:
            continue
        per = [stt.mean(r["fps"]) for r in runs]
        worst_stream = min(min(r["fps"]) for r in runs)
        res[n] = stt.median(per)
        rows.append([n, len(runs), f"{stt.median(per):.2f}", f"{min(per):.2f}", f"{worst_stream:.2f}",
                     f"{stt.median(r['total'] for r in runs):.2f}",
                     f"{stt.median(r['p95'] for r in runs):.0f}", f"{max(r['max'] for r in runs):.0f}"])
    table(f"1. Detektor qulfi ({sd.backend}, yuklanish {load_s:.1f} s, {DET_SECONDS:.0f} s oyna, kadr 1280x720, har oqim to'xtovsiz chaqiradi)",
          ["oqim", "takror", "har oqim fps (median)", "har oqim fps (eng yomon takror)", "bitta eng sekin oqim fps",
           "jami fps (median)", "detect() kutish p95 ms", "eng uzun chaqiriq ms"], rows)
    return sd, res


# --- 2. kiyim moduli: sozlamani qayta o'qish --------------------------------
def bench_uniform(frame):
    h, w = frame.shape[:2]

    async def run(people_n, busy, cached):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        db = Db(Path(tmp.name) / "u.db")
        counts = {"sql": 0, "settings": 0, "settings_s": 0.0}
        db.conn.set_trace_callback(lambda s: counts.__setitem__("sql", counts["sql"] + 1))
        orig = db.get_setting

        def timed(*a, **k):
            t = time.perf_counter()
            r = orig(*a, **k)
            counts["settings"] += 1
            counts["settings_s"] += time.perf_counter() - t
            return r
        db.get_setting = timed
        people = [(i + 1, (10 + i * 62, 100, 70 + i * 62, 400)) for i in range(people_n)]
        an = NS(latest=(time.time(), frame, people), marks={}, extra=[], frames_between=lambda a, b: [])

        class Ai:
            async def check(self, rule, jpeg):
                return None     # AI javob bermadi: holat o'zgarmaydi, navbat bo'shaydi

        class Bot:
            async def send_event(self, *a, **k):
                return []
        s = uni.UniformService(db, NS(units={7: NS(cam={"name": "Oshxona", "kind": "kitchen"}, analyzer=an)}),
                               Ai(), Bot(), NS(broadcast=None), lambda: False, lambda: True)
        ps = [mock.patch.object(uni.UniformService, "rules", property(lambda self: ["apron", "shoes"]))] if cached else []
        if busy:
            ps.append(mock.patch.object(uni, "PERIOD", 0.0))
        for p in ps:
            p.start()
        try:
            for _ in range(3):      # qizdirish (hisobga olinmaydi)
                an.latest = (time.time(), frame, people)
                await s.sample()
                await s.ask()
            counts.update(sql=0, settings=0, settings_s=0.0)
            times = []
            for _ in range(10):
                an.latest = (time.time(), frame, people)
                a = time.perf_counter()
                await s.sample()
                await s.ask()
                times.append((time.perf_counter() - a) * 1000)
            return times, counts["sql"] / 10, counts["settings"] / 10, counts["settings_s"] / 10 * 1000
        finally:
            for p in ps:
                p.stop()
            db.conn.close()
            tmp.cleanup()

    rows = []
    for busy in (False, True):
        for n in (1, 5, 20):
            for cached in (False, True):
                if left() < 60:
                    continue
                rs = [asyncio.run(run(n, busy, cached)) for _ in range(REPS)]
                allt = [t for r in rs for t in r[0]]
                med, worst, _ = stat(allt)
                rows.append(["band (PERIOD=0)" if busy else "tinch (haqiqiy PERIOD)", n,
                             "ha (taqqoslash uchun)" if cached else "yo'q (hozirgi kod)",
                             f"{stt.median(r[1] for r in rs):.0f}", f"{stt.median(r[2] for r in rs):.0f}",
                             f"{stt.median(r[3] for r in rs):.2f}", f"{med:.2f}", f"{worst:.2f}"])
    table("2. Kiyim moduli: sample()+ask() bitta tik (soxta kamera, soxta AI, vaqtinchalik baza, 2 qoida: fartuk+shippak, kadr 1280x720)",
          ["rejim", "odam", "rules keshlangan?", "SQL so'rov/tik", "shundan sozlama o'qish/tik",
           "sozlama o'qishga ms/tik", "tik ms (median)", "tik ms (eng yomon)"], rows)
    return rows


# --- 3. baza ---------------------------------------------------------------
def fill(db, n, spread):
    """n hodisa, 3n sessiya. spread=True: kuniga ~40 hodisa, qolgani oldingi kunlarda; False: hammasi bugun."""
    start_ts = day_bounds()[2].timestamp()
    rnd = random.Random(1)
    kinds = ["wait", "wait", "wait", "queue", "left", "uniform", "no_receipt"]
    stats = ["new", "confirmed", "false", "ai_rejected"]
    ev, se = [], []
    per_day = 40
    for i in range(n):
        day = (i // per_day) if spread else 0
        ts = start_ts - day * 86400 + rnd.uniform(0, 86000) if day else start_ts + rnd.uniform(0, 80000)
        ev.append((0, f"Stol {rnd.randint(1, 20)}", rnd.choice(kinds), iso(ts), 60.0, 2, rnd.choice(stats), 0))
    for i in range(3 * n):
        day = (i // (3 * per_day)) if spread else 0
        ts = start_ts - day * 86400 + rnd.uniform(0, 86000) if day else start_ts + rnd.uniform(0, 80000)
        se.append((rnd.randint(1, 20), iso(ts), rnd.uniform(10, 600), 0))
    with db.lock:
        db.conn.executemany("INSERT INTO events(zone_id,zone_name,kind,created_at,value_sec,people,status,demo) "
                            "VALUES(?,?,?,?,?,?,?,?)", ev)
        db.conn.executemany("INSERT INTO sessions(zone_id,seated_at,wait_sec,demo) VALUES(?,?,?,?)", se)
        db.conn.commit()


def timeit(fn, reps):
    xs = []
    for _ in range(reps):
        a = time.perf_counter()
        fn()
        xs.append((time.perf_counter() - a) * 1000)
    return xs


def bench_db():
    rows, plans = [], {}
    a, b, _ = day_bounds()
    sqls = {
        "events() ro'yxat": ("SELECT * FROM events WHERE created_at>=? AND created_at<? ORDER BY id DESC LIMIT ?", [a, b, 500]),
        "events(kind='wait')": ("SELECT * FROM events WHERE created_at>=? AND created_at<? AND kind=? ORDER BY id DESC LIMIT ?", [a, b, "wait", 500]),
        "stats: events": ("SELECT kind,status,created_at FROM events WHERE created_at>=? AND created_at<? AND demo=?", [a, b, 0]),
        "stats: sessions": ("SELECT seated_at,wait_sec FROM sessions WHERE seated_at>=? AND seated_at<? AND demo=?", [a, b, 0]),
    }
    for spread in (True, False):
        for n in (1000, 10000, 100000):
            if left() < 40:
                rows.append([("tarqalgan" if spread else "hammasi bugun"), n, "o'lchanmadi: vaqt chegarasi", "", "", ""])
                continue
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
                db = Db(Path(d) / "t.db")
                fill(db, n, spread)
                cnt_today = db.conn.execute("SELECT COUNT(*) FROM events WHERE created_at>=? AND created_at<?", (a, b)).fetchone()[0]
                reps = 5 if n < 100000 else 3
                ev = timeit(db.events, reps)
                evk = timeit(lambda: db.events(kind="wait"), reps)
                stt_ = timeit(lambda: db.stats_today(False), reps)
                rows.append([("tarqalgan (40/kun)" if spread else "hammasi bugun"), n, cnt_today,
                             f"{stt.median(ev):.1f} / {max(ev):.1f}", f"{stt.median(evk):.1f} / {max(evk):.1f}",
                             f"{stt.median(stt_):.1f} / {max(stt_):.1f}"])
                if spread and n == 100000:
                    for k, (q, args) in sqls.items():
                        plans[k] = [r[3] for r in db.conn.execute("EXPLAIN QUERY PLAN " + q, args)]
                db.conn.close()
    table("3. Baza (vaqtinchalik; hodisa n, sessiya 3n; ms: median / eng yomon)",
          ["tarqalish", "hodisa n", "bugungi hodisa", "events() ms", "events(kind) ms", "stats_today() ms"], rows)
    print("\nEXPLAIN QUERY PLAN (100 000 hodisa, ANALYZE'siz, ilova bazasi kabi):")
    for k, v in plans.items():
        print(f"  {k}: {' ; '.join(v)}")
    return rows, plans


# --- 4. tahlil sikli: chizish va JPEG ----------------------------------------
def bench_draw():
    an = object.__new__(Analyzer)       # faqat _draw uchun: kamera ham, model ham kerak emas
    an.marks = {}
    rows = []
    for (w, h), name in (((1280, 720), "720p"), ((1920, 1080), "1080p")):
        frame, _ = sample_frame(w, h)
        tracks = [NS(id=i + 1, box=(100 + i * 180, h * 0.25, 200 + i * 180, h * 0.8)) for i in range(6)]
        for nz in (0, 1, 4, 12):
            cols = 4
            cfgs, state = [], []
            for i in range(nz):
                cx, cy = (i % cols) / cols, (i // cols) / 3 if nz > 4 else (i % cols) / cols
                r, c = (i // cols), (i % cols)
                x0, y0 = c * 0.25 + 0.02, (r * 0.3 + 0.05) if nz > 4 else 0.3
                cfgs.append(ZoneCfg(id=i + 1, name=f"Stol {i + 1}", kind="table",
                                    polygon=[(x0, y0), (x0 + 0.2, y0), (x0 + 0.2, y0 + 0.25), (x0, y0 + 0.25)]))
                state.append({"zone_id": i + 1, "state": "KUTMOQDA", "wait_sec": 65.0, "people": 1})
            an.cfgs = cfgs
            dr, en, tot = [], [], []
            for k in range(33):
                a = time.perf_counter()
                vis = an._draw(frame, tracks, state)
                b = time.perf_counter()
                cv2.imencode(".jpg", vis, [cv2.IMWRITE_JPEG_QUALITY, 78])
                c = time.perf_counter()
                if k >= 3:
                    dr.append((b - a) * 1000)
                    en.append((c - b) * 1000)
                    tot.append((c - a) * 1000)
            rows.append([name, nz, f"{stt.median(dr):.2f}", f"{stt.median(en):.2f}", f"{stt.median(tot):.2f}", f"{max(tot):.2f}"])
    for r in rows:      # nol zonali qator bilan solishtirib, zona hissasini topamiz
        z0 = next(x for x in rows if x[0] == r[0] and x[1] == 0)
        r.append(f"{float(r[2]) - float(z0[2]):+.2f}")
    table(f"4. Tahlil sikli: kadrni chizish + JPEG (_draw, sifat 78, chiqish kengligi {STREAM_W}, 6 odam ramkasi; 30 kadr)",
          ["kadr", "zona", "_draw ms (median)", "JPEG ms (median)", "jami ms (median)", "jami ms (eng yomon)", "zonalar hissasi ms"], rows)
    print("  (Davr 100 ms bo'lganda, 10 kadr/s maqsadida: jami ms ni 100 ga bo'ling = bitta kamera protsessor ulushi)")
    return rows


# --- 5. klip ----------------------------------------------------------------
def make_clip_frames(seconds=10, fps=10):
    """~10 s klip: demo videodan ketma-ket kadrlar, tahlildagi kabi 960 kenglikda, JPEG sifat 78."""
    cap = cv2.VideoCapture(str(VIDEO)) if VIDEO.exists() else None
    src = cap.get(cv2.CAP_PROP_FPS) if cap and cap.isOpened() else 15.0
    step = max(1, round(src / fps))
    frames, t, i = [], time.time(), 0
    base, _ = sample_frame(1280, 720)
    while len(frames) < seconds * fps:
        f = None
        if cap and cap.isOpened():
            ok, f = cap.read()
            if not ok:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                continue
            i += 1
            if i % step:
                continue
            f = cv2.resize(f, (960, 540))
        else:
            f = cv2.resize(base, (960, 540))
        frames.append((t + len(frames) / fps, cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 78])[1].tobytes()))
    if cap:
        cap.release()
    return frames


def bench_clip(sd, frame):
    frames = make_clip_frames()
    kb = sum(len(j) for _, j in frames) / len(frames) / 1024
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        out = str(Path(d) / "c.mp4")
        times = []
        for _ in range(REPS):
            a = time.perf_counter()
            ok = encode_clip(frames, out)
            times.append(time.perf_counter() - a)
            assert ok, "ffmpeg ishlamadi"
        size = Path(out).stat().st_size / 1024
        lags_t, lags_d, durs_d = [], [], []

        async def with_ticker(call):
            lags, stop = [], False

            async def ticker():
                while not stop:
                    a = time.perf_counter()
                    await asyncio.sleep(0.01)
                    lags.append((time.perf_counter() - a - 0.01) * 1000)
            task = asyncio.create_task(ticker())
            await asyncio.sleep(0.1)
            a = time.perf_counter()
            await call()
            dur = time.perf_counter() - a
            await asyncio.sleep(0.05)
            stop = True
            await task
            return max(lags), dur

        async def via_thread():          # app/events.py:191 dagi kabi
            await asyncio.to_thread(encode_clip, frames, out)

        async def direct():              # agar to_thread bo'lmaganida nima bo'lardi (faqat taqqoslash)
            encode_clip(frames, out)
        for _ in range(REPS):
            lags_t.append(asyncio.run(with_ticker(via_thread))[0])
            m, dd = asyncio.run(with_ticker(direct))
            lags_d.append(m)
            durs_d.append(dd)
        compete = None
        if sd is not None and left() > 40:
            comp = []
            for _ in range(REPS):
                stop, phase, cnt = threading.Event(), {"p": 0}, [0, 0]

                def work():
                    while not stop.is_set():
                        sd.detect(frame)
                        cnt[phase["p"]] += 1
                th = threading.Thread(target=work)
                th.start()
                t = time.perf_counter()
                time.sleep(3.0)
                base_fps = cnt[0] / (time.perf_counter() - t)
                phase["p"] = 1
                t = time.perf_counter()
                for _ in range(6):          # ~3 s davomida ketma-ket klip kodlanadi (oyna detect() dan uzunroq bo'lsin)
                    encode_clip(frames, out)
                enc_fps = cnt[1] / (time.perf_counter() - t)
                stop.set()
                th.join()
                comp.append((base_fps, enc_fps))
            compete = comp
    rows = [["encode_clip, 100 kadr (10 s, 960x540)", f"{stt.median(times):.2f} s", f"{max(times):.2f} s",
             f"o'rtacha JPEG {kb:.0f} KB/kadr, klip {size:.0f} KB"],
            ["event loop eng katta kechikish: to_thread bilan (ilovadagi yo'l)", f"{stt.median(lags_t):.1f} ms", f"{max(lags_t):.1f} ms", "10 ms ticker"],
            ["event loop eng katta kechikish: to_thread'siz (taqqoslash)", f"{stt.median(lags_d):.0f} ms", f"{max(lags_d):.0f} ms", "to'g'ridan chaqirilsa"]]
    if compete:
        rows.append(["detect fps klip kodlanayotganda (bir oqim)",
                     f"{stt.median(c[1] for c in compete):.2f} fps", f"{min(c[1] for c in compete):.2f} fps",
                     f"kodlashsiz {stt.median(c[0] for c in compete):.2f} fps"])
    table("5. Klip yasash (ffmpeg libx264 veryfast crf 28)", ["o'lchov", "median", "eng yomon", "izoh"], rows)
    return rows


def main():
    tot, av = ram_gb()
    print("# Tezlik o'lchovi (oldin)")
    print(f"Sana/vaqt: {time.strftime('%Y-%m-%d %H:%M')}; Python {platform.python_version()}; OS {platform.platform()}")
    print(f"Protsessor: {cpu_name()}; mantiqiy yadro: {os.cpu_count()}; RAM: {tot:.1f} GB (bo'sh {av:.1f} GB)")
    frame, src = sample_frame()
    print(f"Kadr: 1280x720 ({src}); manba video: {VIDEO.name}")
    try:
        import openvino as ov
        print(f"OpenVINO {ov.__version__}; qurilmalar: {ov.Core().available_devices}")
    except Exception as e:  # noqa: BLE001
        print(f"OpenVINO yo'q: {e!r}")
    sd, failed = None, []
    try:
        sd, _ = bench_detector(frame)
    except Exception as e:  # noqa: BLE001
        failed.append(f"1. Detektor qulfi: o'lchab bo'lmadi: {e!r}"[:300])
    for name, fn in (("2. Kiyim moduli", lambda: bench_uniform(frame)), ("3. Baza", bench_db), ("4. Chizish/JPEG", bench_draw),
                     ("5. Klip", lambda: bench_clip(sd, frame))):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            failed.append(f"{name}: o'lchab bo'lmadi: {e!r}"[:300])
    print("\n### O'lchab bo'lmaganlar")
    print("\n".join(failed) if failed else "yo'q")
    print(f"\nJami vaqt: {time.perf_counter() - T0:.0f} s (chegara {BUDGET:.0f} s)")


if __name__ == "__main__":
    main()
