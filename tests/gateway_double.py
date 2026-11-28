"""Local HTTP stand-in for the external payment gateway.

A self-contained FastAPI app with its *own* SQLite database (it never shares
the ledger's database) and its own Uvicorn entry point, so tests exercise real
HTTP semantics: idempotent re-posts, 409 on key/body conflict, dropped
responses, failures and blocking.  It never touches real money channels.

Run standalone::

    GATEWAY_DB=/tmp/gateway.db python3 -m tests.gateway_double --port 8081

Test-only control hooks (prefix ``/test/``) let a test:

* make the next POST to a given kind lose its response after the operation is
  durably stored (charge succeeds but the reply is lost),
* make operations fail terminally,
* block/unblock POSTs to simulate an unreachable gateway while the ledger
  must keep serving other artworks,
* register a callback URL the gateway pokes when an operation settles.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

_SCHEMA = """
CREATE TABLE IF NOT EXISTS operations (
    operation_id   TEXT PRIMARY KEY,
    operation_key  TEXT NOT NULL UNIQUE,
    kind           TEXT NOT NULL CHECK (kind IN ('charge', 'refund')),
    body_json      TEXT NOT NULL,
    amount         INTEGER NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    charge_id      TEXT,
    created_at     REAL NOT NULL
);
"""


class GatewayState:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.lock = threading.RLock()
        # Test controls, kept in memory (not part of the money state).
        self.drop_next: dict[str, int] = {"charge": 0, "refund": 0}
        self.fail_next: dict[str, int] = {"charge": 0, "refund": 0}
        self.blocked: dict[str, bool] = {"charge": False, "refund": False}
        self.callback_url: str | None = None

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path, isolation_level=None, timeout=30, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        return conn

    def init(self) -> None:
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA)
        finally:
            conn.close()


def create_gateway_app(state: GatewayState) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state.init()
        yield

    app = FastAPI(title="Payment Gateway Double", lifespan=lifespan)
    app.state.gw = state

    def _row_to_dict(row: sqlite3.Row) -> dict:
        data = {
            "operation_id": row["operation_id"],
            "kind": row["kind"],
            "status": row["status"],
            "amount": row["amount"],
        }
        if row["charge_id"]:
            data["charge_id"] = row["charge_id"]
        return data

    def _maybe_callback(row: sqlite3.Row) -> None:
        url = state.callback_url
        if not url:
            return
        try:
            import httpx

            httpx.post(url, json={"operation_id": row["operation_id"]}, timeout=2)
        except Exception:
            # Callbacks are allowed to be lost; GET stays authoritative.
            pass

    def _settle(conn, row: sqlite3.Row) -> sqlite3.Row:
        kind = row["kind"]
        if row["status"] != "pending":
            return row
        if state.fail_next.get(kind, 0) > 0:
            state.fail_next[kind] -= 1
            conn.execute(
                "UPDATE operations SET status = 'failed' WHERE operation_id = ?",
                (row["operation_id"],),
            )
        elif kind == "charge":
            charge_id = "chg_" + uuid.uuid4().hex
            conn.execute(
                "UPDATE operations SET status = 'succeeded', charge_id = ? WHERE operation_id = ?",
                (charge_id, row["operation_id"]),
            )
        else:
            body = json.loads(row["body_json"])
            charge_id = body["charge_id"]
            charge = conn.execute(
                "SELECT * FROM operations WHERE charge_id = ? AND kind = 'charge'",
                (charge_id,),
            ).fetchone()
            if charge is None:
                conn.execute(
                    "UPDATE operations SET status = 'failed' WHERE operation_id = ?",
                    (row["operation_id"],),
                )
            else:
                refunded = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) AS total FROM operations "
                    "WHERE kind = 'refund' AND charge_id = ? AND status = 'succeeded'",
                    (charge_id,),
                ).fetchone()["total"]
                if refunded + row["amount"] > charge["amount"]:
                    # Gateway contract: cumulative successful refunds never
                    # exceed the captured charge.
                    conn.execute(
                        "UPDATE operations SET status = 'failed' WHERE operation_id = ?",
                        (row["operation_id"],),
                    )
                else:
                    conn.execute(
                        "UPDATE operations SET status = 'succeeded' WHERE operation_id = ?",
                        (row["operation_id"],),
                    )
        out = conn.execute(
            "SELECT * FROM operations WHERE operation_id = ?", (row["operation_id"],)
        ).fetchone()
        _maybe_callback(out)
        return out

    async def _post(kind: str, request: Request):
        payload = await request.json()
        # Simulate a gateway that accepts the connection but never answers.
        # Awaiting (never time.sleep) keeps the event loop free, so the
        # gateway's GET/control endpoints and other kinds stay responsive.
        while state.blocked.get(kind, False):
            import asyncio

            await asyncio.sleep(0.02)

        key = payload.get("operation_key")
        body_json = json.dumps(payload, sort_keys=True)
        with state.lock:
            conn = state.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM operations WHERE operation_key = ?", (key,)
                ).fetchone()
                if existing is not None:
                    if existing["body_json"] != body_json:
                        conn.execute("ROLLBACK")
                        return JSONResponse(
                            status_code=409,
                            content={"detail": "operation_key reused with different content"},
                        )
                    row = _settle(conn, existing)
                    conn.execute("COMMIT")
                else:
                    operation_id = "op_" + uuid.uuid4().hex
                    charge_id = payload.get("charge_id") if kind == "refund" else None
                    conn.execute(
                        """INSERT INTO operations(operation_id, operation_key, kind,
                                                  body_json, amount, status, charge_id,
                                                  created_at)
                           VALUES (?,?,?,?,?, 'pending', ?, ?)""",
                        (
                            operation_id,
                            key,
                            kind,
                            body_json,
                            int(payload["amount"]),
                            charge_id,
                            time.time(),
                        ),
                    )
                    row = _settle(
                        conn,
                        conn.execute(
                            "SELECT * FROM operations WHERE operation_id = ?", (operation_id,)
                        ).fetchone(),
                    )
                    conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

            should_drop = state.drop_next.get(kind, 0) > 0
            if should_drop:
                state.drop_next[kind] -= 1
                # Response lost after the work durably committed.
                return JSONResponse(status_code=599, content=None)
            return JSONResponse(_row_to_dict(row))

    @app.post("/charges")
    async def create_charge(request: Request):
        return await _post("charge", request)

    @app.post("/refunds")
    async def create_refund(request: Request):
        return await _post("refund", request)

    @app.get("/operations/{operation_id}")
    def get_operation(operation_id: str):
        conn = state.connect()
        try:
            row = conn.execute(
                "SELECT * FROM operations WHERE operation_id = ?", (operation_id,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return JSONResponse(status_code=404, content={"detail": "unknown operation"})
        return _row_to_dict(row)

    # -- test-only controls -------------------------------------------------

    @app.post("/test/drop-response/{kind}")
    async def drop_response(kind: str, times: int = 1):
        if kind not in ("charge", "refund"):
            return JSONResponse(status_code=400, content={"detail": "bad kind"})
        state.drop_next[kind] += times
        return {"drop_next": state.drop_next[kind]}

    @app.post("/test/fail-next/{kind}")
    async def fail_next(kind: str, times: int = 1):
        if kind not in ("charge", "refund"):
            return JSONResponse(status_code=400, content={"detail": "bad kind"})
        state.fail_next[kind] += times
        return {"fail_next": state.fail_next[kind]}

    @app.post("/test/block/{kind}")
    async def block(kind: str):
        if kind not in ("charge", "refund"):
            return JSONResponse(status_code=400, content={"detail": "bad kind"})
        state.blocked[kind] = True
        return {"blocked": True}

    @app.post("/test/unblock/{kind}")
    async def unblock(kind: str):
        if kind not in ("charge", "refund"):
            return JSONResponse(status_code=400, content={"detail": "bad kind"})
        state.blocked[kind] = False
        return {"blocked": False}

    @app.post("/test/callback-url")
    async def set_callback_url(request: Request):
        body = await request.json()
        state.callback_url = body.get("callback_url")
        return {"callback_url": state.callback_url}

    @app.get("/test/operations")
    def list_operations():
        conn = state.connect()
        try:
            rows = conn.execute("SELECT * FROM operations ORDER BY created_at, rowid").fetchall()
            return [_row_to_dict(row) for row in rows]
        finally:
            conn.close()

    @app.post("/test/reset")
    async def reset():
        with state.lock:
            conn = state.connect()
            try:
                conn.execute("DELETE FROM operations")
            finally:
                conn.close()
            state.drop_next = {"charge": 0, "refund": 0}
            state.fail_next = {"charge": 0, "refund": 0}
            state.blocked = {"charge": False, "refund": False}
        return {"reset": True}

    return app


def main() -> None:
    import os

    parser = argparse.ArgumentParser(description="Payment gateway double")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    db_path = os.environ.get("GATEWAY_DB", "/tmp/gateway_double.db")
    state = GatewayState(db_path)
    uvicorn.run(create_gateway_app(state), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
