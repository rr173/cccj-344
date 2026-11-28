"""HTTP client for the external payment gateway.

The gateway is an independent HTTP service and never participates in the local
SQLite transaction.  Contract:

* ``POST /charges``  takes ``operation_key``, ``amount``
* ``POST /refunds``  takes ``operation_key``, ``charge_id``, ``amount``
* both return an ``operation_id``; re-posting the same key with the same body
  returns the same operation, a different body with the same key returns 409
* ``GET /operations/{operation_id}`` returns kind, status
  (pending/succeeded/failed), amount and, for a successful charge, charge_id;
  terminal states never change
* the gateway may drop the connection *after* completing the work, so timeouts
  and 5xx mean "unknown", never "did not happen" — repeated POSTs recover the
  original operation.

Every method here is side-effect free with respect to the local database; the
caller decides how to persist the outcome.  Network calls must therefore never
be made while holding a database write transaction.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx


class GatewayConflict(Exception):
    """Same operation_key reused with different content (HTTP 409)."""


class GatewayUnavailable(Exception):
    """Timeout / connection error / 5xx: the operation's result is unknown."""

    def __init__(self, message: str, *, operation_id: str | None = None):
        super().__init__(message)
        self.operation_id = operation_id


@dataclass(frozen=True)
class Operation:
    operation_id: str
    kind: str
    status: str  # pending | succeeded | failed
    amount: int
    charge_id: str | None = None


class PaymentGateway:
    def __init__(self, base_url: str, timeout: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, timeout=self.timeout)

    def _post(self, path: str, payload: dict) -> str:
        """POST idempotently and return the gateway operation_id.

        A timeout or 5xx does not prove the operation did not happen: raise
        :class:`GatewayUnavailable` so the caller records "unknown" and retries
        later.  If an operation_id was seen before the transport died it is
        carried on the exception, allowing an immediate GET recovery.
        """
        seen_id: str | None = None
        try:
            with self._client() as client:
                resp = client.post(path, json=payload)
        except httpx.TimeoutException as exc:
            raise GatewayUnavailable(f"网关请求超时：{exc}", operation_id=seen_id) from exc
        except httpx.HTTPError as exc:
            raise GatewayUnavailable(f"网关连接失败：{exc}", operation_id=seen_id) from exc

        if resp.status_code == 409:
            raise GatewayConflict(resp.text)
        if resp.status_code >= 500:
            seen_id = _extract_operation_id(resp)
            raise GatewayUnavailable(
                f"网关返回 {resp.status_code}，操作结果未知", operation_id=seen_id
            )
        if resp.status_code >= 400:
            # 4xx other than 409: a definite refusal, not an unknown outcome.
            raise GatewayUnavailable(f"网关拒绝请求（{resp.status_code}）：{resp.text}")
        return _parse_operation_id(resp)

    def create_charge(self, operation_key: str, amount: int) -> str:
        return self._post("/charges", {"operation_key": operation_key, "amount": amount})

    def create_refund(
        self, operation_key: str, charge_id: str, amount: int
    ) -> str:
        return self._post(
            "/refunds",
            {
                "operation_key": operation_key,
                "charge_id": charge_id,
                "amount": amount,
            },
        )

    def get_operation(self, operation_id: str) -> Operation:
        try:
            with self._client() as client:
                resp = client.get(f"/operations/{operation_id}")
        except httpx.HTTPError as exc:
            raise GatewayUnavailable(f"网关查询失败：{exc}", operation_id=operation_id) from exc
        if resp.status_code >= 500:
            raise GatewayUnavailable(
                f"网关返回 {resp.status_code}，操作结果未知", operation_id=operation_id
            )
        if resp.status_code >= 400:
            raise GatewayUnavailable(
                f"网关拒绝查询（{resp.status_code}）：{resp.text}", operation_id=operation_id
            )
        data = resp.json()
        return Operation(
            operation_id=data["operation_id"],
            kind=data["kind"],
            status=data["status"],
            amount=int(data["amount"]),
            charge_id=data.get("charge_id"),
        )


def _parse_operation_id(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except (ValueError, httpx.HTTPError) as exc:
        raise GatewayUnavailable("网关回包无法解析，操作结果未知") from exc
    if not isinstance(data, dict):
        raise GatewayUnavailable("网关回包格式错误，操作结果未知")
    operation_id = data.get("operation_id")
    if not operation_id:
        raise GatewayUnavailable("网关回包缺少 operation_id，操作结果未知")
    return str(operation_id)


def _extract_operation_id(resp: httpx.Response) -> str | None:
    try:
        data = resp.json()
    except (ValueError, httpx.HTTPError):
        return None
    if not isinstance(data, dict):
        return None
    operation_id = data.get("operation_id")
    return str(operation_id) if operation_id else None
