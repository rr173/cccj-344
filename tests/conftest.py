"""Shared fixtures: a real HTTP gateway double plus ledger app factories."""

from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

from .gateway_double import GatewayState, create_gateway_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class GatewayServer:
    def __init__(self, base_url: str, state: GatewayState):
        self.base_url = base_url
        self.state = state

    def control(self, path: str, method: str = "POST", **kwargs):
        with httpx.Client(base_url=self.base_url, timeout=5) as client:
            resp = client.request(method, path, **kwargs)
        resp.raise_for_status()
        return resp.json()

    def operations(self):
        return self.control("/test/operations", method="GET")

    def reset(self):
        return self.control("/test/reset")

    def drop_next(self, kind: str, times: int = 1):
        return self.control(f"/test/drop-response/{kind}", params={"times": times})

    def fail_next(self, kind: str, times: int = 1):
        return self.control(f"/test/fail-next/{kind}", params={"times": times})

    def block(self, kind: str):
        return self.control(f"/test/block/{kind}")

    def unblock(self, kind: str):
        return self.control(f"/test/unblock/{kind}")

    def set_callback_url(self, url: str):
        return self.control("/test/callback-url", json={"callback_url": url})


@pytest.fixture(scope="session")
def gateway_server(tmp_path_factory) -> GatewayServer:
    tmp = tmp_path_factory.mktemp("gateway")
    state = GatewayState(str(tmp / "gateway.db"))
    port = _free_port()
    config = uvicorn.Config(
        create_gateway_app(state),
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with httpx.Client() as client:
                if client.get(f"http://127.0.0.1:{port}/test/operations", timeout=1).status_code == 200:
                    break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:
        raise RuntimeError("gateway double failed to start")
    gw = GatewayServer(f"http://127.0.0.1:{port}", state)
    yield gw
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture()
def gateway(gateway_server) -> GatewayServer:
    gateway_server.reset()
    return gateway_server


@pytest.fixture()
def make_client(tmp_path, gateway_server):
    """Factory: each call gets a fresh ledger database wired to the gateway."""

    created: list[TestClient] = []

    def _factory(name: str | None = None, timeout: float = 2.0) -> TestClient:
        db_path = str(tmp_path / f"{name or ('app' + str(len(created)))}.db")
        settings = Settings(
            db_path=db_path,
            gateway_url=gateway_server.base_url,
            gateway_timeout=timeout,
        )
        client = TestClient(create_app(settings))
        client.__enter__()  # run lifespan -> database.init()
        created.append(client)
        return client

    yield _factory
    for client in created:
        client.__exit__(None, None, None)


@pytest.fixture()
def client(make_client) -> TestClient:
    return make_client("default")
