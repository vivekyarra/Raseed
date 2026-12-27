"""Shared helpers for scripts and tests: free ports, in-thread uvicorn, HTTP wait."""
from __future__ import annotations

import os
import socket
import threading
import time
from typing import Any

import httpx
import uvicorn


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ThreadedServer:
    """Runs an ASGI app with uvicorn in a daemon thread on 127.0.0.1:<free port>."""

    def __init__(self, app: Any, port: int | None = None, *, name: str = "server"):
        self.port = port or free_port()
        self.name = name
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
                access_log=False,
                lifespan="on",
            )
        )
        self.thread = threading.Thread(target=self.server.run, name=f"{name}-{self.port}", daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, timeout: float = 25.0) -> "ThreadedServer":
        self.thread.start()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.server.started:
                return self
            if not self.thread.is_alive():
                break
            time.sleep(0.05)
        raise RuntimeError(f"{self.name} did not start on port {self.port}")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=8.0)


def wait_http(url: str, timeout: float = 25.0) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            r = httpx.get(url, timeout=2.0)
            if r.status_code < 500:
                return
        except Exception as exc:  # noqa: BLE001 - retry loop
            last = exc
        time.sleep(0.1)
    raise RuntimeError(f"Service at {url} did not become ready: {last}")


def set_env(**values: str) -> None:
    for key, value in values.items():
        os.environ[str(key).upper()] = str(value)
