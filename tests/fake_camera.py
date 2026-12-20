"""Soxta IP-kamera: RTSP server (Digest login, Hikvision yo'li). Video fayldan H.264 oqim beradi.

Haqiqiy kamera bo'lmagan joyda ulanish kodini sinash uchun. Ishga tushirish:
    python tests/fake_camera.py video.mp4 8554 admin parol
"""
import hashlib
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time

PATH = "/Streaming/Channels/101"
REALM, NONCE = "IP Camera", "c2lub3Y"


def md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


class _Session(socketserver.StreamRequestHandler):
    def reply(self, cseq, status="200 OK", headers=(), body=""):
        h = [f"RTSP/1.0 {status}", f"CSeq: {cseq}", *headers]
        if body:
            h += ["Content-Type: application/sdp", f"Content-Length: {len(body)}"]
        with self.lock:
            self.wfile.write(("\r\n".join(h) + "\r\n\r\n" + body).encode())

    def allowed(self, method, auth) -> bool:
        s = self.server
        f = dict(re.findall(r'(\w+)="([^"]*)"', auth or ""))
        ha1, ha2 = md5(f"{s.user}:{REALM}:{s.password}"), md5(f"{method}:{f.get('uri', '')}")
        return f.get("username") == s.user and f.get("response") == md5(f"{ha1}:{NONCE}:{ha2}")

    def handle(self):
        self.lock, self.ff, self.udp = threading.Lock(), None, None
        try:
            while True:
                first = self.rfile.read(1)
                if not first:
                    return
                if first == b"$":                           # mijozning RTCP paketi: o'tkazib yuboriladi
                    h = self.rfile.read(3)
                    self.rfile.read(int.from_bytes(h[1:3], "big"))
                    continue
                method, url, _ = (first + self.rfile.readline()).decode().split()
                hdr = {}
                while (line := self.rfile.readline().decode().strip()):
                    k, v = line.split(":", 1)
                    hdr[k.lower()] = v.strip()
                seq = hdr.get("cseq", "0")
                if method == "OPTIONS":
                    self.reply(seq, headers=["Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN"])
                elif not self.allowed(method, hdr.get("authorization")):
                    self.reply(seq, "401 Unauthorized", [f'WWW-Authenticate: Digest realm="{REALM}", nonce="{NONCE}"'])
                elif PATH not in url:
                    self.reply(seq, "404 Not Found")
                elif method == "DESCRIBE":
                    self.reply(seq, headers=[f"Content-Base: {url}/"], body=self.server.sdp)
                elif method == "SETUP":
                    self.reply(seq, headers=["Transport: RTP/AVP/TCP;unicast;interleaved=0-1", "Session: 1"])
                elif method == "PLAY":
                    self.reply(seq, headers=["Session: 1"])
                    threading.Thread(target=self.stream, daemon=True).start()
                else:
                    self.reply(seq)
                    if method == "TEARDOWN":
                        return
        except (OSError, ValueError):
            pass
        finally:
            if self.ff:
                self.ff.kill()
            if self.udp:
                self.udp.close()

    def stream(self):
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        self.udp.bind(("127.0.0.1", 0))
        self.ff = subprocess.Popen([*self.server.encode(True), f"rtp://127.0.0.1:{self.udp.getsockname()[1]}?pkt_size=1300"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        self.server.sessions.append(self)
        try:
            while True:
                pkt = self.udp.recv(2048)
                if 200 <= pkt[1] <= 204:                    # RTCP shu portga kelmaydi, ehtiyot uchun
                    continue
                with self.lock:
                    self.wfile.write(b"$\x00" + len(pkt).to_bytes(2, "big") + pkt)
        except OSError:
            self.ff.kill()


class FakeCamera(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, video: str, port: int, user: str, password: str):
        self.video, self.user, self.password, self.sessions = video, user, password, []
        out = subprocess.run([*self.encode(False), "-t", "0.2", "-sdp_file", "pipe:1", "rtp://127.0.0.1:9?pkt_size=1300"],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout
        fmtp = [ln for ln in out.splitlines() if ln.startswith(("m=", "b=", "a=rtpmap", "a=fmtp"))]
        fmtp = [re.sub(r"^m=video \d+", "m=video 0", ln) for ln in fmtp]
        self.sdp = "\r\n".join(["v=0", "o=- 0 0 IN IP4 127.0.0.1", "s=Camora", "c=IN IP4 0.0.0.0", "t=0 0",
                                *fmtp, "a=control:trackID=1"]) + "\r\n"
        super().__init__(("127.0.0.1", port), _Session)

    def encode(self, live: bool) -> list[str]:
        return ["ffmpeg", "-v", "error", *(["-re", "-stream_loop", "-1"] if live else []), "-i", self.video, "-an",
                "-vf", "scale=-2:720,fps=12", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-g", "12", "-pix_fmt", "yuv420p", "-bsf:v", "dump_extra", "-f", "rtp"]

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def close(self):
        """Kabel uzilgandek: hamma ulanish yopiladi."""
        self.shutdown()
        self.server_close()
        for s in self.sessions:
            s.ff.kill()
            try:
                s.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


if __name__ == "__main__":
    FakeCamera(sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]).start()
    print("tayyor", PATH, flush=True)
    while True:
        time.sleep(1)
