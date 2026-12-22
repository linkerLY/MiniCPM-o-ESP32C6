"""FastAPI WebSocket server entrypoint for MiniCPM-o 4.5 LAN voice gateway."""

from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import yaml
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from .engines.base import OmniEngine
from .engines.mock_engine import MockEngine
from .session import DeviceSession
from .web_tools import WebContextHelper

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("minicpm-gateway")

SERVER_DIR = Path(__file__).resolve().parent.parent
LIVE_LOG_PATH = SERVER_DIR.parent / "logs" / "chat_live.log"


class _FlushingFileHandler(logging.FileHandler):
    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        self.flush()


def setup_chat_live_logger() -> logging.Logger:
    chat_logger = logging.getLogger("chat_live")
    chat_logger.setLevel(logging.INFO)
    chat_logger.propagate = False
    if not chat_logger.handlers:
        fmt = logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S")
        LIVE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        fh = _FlushingFileHandler(LIVE_LOG_PATH, mode="a", encoding="utf-8")
        fh.setFormatter(fmt)
        chat_logger.addHandler(fh)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        chat_logger.addHandler(sh)
    return chat_logger


chat_log = setup_chat_live_logger()


def load_config(config_path: Optional[Path] = None) -> dict:
    path = config_path or Path(os.environ.get("MINICPM_CONFIG", SERVER_DIR / "config.yaml"))
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    cfg["_config_dir"] = str(path.parent)
    return cfg


def build_engine(cfg: dict) -> OmniEngine:
    override = os.environ.get("MINICPM_ENGINE", "").strip().lower()
    eng_cfg = cfg.get("engine", {})
    eng_type = override or str(eng_cfg.get("type", "mock")).lower()

    if eng_type == "mock":
        return MockEngine(mode=os.environ.get("MOCK_MODE", "echo"))
    if eng_type == "minicpm_o":
        from .engines.minicpm_o import MiniCpmOEngine

        cfg_dir = Path(cfg.get("_config_dir", SERVER_DIR))
        return MiniCpmOEngine(eng_cfg, base_dir=cfg_dir)
    raise ValueError(f"Unsupported engine type: {eng_type}")


def create_app(config: Optional[dict] = None, engine: Optional[OmniEngine] = None) -> FastAPI:
    cfg = config or load_config()
    active_sessions: dict[str, DeviceSession] = {}
    app_engine = engine or build_engine(cfg)
    cfg_dir = Path(cfg.get("_config_dir", SERVER_DIR))
    web_helper = WebContextHelper(cfg.get("web_search", {}), base_dir=cfg_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Loading engine: %s", app_engine.name)
        await app_engine.load()
        await web_helper.load()
        logger.info("Engine ready: %s (VRAM=%.2f GB)", app_engine.name, app_engine.vram_used_gb())
        ref_name = Path(str(cfg.get("engine", {}).get("ref_audio_path", ""))).name or "default"
        chat_log.info(
            "[状态] 网关已就绪 | 引擎=%s | 音色=%s | 显存=%.2f GB",
            app_engine.name,
            ref_name,
            app_engine.vram_used_gb(),
        )
        yield
        for sess in list(active_sessions.values()):
            await sess.shutdown()
        active_sessions.clear()
        await web_helper.close()
        await app_engine.close()

    app = FastAPI(title="MiniCPM-o LAN Voice Gateway", lifespan=lifespan)
    app.state.config = cfg
    app.state.engine = app_engine
    app.state.web_helper = web_helper
    app.state.sessions = active_sessions

    @app.get("/health")
    async def health():
        return JSONResponse(
            {
                "status": "ok",
                "engine": app_engine.name,
                "vram_used_gb": round(app_engine.vram_used_gb(), 2),
                "active_devices": list(active_sessions.keys()),
            }
        )

    @app.websocket("/ws")
    async def websocket_endpoint(
        websocket: WebSocket,
        device_id: str = Query(default="c6-01"),
        token: str = Query(default=""),
    ):
        srv_cfg = cfg.get("server", {})
        expected_token = str(srv_cfg.get("device_token", ""))
        allow_anon = bool(srv_cfg.get("allow_anonymous", False))

        if not allow_anon and expected_token and token != expected_token:
            await websocket.close(code=4001, reason="Unauthorized")
            return

        await websocket.accept()
        logger.info("Device connected: %s", device_id)
        chat_log.info("[状态] 设备已连接: %s", device_id)

        old = active_sessions.pop(device_id, None)
        if old is not None:
            await old.shutdown()

        session = DeviceSession(websocket, device_id, app_engine, cfg, web_helper=web_helper)
        active_sessions[device_id] = session
        try:
            await session.run()
        except WebSocketDisconnect:
            logger.info("Device disconnected: %s", device_id)
            chat_log.info("[状态] 设备已断开: %s", device_id)
        finally:
            if active_sessions.get(device_id) is session:
                active_sessions.pop(device_id, None)

    return app


app = create_app()
