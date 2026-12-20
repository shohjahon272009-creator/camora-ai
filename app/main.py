"""Camora MVP: ishga tushirish nuqtasi."""
import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import api, config
from .bot import Notifier
from .cameras import Cameras
from .db import Db
from .detector import Detector
from .events import EventService, Hub
from .inventory import InventoryService
from .pos import make_adapter
from .rules import DEF_STAGES
from .uniform import UniformService
from .vlm import Vlm

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("camora")

cfg = config.load()
db = Db()
hub = Hub()
state = SimpleNamespace(cfg=cfg, db=db, hub=hub)

state.get_demo = lambda: bool(db.get_setting("demo", False))


def _chats() -> dict[str, list[int]]:
    saved = db.get_setting("telegram_chats")
    if saved is None:
        old = db.get_setting("telegram_chat_ids")  # rollar paydo bo'lishidan oldingi sozlama
        saved = {"staff": cfg.telegram_chats["staff"], "manager": old, "owner": old} if old else cfg.telegram_chats
    return saved


state.chats = _chats
state.get_stages = lambda: db.get_setting("stages", DEF_STAGES)

db.cameras_init(db.get_setting("camera_source", cfg.camera_source))
vlm = Vlm(cfg.ollama_url, cfg.ollama_model)


async def _stats():
    return db.stats_today(state.get_demo())


async def _feedback(eid: int, status: str, by: str):
    return await service.feedback(eid, status, by)


notifier = Notifier(cfg.telegram_bot_token, state.chats, _feedback, _stats)
cams = Cameras(db, lambda: Detector(cfg.detector_device, cfg.detector_model, cfg.detect_size), state.get_demo,
               state.get_stages, cfg.detect_fps, on_event=lambda ev: service.submit(ev))
service = EventService(db, cams, vlm, notifier, hub, state.get_stages)

uniform = UniformService(db, cams, vlm, notifier, hub, state.get_demo, lambda: service.ollama_ok)


def _pos_conf() -> dict:
    """Dashboardda saqlangan kassa sozlamasi, bo'lmasa .env."""
    return db.get_setting("pos") or {"provider": cfg.pos_provider, "account": cfg.pos_account,
                                     "token": cfg.pos_token, "url": cfg.pos_url}


def _adapter(c: dict):
    return make_adapter(SimpleNamespace(pos_provider=c["provider"], pos_account=c["account"], pos_token=c["token"],
                                        pos_url=c["url"], pos_mock_path=cfg.pos_mock_path))


inventory = InventoryService(db, _adapter(_pos_conf()), notifier, hub, cfg.pos_sync_sec)
service.inventory = inventory
inventory.events = service


def _set_demo(flag: bool):
    db.set_setting("demo", bool(flag))
    cams.set_demo(bool(flag))


def _set_stages(stages: dict):
    db.set_setting("stages", stages)
    cams.set_stages(stages)


def _set_pos(conf: dict):
    db.set_setting("pos", conf)
    inventory.use(_adapter(conf))


state.set_demo = _set_demo
state.set_stages = _set_stages
state.pos_conf, state.set_pos = _pos_conf, _set_pos
state.cams, state.service, state.inventory = cams, service, inventory


@asynccontextmanager
async def lifespan(_: FastAPI):
    service.loop = asyncio.get_running_loop()
    if not cfg.dashboard_password:
        log.warning("DASHBOARD_PASSWORD .env da berilmagan: dashboardga kirib bo'lmaydi")
    cams.reload()
    try:
        await notifier.start()
    except Exception:  # noqa: BLE001
        log.exception("Telegram-bot ishga tushmadi")
    if not notifier.enabled:
        log.warning("TELEGRAM_BOT_TOKEN berilmagan: signallar faqat dashboardda ko'rinadi")
    task = asyncio.create_task(service.watch(state.get_demo, cfg.clip_keep_days))
    inv_task = asyncio.create_task(inventory.loop())  # kassa keyin dashboarddan ulanishi mumkin
    uni_task = asyncio.create_task(uniform.loop())
    if not inventory.enabled:
        log.info("Kassa ulanmagan: ombor moduli kutmoqda")
    yield
    task.cancel()
    inv_task.cancel()
    uni_task.cancel()
    cams.stop()
    await notifier.stop()


app = FastAPI(title="Camora", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(api.build(state))
app.mount("/static", StaticFiles(directory=config.STATIC), name="static")


@app.api_route("/", methods=["GET", "HEAD"])
async def index():
    return FileResponse(config.STATIC / "index.html", headers={"Cache-Control": "no-store"})
