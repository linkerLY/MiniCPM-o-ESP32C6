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


def _deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def load_config(config_path: Optional[Path] = None) -> dict:
    path = config_path or Path(os.environ.get("MINICPM_CONFIG", SERVER_DIR / "config.yaml"))
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    local_path = path.parent / "config.local.yaml"
    if local_path.exists():
        with open(local_path, "r", encoding="utf-8") as f:
            local_cfg = yaml.safe_load(f) or {}
        if isinstance(local_cfg, dict):
            cfg = _deep_merge(cfg, local_cfg)
            logger.info("Merged local config override: %s", local_path.name)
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
    if eng_type == "pipeline":
        from .engines.pipeline import PipelineEngine

        cfg_dir = Path(cfg.get("_config_dir", SERVER_DIR))
        return PipelineEngine(cfg, base_dir=cfg_dir)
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
        if not getattr(app_engine, "handles_asr_and_web", False):
            await web_helper.load()
        logger.info("Engine ready: %s (VRAM=%.2f GB)", app_engine.name, app_engine.vram_used_gb())
        if getattr(app_engine, "handles_asr_and_web", False):
            ref_path = str(cfg.get("pipeline", {}).get("tts", {}).get("ref_audio_path", ""))
        else:
            ref_path = str(cfg.get("engine", {}).get("ref_audio_path", ""))
        ref_name = Path(ref_path).name if ref_path else "default"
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

    @app.get("/api/speakers")
    async def api_speakers():
        fn = getattr(app_engine, "list_speakers_info", None)
        if callable(fn):
            return JSONResponse({"supported": True, "speakers": fn()})
        return JSONResponse({"supported": False, "speakers": []})

    @app.get("/api/memory")
    async def api_memory():
        fn = getattr(app_engine, "get_memory_snapshot", None)
        if callable(fn):
            return JSONResponse({"supported": True, "memory": fn()})
        return JSONResponse({"supported": False, "memory": None})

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
