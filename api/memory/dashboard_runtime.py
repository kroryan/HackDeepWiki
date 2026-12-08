"""Lifecycle adapter for the embedded Engraphis dashboard.

Loopback on a free port by default (desktop). In LAN/server mode the launcher
sets HACKDEEPWIKI_ENGRAPHIS_HOST/PORT so browsers on other machines can load it.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
from dataclasses import dataclass
from typing import Any


@dataclass
class DashboardRuntime:
    server: Any
    thread: threading.Thread
    port: int


logger = logging.getLogger(__name__)


def _free_loopback_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
        connection.bind((host, 0))
        return int(connection.getsockname()[1])


def dashboard_host() -> str:
    return (os.environ.get("HACKDEEPWIKI_ENGRAPHIS_HOST") or "127.0.0.1").strip() or "127.0.0.1"


def _port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            connection.bind((host, port))
            return True
        except OSError:
            return False


def _dashboard_port(host: str) -> int:
    wanted = (os.environ.get("HACKDEEPWIKI_ENGRAPHIS_PORT") or "").strip()
    if wanted.isdigit() and 0 < int(wanted) < 65536:
        if _port_free(host, int(wanted)):
            return int(wanted)
        logger.warning("Engraphis dashboard port %s is busy; using a free one", wanted)
    return _free_loopback_port(host)


def start_dashboard(application: Any) -> DashboardRuntime:
    import uvicorn

    host = dashboard_host()
    port = _dashboard_port(host)
    config = uvicorn.Config(
        application,
        host=host,
        port=port,
        log_level="warning",
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run,
        name="engraphis-dashboard",
        daemon=True,
    )
    thread.start()
    return DashboardRuntime(server=server, thread=thread, port=port)


def stop_dashboard(runtime: DashboardRuntime | None) -> None:
    if runtime is None:
        return
    runtime.server.should_exit = True
    if runtime.thread.is_alive():
        runtime.thread.join(timeout=5)
