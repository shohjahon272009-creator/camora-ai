"""REST, WebSocket, jonli tasvir, kirish (LLTD 7)."""
import asyncio
import hashlib
import hmac
import re
import time
from typing import Annotated, Literal

import cv2
from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, field_validator, model_validator

from . import cameras
from .config import CLIPS
from .events import public

COOKIE = "camora_session"
TTL = 12 * 3600
MEDIA_RE = re.compile(r"^\d+\.(mp4|jpg)$")


class SafeRoute(APIRoute):
    """Tekshiruv xatosi (422) javobida `input` yo'q: JSON'dagi NaN javobni yasashga to'sqinlik qilmasin."""

    def get_route_handler(self):
        orig = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await orig(request)
            except RequestValidationError as exc:
                errs = [{k: v for k, v in e.items() if k != "input"} for e in exc.errors()]
                return JSONResponse({"detail": jsonable_encoder(errs)}, status_code=422)
        return handler


class LoginIn(BaseModel):
    password: str = Field(max_length=200)


class ZoneIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    kind: Literal["table", "queue"]
    polygon: list[list[float]] = Field(min_length=3, max_length=40)
    wait_sec: int | None = Field(None, ge=5, le=3600)
    seat_sec: int | None = Field(None, ge=1, le=600)
    queue_n: int | None = Field(None, ge=1, le=50)
    queue_sec: int | None = Field(None, ge=1, le=3600)
    pos_table: str | None = Field(None, max_length=40)
    camera_id: int | None = None        # berilmasa birinchi kamera

    @field_validator("polygon")
    @classmethod
    def _unit(cls, v):
        if any(len(p) != 2 or not (0 <= p[0] <= 1 and 0 <= p[1] <= 1) for p in v):
            raise ValueError("nuqtalar 0..1 oralig'ida bo'lishi kerak")
        return [[round(x, 4), round(y, 4)] for x, y in v]


class CameraIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    kind: Literal["hall", "cash", "kitchen"]
    mode: Literal["ip", "manual"] = "ip"
    brand: Literal["hikvision", "dahua", "tapo", "phone", "other"] = "hikvision"
    host: str = Field("", max_length=253)
    port: int | None = Field(None, ge=1, le=65535)
    user: str = Field("", max_length=100)
    password: str | None = Field(None, max_length=200)  # None: saqlangan parol qoladi
    channel: int = Field(1, ge=1, le=64)
    light: bool = False                                 # yengil oqim: past sifat, kam yuklama
    path: str = Field("", max_length=300)
    source: str = Field("", max_length=500)


class CameraTestIn(CameraIn):
    id: int | None = None


class PosIn(BaseModel):
    provider: Literal["none", "mock", "poster", "webhook"]
    account: str = Field("", max_length=60, pattern=r"^[A-Za-z0-9-]*$")
    token: str | None = Field(None, max_length=300)     # None: saqlangan token qoladi
    url: str = Field("", max_length=500, pattern=r"^(https?://\S+)?$")


class FeedbackIn(BaseModel):
    status: Literal["confirmed", "false"]


class MinIn(BaseModel):
    min_qty: float | None = Field(None, ge=0)


class MockOrderIn(BaseModel):
    table_ref: str = Field(min_length=1, max_length=40)
    total: float = Field(0, ge=0)
    closed: bool = True


class MockStockIn(BaseModel):
    external_id: str = Field(min_length=1, max_length=80)
    delta: float


ChatIds = Annotated[list[int], Field(max_length=20)]


class ChatsIn(BaseModel):
    staff: ChatIds = []
    manager: ChatIds = []
    owner: ChatIds = []


class StageIn(BaseModel):
    on: bool
    sec: int = Field(ge=5, le=7200)
    demo_sec: int = Field(ge=1, le=600)
    to: list[Literal["staff", "manager", "owner"]] = Field(min_length=1, max_length=3)


class RemindIn(BaseModel):
    on: bool
    sec: int = Field(ge=5, le=7200)
    demo_sec: int = Field(ge=1, le=600)


class StagesIn(BaseModel):
    stages: list[StageIn] = Field(min_length=3, max_length=3)
    remind: RemindIn

    @model_validator(mode="after")
    def _order(self):
        for key in ("sec", "demo_sec"):
            t = [getattr(x, key) for x in self.stages if x.on]
            if any(a >= b for a, b in zip(t, t[1:])):
                raise ValueError("bosqich vaqtlari o'sib borishi kerak")
        return self


class UniformIn(BaseModel):
    apron: bool = True
    shoes: bool = True
    head: bool = False


class SettingsIn(BaseModel):
    demo: bool | None = None
    telegram_chats: ChatsIn | None = None
    stages: StagesIn | None = None
    uniform: UniformIn | None = None


def build(app_state) -> APIRouter:
    """app_state: cfg, db, cams, service, pos_conf, set_pos, hub, get_demo, set_demo, chats, get_stages, set_stages."""
    s = app_state
    key = s.cfg.secret_key.encode()

    def sign(exp: int) -> str:
        return f"{exp}.{hmac.new(key, str(exp).encode(), hashlib.sha256).hexdigest()}"

    def valid(token: str | None) -> bool:
        if not token or "." not in token:
            return False
        exp, _ = token.split(".", 1)
        return exp.isascii() and exp.isdigit() and len(exp) < 12 and int(exp) > time.time() and hmac.compare_digest(token.encode(), sign(int(exp)).encode())

    def auth(request: Request):
        if not valid(request.cookies.get(COOKIE)):
            raise HTTPException(401, "Kirish kerak")

    pub = APIRouter(prefix="/api", route_class=SafeRoute)
    api = APIRouter(prefix="/api", dependencies=[Depends(auth)], route_class=SafeRoute)

    @pub.post("/login")
    async def login(body: LoginIn, response: Response):
        pw = s.cfg.dashboard_password
        if not pw or not hmac.compare_digest(body.password.encode(), pw.encode()):
            await asyncio.sleep(0.7)  # parol tanlashni sekinlashtiradi
            raise HTTPException(401, "Parol noto'g'ri")
        response.set_cookie(COOKIE, sign(int(time.time()) + TTL), max_age=TTL, httponly=True, samesite="strict")
        return {"ok": True}

    @pub.post("/logout")
    async def logout(response: Response):
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @api.get("/me")
    async def me():
        return {"ok": True}

    @api.get("/state")
    async def state():
        return s.service.state(s.get_demo())

    def unit(cid: int):
        u = s.cams.units.get(cid)
        if u is None:
            raise HTTPException(404, "Kamera topilmadi")
        return u

    @api.get("/cameras/{cid}/stream.mjpg")
    async def stream(cid: int):
        u = unit(cid)

        async def gen():
            last = None
            while s.cams.units.get(cid) is u:   # kamera o'chirilsa, oqim ham tugaydi
                jpg = u.analyzer.latest_jpeg
                if jpg is not None and jpg is not last:
                    last = jpg
                    yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n"
                await asyncio.sleep(0.05)
        return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame",
                                 headers={"Cache-Control": "no-store"})

    @api.get("/cameras/{cid}/snapshot.jpg")
    async def snapshot(cid: int):
        frame, _, _ = unit(cid).capture.get()
        if frame is None:
            raise HTTPException(503, "Kameradan kadr yo'q")
        ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return Response(jpg.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    def refresh_zones():
        s.cams.reload()

    def camera_conf(body: CameraIn, cid: int | None) -> tuple[str, dict]:
        """Forma -> (oqim manzili, saqlanadigan maydonlar)."""
        conf = body.model_dump(exclude={"name", "kind", "id"})
        old = next((c["conf"] for c in s.db.cameras() if c["id"] == cid), None)
        if body.mode == "manual":
            src = body.source.strip()
            if old and old["mode"] == "manual" and src == cameras.mask(old["source"]):
                src = old["source"]                     # ekranda yulduzcha bilan turgan manzil o'zgarmagan
            conf = {"mode": "manual", "source": src}
        else:
            conf.pop("source")
            if body.password is None:
                # saqlangan parol faqat o'sha qurilma va login uchun ishlatiladi
                same = old and old["mode"] == "ip" and all(old[k] == conf[k] for k in ("host", "port", "user", "brand"))
                conf["password"] = old["password"] if same else ""
        try:
            return cameras.build_source(conf), conf
        except ValueError as e:
            raise HTTPException(422, str(e))

    @api.get("/cameras")
    async def cameras_list():
        return [cameras.public(c) for c in s.db.cameras()]

    @api.post("/cameras/test")
    async def camera_test(body: CameraTestIn):
        src, _ = camera_conf(body, body.id)
        # ishlab turgan manbani ikkinchi marta ochib bo'lmaydi (veb-kamera), tayyor kadr olinadi
        u = next((u for u in s.cams.units.values() if u.capture.source == src and u.capture.connected), None)
        frame = u.capture.get()[0] if u else None
        if frame is not None:
            return cameras.as_image(cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes())
        return await asyncio.to_thread(cameras.probe, src)

    @api.post("/cameras")
    async def camera_create(body: CameraIn):
        if len(s.db.cameras()) >= cameras.MAX_CAMERAS:
            raise HTTPException(409, f"Bitta kompyuterga ko'pi bilan {cameras.MAX_CAMERAS} ta kamera ulanadi")
        src, conf = camera_conf(body, None)
        out = s.db.camera_save(body.name.strip(), body.kind, src, conf)
        s.cams.reload()
        return cameras.public(out)

    @api.put("/cameras/{cid}")
    async def camera_update(cid: int, body: CameraIn):
        unit(cid)
        src, conf = camera_conf(body, cid)
        out = s.db.camera_save(body.name.strip(), body.kind, src, conf, cid)
        s.cams.reload()
        return cameras.public(out)

    @api.delete("/cameras/{cid}")
    async def camera_delete(cid: int):
        unit(cid)
        s.db.camera_delete(cid)
        s.cams.reload()
        return {"ok": True}

    def zone_data(z: ZoneIn) -> dict:
        d, ids = z.model_dump(), [c["id"] for c in s.db.cameras()]
        if d["camera_id"] is None and ids:
            d["camera_id"] = ids[0]
        if d["camera_id"] not in ids:
            raise HTTPException(422, "Kamera topilmadi")
        return d

    @api.get("/zones")
    async def zones():
        return s.db.zones()

    @api.post("/zones")
    async def zone_create(z: ZoneIn):
        out = s.db.zone_save(zone_data(z))
        refresh_zones()
        return out

    @api.put("/zones/{zid}")
    async def zone_update(zid: int, z: ZoneIn):
        out = s.db.zone_save(zone_data(z), zid)
        if out is None:
            raise HTTPException(404, "Zona topilmadi")
        refresh_zones()
        return out

    @api.delete("/zones/{zid}")
    async def zone_delete(zid: int):
        s.db.zone_delete(zid)
        refresh_zones()
        return {"ok": True}

    @api.get("/events")
    async def events(date: str | None = None, kind: Literal["wait", "queue", "no_receipt", "low_stock", "left", "uniform"] | None = None,
                     status: Literal["new", "confirmed", "false", "ai_rejected"] | None = None):
        if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise HTTPException(422, "Sana YYYY-MM-DD ko'rinishida bo'lishi kerak")
        try:
            return [public(e) for e in s.db.events(date, kind, status)]
        except ValueError:
            raise HTTPException(422, "Sana noto'g'ri")

    @api.get("/events/{eid}")
    async def event(eid: int):
        e = s.db.event(eid)
        if e is None:
            raise HTTPException(404, "Hodisa topilmadi")
        return public(e)

    @api.post("/events/{eid}/feedback")
    async def feedback(eid: int, body: FeedbackIn):
        e = await s.service.feedback(eid, body.status, "dashboard")
        if e is None:
            raise HTTPException(409, "Hodisa topilmadi yoki allaqachon belgilangan")
        return public(e)

    @api.get("/media/{name}")
    async def media(name: str):
        if not MEDIA_RE.fullmatch(name) or not (CLIPS / name).is_file():
            raise HTTPException(404, "Fayl topilmadi")
        return FileResponse(CLIPS / name, media_type="video/mp4" if name.endswith(".mp4") else "image/jpeg")

    @api.get("/stats/today")
    async def stats():
        return s.db.stats_today(s.get_demo())

    def settings_out():
        return {"demo": s.get_demo(), "telegram_chats": s.chats(), "stages": s.get_stages(),
                "uniform": s.db.get_setting("uniform") or UniformIn().model_dump()}

    @api.get("/settings")
    async def settings_get():
        return settings_out()

    @api.put("/settings")
    async def settings_put(body: SettingsIn):
        if body.demo is not None:
            s.set_demo(body.demo)
        if body.telegram_chats is not None:
            s.db.set_setting("telegram_chats", body.telegram_chats.model_dump())
        if body.stages is not None:
            s.set_stages(body.stages.model_dump())
        if body.uniform is not None:
            s.db.set_setting("uniform", body.uniform.model_dump())
        return settings_out()

    # --- ombor va POS
    inv = s.inventory

    def pos_out() -> dict:
        c = s.pos_conf()
        return {"provider": c["provider"], "account": c["account"], "url": c["url"], "has_token": bool(c["token"])}

    @api.get("/pos/config")
    async def pos_config():
        return pos_out()

    @api.put("/pos/config")
    async def pos_config_put(body: PosIn):
        old, new = s.pos_conf(), body.model_dump()
        if new["token"] is None:        # saqlangan token boshqa manzilga ketib qolmasin
            same = all(old[k] == new[k] for k in ("provider", "account", "url"))
            new["token"] = old["token"] if same else ""
        if body.provider == "poster" and not (new["account"] and new["token"]):
            raise HTTPException(422, "Poster uchun akkaunt nomi va token kerak")
        if body.provider == "webhook" and not new["url"]:
            raise HTTPException(422, "Kassa dasturi manzilini kiriting")
        s.set_pos(new)
        return {**pos_out(), "status": await inv.sync()}

    @api.get("/pos/status")
    async def pos_status():
        return inv.status()

    @api.post("/pos/sync")
    async def pos_sync():
        return await inv.sync()

    @api.get("/pos/orders")
    async def pos_orders(date: str | None = None):
        if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise HTTPException(422, "Sana YYYY-MM-DD ko'rinishida bo'lishi kerak")
        return s.db.pos_orders(date)

    @api.get("/stock")
    async def stock():
        return s.db.stock()

    @api.put("/stock/{item_id}")
    async def stock_min(item_id: int, body: MinIn):
        out = s.db.stock_set_min(item_id, body.min_qty)
        if out is None:
            raise HTTPException(404, "Tovar topilmadi")
        return out

    @api.post("/pos/mock/order")
    async def mock_order(body: MockOrderIn):
        if not inv.pos.supports_push:
            raise HTTPException(409, "Faqat simulyator rejimida ishlaydi")
        o = inv.pos.add_order(body.table_ref, body.total, body.closed)
        await inv.sync()
        return {"external_id": o.external_id, "table_ref": o.table_ref, "total": o.total, "status": o.status}

    @api.post("/pos/mock/stock")
    async def mock_stock(body: MockStockIn):
        if not inv.pos.supports_push:
            raise HTTPException(409, "Faqat simulyator rejimida ishlaydi")
        q = inv.pos.adjust_stock(body.external_id, body.delta)
        if q is None:
            raise HTTPException(404, "Tovar topilmadi")
        await inv.sync()
        return {"external_id": body.external_id, "qty": q}

    @pub.post("/pos/webhook")
    async def pos_webhook(request: Request):
        secret = s.cfg.pos_webhook_secret
        if not secret or not hmac.compare_digest(request.headers.get("X-Camora-Secret", "").encode(), secret.encode()):
            raise HTTPException(401, "Maxfiy kalit noto'g'ri")
        if not hasattr(inv.pos, "push"):
            raise HTTPException(409, "POS_PROVIDER=webhook bo'lishi kerak")
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(422, "JSON noto'g'ri")
        if not isinstance(data, dict):
            raise HTTPException(422, "JSON obyekt bo'lishi kerak")
        n_orders, n_stock = inv.pos.push(data)
        await inv.sync()
        return {"ok": True, "orders": n_orders, "stock": n_stock}

    @pub.websocket("/ws")
    async def ws(sock: WebSocket):
        if not valid(sock.cookies.get(COOKIE)):
            await sock.close(code=4401)
            return
        await sock.accept()
        s.hub.clients.add(sock)
        try:
            while True:
                await sock.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            s.hub.clients.discard(sock)

    root = APIRouter()
    root.include_router(pub)
    root.include_router(api)
    return root
