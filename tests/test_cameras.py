"""IP-kamera ulash: manzil yasash, parolni yashirish, soxta RTSP kamera bilan haqiqiy ulanish."""
import os
import socket
import subprocess
import tempfile
import time
import unittest

from app.cameras import build_source, mask, probe, public
from app.capture import Capture
from app.db import Db
from tests.fake_camera import FakeCamera

IP = {"mode": "ip", "brand": "hikvision", "host": "192.168.1.64", "port": None, "user": "admin", "password": "p@ss/1:2",
      "channel": 2, "light": False, "path": ""}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait(fn, sec):
    end = time.time() + sec
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


class Sources(unittest.TestCase):
    def test_brands(self):
        b = lambda **k: build_source({**IP, **k})  # noqa: E731
        self.assertEqual(b(), "rtsp://admin:p%40ss%2F1%3A2@192.168.1.64:554/Streaming/Channels/201")
        self.assertTrue(b(light=True).endswith("/Streaming/Channels/202"))
        self.assertTrue(b(brand="dahua", light=True).endswith(":554/cam/realmonitor?channel=2&subtype=1"))
        self.assertEqual(b(brand="tapo", user="", port=8554), "rtsp://192.168.1.64:8554/stream1")
        self.assertEqual(b(brand="phone", user=""), "http://192.168.1.64:8080/video")
        self.assertTrue(b(brand="other", path="/live/{ch}").endswith("/live/2"))

    def test_bad_input(self):
        for k in ({"host": "192.168.1.999"}, {"host": "192.168.1"}, {"host": "x@yomon.uz/"}, {"host": ""}, {"brand": "other", "path": "live"},
                  {"mode": "manual", "source": "file:///C:/x"}, {"mode": "manual", "source": "yoq.mp4"}):
            with self.assertRaises(ValueError, msg=str(k)):
                build_source({**IP, **k})
        self.assertEqual(build_source({"mode": "manual", "source": " 0 "}), "0")

    def test_password_never_leaves(self):
        src = build_source(IP)
        out = public({"id": 1, "name": "a", "kind": "cash", "source": src, "conf": dict(IP)})
        self.assertNotIn("p%40ss", str(out))
        self.assertNotIn(IP["password"], str(out))
        self.assertTrue(out["has_password"])
        self.assertEqual(mask("http://1.2.3.4/a"), "http://1.2.3.4/a")

    def test_old_single_camera_migrates(self):
        db = Db(os.path.join(tempfile.mkdtemp(), "t.db"))
        z = db.zone_save({"name": "Stol 4", "kind": "table", "polygon": [[0, 0], [1, 0], [1, 1]]})
        self.assertIsNone(z["camera_id"])
        db.cameras_init("0")
        db.cameras_init("1")                            # ikkinchi marta hech narsa o'zgarmaydi
        cams = db.cameras()
        self.assertEqual([(c["name"], c["source"]) for c in cams], [("Zal", "0")])
        self.assertEqual(db.zones()[0]["camera_id"], cams[0]["id"])
        db.camera_delete(cams[0]["id"])
        db.cameras_init("0")                            # o'chirilgan kamera qaytib paydo bo'lmaydi
        self.assertEqual((db.cameras(), db.zones()), ([], []))
        db.conn.close()


class RealRtsp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.video = os.path.join(tempfile.mkdtemp(), "v.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=12:duration=6", "-pix_fmt", "yuv420p",
                        cls.video], check=True)
        cls.port = free_port()
        cls.cam = FakeCamera(cls.video, cls.port, "admin", "p@ss/1:2").start()

    @classmethod
    def tearDownClass(cls):
        cls.cam.close()

    def src(self, **k):
        return build_source({**IP, "host": "127.0.0.1", "port": self.port, "channel": 1, **k})

    def test_probe_messages(self):
        r = probe(self.src())
        self.assertTrue(r["ok"], r)
        self.assertGreater(len(r["image"]), 5000)
        self.assertIn("Login yoki parol", probe(self.src(password="xato"))["error"])
        self.assertIn("oqim yo'li", probe(self.src(channel=7))["error"])
        self.assertIn("javob bermadi", probe(self.src(port=free_port()))["error"])

    def test_capture_and_reconnect(self):
        port = free_port()
        cam = FakeCamera(self.video, port, "admin", "p@ss/1:2").start()
        c = Capture(self.src(port=port))
        c.start()
        try:
            self.assertTrue(wait(lambda: c.connected and c.seq > 10, 15), "oqim kelmadi")
            self.assertEqual(c.get()[0].shape[:2], (720, 1280))
            cam.close()                                 # kabel uzildi
            self.assertTrue(wait(lambda: not c.connected, 15), "uzilish sezilmadi")
            cam = FakeCamera(self.video, port, "admin", "p@ss/1:2").start()
            n = c.seq
            self.assertTrue(wait(lambda: c.connected and c.seq > n + 5, 20), "qayta ulanmadi")
        finally:
            c.stop()
            cam.close()


if __name__ == "__main__":
    unittest.main()
