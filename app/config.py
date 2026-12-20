"""Sozlamalar: .env faylidan o'qiladi (kutubxonasiz)."""
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CLIPS = DATA / "clips"
MODELS = ROOT / "models"
STATIC = Path(__file__).resolve().parent / "static"


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)


@dataclass
class Config:
    camera_source: str
    dashboard_password: str
    secret_key: str
    telegram_bot_token: str
    telegram_chats: dict[str, list[int]]  # staff (ofitsiantlar guruhi), manager, owner
    ollama_url: str
    ollama_model: str
    detect_fps: float
    clip_keep_days: int
    detector_device: str
    detector_model: str
    detect_size: int
    pos_provider: str
    pos_account: str
    pos_token: str
    pos_url: str
    pos_webhook_secret: str
    pos_sync_sec: int
    pos_mock_path: str


def load() -> Config:
    _load_env(ROOT / ".env")
    g = os.environ.get

    def ids(key: str) -> list[int]:
        return [int(x) for x in g(key, "").replace(" ", "").split(",") if x.lstrip("-").isdigit()]

    common = ids("TELEGRAM_CHAT_IDS")  # eski sozlama: menejer va ega uchun umumiy
    DATA.mkdir(exist_ok=True)
    CLIPS.mkdir(exist_ok=True)
    return Config(
        camera_source=g("CAMERA_SOURCE", "0"),
        dashboard_password=g("DASHBOARD_PASSWORD", ""),
        secret_key=g("SECRET_KEY", "") or secrets.token_hex(32),
        telegram_bot_token=g("TELEGRAM_BOT_TOKEN", ""),
        telegram_chats={"staff": ids("TELEGRAM_STAFF_CHAT_IDS"), "manager": ids("TELEGRAM_MANAGER_CHAT_IDS") or common,
                        "owner": ids("TELEGRAM_OWNER_CHAT_IDS") or common},
        ollama_url=g("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
        ollama_model=g("OLLAMA_MODEL", "qwen3-vl:2b"),
        detect_fps=float(g("DETECT_FPS", "10")),
        clip_keep_days=int(g("CLIP_KEEP_DAYS", "14")),
        detector_device=g("DETECTOR_DEVICE", "AUTO"),
        detector_model=g("DETECTOR_MODEL", "dfine_s.onnx"),
        detect_size=int(g("DETECT_SIZE", "544")),
        pos_provider=g("POS_PROVIDER", "none"),
        pos_account=g("POS_ACCOUNT", ""),
        pos_token=g("POS_TOKEN", ""),
        pos_url=g("POS_URL", ""),
        pos_webhook_secret=g("POS_WEBHOOK_SECRET", ""),
        pos_sync_sec=int(g("POS_SYNC_SEC", "60")),
        pos_mock_path=g("POS_MOCK_PATH", str(DATA / "pos_mock.json")),
    )
