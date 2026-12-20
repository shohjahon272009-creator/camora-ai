import unittest

from app.geometry import iou, point_in_polygon, polygon_bbox, scale_polygon
from app.rules import RuleEngine, ZoneCfg
from app.tracker import Tracker

W = H = 1000
TABLE = ZoneCfg(1, "Stol 1", "table", [[0.4, 0.4], [0.6, 0.4], [0.6, 0.6], [0.4, 0.6]])
QUEUE = ZoneCfg(2, "Navbat", "queue", [[0.0, 0.0], [0.3, 0.0], [0.3, 1.0], [0.0, 1.0]])


def person(ax, ay, w=60, h=160, score=0.9):
    """Anchor (ax, ay) bo'yicha ramka."""
    return (ax - w / 2, ay - h, ax + w / 2, ay, score)


def simulate(engine, dets_at, seconds, step=0.1, probe=None):
    tracker = Tracker()
    events = []
    probes = {}
    for i in range(int(round(seconds / step)) + 1):
        ts = round(i * step, 6)
        tracks = tracker.update(dets_at(ts), ts)
        for e in engine.update(tracks, ts, W, H):
            events.append(e)
        if probe and ts in probe:
            probes[ts] = engine.snapshot(ts)
    return events, probes


def of(events, typ):
    return [e for e in events if e["type"] == typ]


class GeometryTests(unittest.TestCase):
    def test_pip(self):
        sq = [(0, 0), (10, 0), (10, 10), (0, 10)]
        self.assertTrue(point_in_polygon((5, 5), sq))
        self.assertFalse(point_in_polygon((11, 5), sq))
        self.assertFalse(point_in_polygon((5, -1), sq))
        tri = [(0, 0), (10, 0), (5, 10)]
        self.assertTrue(point_in_polygon((5, 3), tri))
        self.assertFalse(point_in_polygon((1, 9), tri))

    def test_scale_and_bbox(self):
        sq = [(0, 0), (2, 0), (2, 2), (0, 2)]
        self.assertEqual(scale_polygon(sq, 2.0), [(-1, -1), (3, -1), (3, 3), (-1, 3)])
        self.assertEqual(polygon_bbox(sq), (0, 0, 2, 2))

    def test_iou(self):
        self.assertAlmostEqual(iou((0, 0, 10, 10), (0, 0, 10, 10)), 1.0)
        self.assertAlmostEqual(iou((0, 0, 10, 10), (20, 20, 30, 30)), 0.0)
        self.assertAlmostEqual(iou((0, 0, 10, 10), (5, 0, 15, 10)), 50 / 150)


class TrackerTests(unittest.TestCase):
    def test_confirm_and_id(self):
        tr = Tracker()
        d = [person(300, 500)]
        self.assertEqual(tr.update(d, 0.0), [])
        self.assertEqual(tr.update(d, 0.1), [])
        out = tr.update(d, 0.2)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].id, 1)
        self.assertEqual(tr.update(d, 0.3)[0].id, 1)

    def test_two_people(self):
        tr = Tracker()
        d = [person(200, 500), person(700, 500)]
        for i in range(5):
            out = tr.update(d, i * 0.1)
        self.assertEqual(len(out), 2)
        self.assertEqual(len({t.id for t in out}), 2)

    def test_lost_removed(self):
        tr = Tracker()
        for i in range(5):
            tr.update([person(300, 500)], i * 0.1)
        self.assertEqual(len(tr.tracks), 1)
        for i in range(5, 40):
            tr.update([], i * 0.1)
        self.assertEqual(len(tr.tracks), 0)

    def test_stationary(self):
        tr = Tracker()
        for i in range(40):
            out = tr.update([person(300 + i * 20, 500)], i * 0.1)
        self.assertFalse(out[0].is_stationary(3.9))
        tr = Tracker()
        for i in range(40):
            out = tr.update([person(300, 500)], i * 0.1)
        self.assertTrue(out[0].is_stationary(3.9))


def staff(t, t_in, t_out):
    """Xodim tashqaridan yurib keladi (2 s), t_in..t_out oralig'ida stol yonida turadi."""
    if t_in - 2 <= t < t_in:
        return [person(900 - (t - (t_in - 2)) * 200, 620)]
    if t_in <= t < t_out:
        return [person(500, 620)]
    return []


class RuleTests(unittest.TestCase):
    def test_neighbour_in_ring_is_not_staff(self):
        """Halqa ichida boshidan o'tirgan qo'shni (yoki stuldagi kiyim) xodim hisoblanmaydi."""
        eng = RuleEngine([TABLE], demo=True)
        ev, _ = simulate(eng, lambda t: [person(500, 500), person(500, 620)], 40)
        self.assertEqual(len(of(ev, "wait_alert")), 1)
        self.assertEqual(of(ev, "served"), [])

    def test_demo_single_alert(self):
        eng = RuleEngine([TABLE], demo=True)
        ev, _ = simulate(eng, lambda t: [person(500, 500)], 40)
        al = of(ev, "wait_alert")
        self.assertEqual(len(al), 1)
        self.assertTrue(19 <= al[0]["ts"] <= 22, al[0])
        self.assertEqual(len(of(ev, "session_start")), 1)
        self.assertEqual(of(ev, "served"), [])

    def test_staff_in_ring_prevents_alert(self):
        eng = RuleEngine([TABLE], demo=True)

        def dets(t):
            return [person(500, 500)] + staff(t, 10, 14)

        ev, _ = simulate(eng, dets, 40)
        self.assertEqual(of(ev, "wait_alert"), [])
        sv = of(ev, "served")
        self.assertEqual(len(sv), 1)
        self.assertFalse(sv[0]["alerted"])

    def test_walk_by(self):
        eng = RuleEngine([TABLE], demo=True)
        ev, _ = simulate(eng, lambda t: [person(100 + t * 100, 620)], 8)
        self.assertEqual(ev, [])

    def test_second_guest_not_permanent_staff(self):
        eng = RuleEngine([TABLE], demo=True)

        def dets(t):
            d = [person(540, 540)]
            if t >= 8:
                d.append(person(450, 450))
            return d

        ev, _ = simulate(eng, dets, 40)
        al = of(ev, "wait_alert")
        self.assertEqual(len(al), 1)
        self.assertTrue(19 <= al[0]["ts"] <= 22, al[0])
        self.assertEqual(al[0]["people"], 2)

    def test_served_after_alert(self):
        eng = RuleEngine([TABLE], demo=True)

        def dets(t):
            return [person(500, 500)] + staff(t, 25, 30)

        ev, _ = simulate(eng, dets, 40)
        self.assertEqual(len(of(ev, "wait_alert")), 1)
        sv = of(ev, "served")
        self.assertEqual(len(sv), 1)
        self.assertTrue(sv[0]["alerted"])
        self.assertGreater(sv[0]["wait_sec"], 20)

    def test_queue_demo(self):
        def three(t):
            return [person(100, 300), person(100, 600), person(100, 900)]

        eng = RuleEngine([QUEUE], demo=True)
        ev, _ = simulate(eng, three, 15)
        al = of(ev, "queue_alert")
        self.assertEqual(len(al), 1)
        self.assertEqual(al[0]["people"], 3)

        eng = RuleEngine([QUEUE], demo=True)
        ev, _ = simulate(eng, lambda t: three(t)[:2], 30)
        self.assertEqual(ev, [])

        # cooldown: 12 s navbat, 4 s bo'sh, yana 12 s navbat
        eng = RuleEngine([QUEUE], demo=True)
        ev, pr = simulate(eng, lambda t: three(t) if (t < 12 or t >= 16) else [], 30,
                          probe={11.0: 1})
        self.assertEqual(len(of(ev, "queue_alert")), 1)
        self.assertEqual(len(of(ev, "queue_end")), 1)
        self.assertEqual(pr[11.0][0]["state"], "NAVBAT")

    def test_session_end(self):
        eng = RuleEngine([TABLE], demo=True)
        ev, pr = simulate(eng, lambda t: [person(500, 500)] if t < 10 else [], 30,
                          probe={8.0: 1, 20.0: 1, 30.0: 1})
        self.assertEqual(pr[8.0][0]["state"], "KUTMOQDA")
        self.assertIsNotNone(pr[8.0][0]["wait_sec"])
        self.assertEqual(pr[20.0][0]["state"], "KUTMOQDA")
        se = of(ev, "session_end")
        self.assertEqual(len(se), 1)
        self.assertTrue(24 <= se[0]["ts"] <= 27, se[0])
        self.assertEqual(pr[30.0][0]["state"], "BOSH")
        self.assertIsNone(pr[30.0][0]["wait_sec"])

    def test_id_swap_continues(self):
        eng = RuleEngine([TABLE], demo=True)

        def dets(t):
            if 12 <= t < 14:
                return []
            return [person(500, 500)]

        ev, _ = simulate(eng, dets, 40)
        self.assertEqual(len(of(ev, "session_start")), 1)
        self.assertEqual(of(ev, "session_end"), [])
        self.assertEqual(len(of(ev, "wait_alert")), 1)


if __name__ == "__main__":
    unittest.main()
