"""Raseed: one FastAPI app. Start reading at app/conversation.py."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import __version__, routes_console, routes_eval, routes_ops, routes_public
from .config import get_settings
from .db import init_db
from .security import get_logger
from .web import BASE_DIR


def _prepare() -> None:
    get_settings().check_production()
    try:
        init_db()
    except Exception as exc:  # /health reports it; the pages stay up
        get_logger().warning("db_init_failed error=%s", type(exc).__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _prepare()
    yield


app = FastAPI(title="Raseed", version=__version__, docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
for module in (routes_public, routes_eval, routes_console, routes_ops):
    app.include_router(module.router)

_prepare()  # serverless hosts may skip the lifespan events
