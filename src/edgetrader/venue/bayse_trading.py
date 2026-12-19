"""Authenticated Bayse trading client (live auto-trader).

Verified from official docs on 2026-12-18 (https://docs.bayse.markets/authentication):

* Read endpoints: header ``X-Public-Key: pk_*``.
* Write endpoints: ``X-Public-Key``, ``X-Timestamp`` (Unix seconds) and
  ``X-Signature`` = base64(HMAC-SHA256(secret, "{ts}.{METHOD}.{path}.{bodyHash}")),
  where bodyHash is the SHA-256 hex digest of the exact body bytes (empty string
  when there is no body).
* Place order: ``POST /v1/pm/events/{eventId}/markets/{marketId}/orders``.
* Cancel: ``DELETE /v1/pm/orders/{orderId}``.
* Balances: ``GET /v1/wallet/assets``. Portfolio: ``GET /v1/pm/portfolio``.
  Orders: ``GET /v1/pm/orders``, ``GET /v1/pm/orders/{orderId}``.

Credentials come only from the environment (``BAYSE_PUBLIC_KEY``,
``BAYSE_SECRET_KEY``) and are redacted from every error message and repr.
Nothing here is called unless the live gate has passed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

BASE_URL = "https://relay.bayse.markets"
PUBLIC_KEY_ENV = "BAYSE_PUBLIC_KEY"
SECRET_KEY_ENV = "BAYSE_SECRET_KEY"

_SECRET_RE = re.compile(r"\b[ps]k_(?:live|test)?_?[A-Za-z0-9]{6,}")


class BayseTradingError(RuntimeError):
    """Authenticated Bayse request failed (message is secret-redacted)."""


def redact_secrets(text: str, *secrets: str | None) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "[REDACTED]")
    return _SECRET_RE.sub("[REDACTED]", text)


@dataclass(frozen=True)
class BayseCredentials:
    public_key: str
    secret_key: str

    def __repr__(self) -> str:
        return "BayseCredentials(public_key=[REDACTED], secret_key=[REDACTED])"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> BayseCredentials | None:
        env = os.environ if env is None else env
        pk = (env.get(PUBLIC_KEY_ENV) or "").strip()
        sk = (env.get(SECRET_KEY_ENV) or "").strip()
        if not pk or not sk:
            return None
        return cls(pk, sk)


def body_hash(body: bytes | str) -> str:
    data = body.encode() if isinstance(body, str) else body
    return hashlib.sha256(data).hexdigest()


def signing_payload(timestamp: int, method: str, path: str, body: bytes | str) -> str:
    digest = body_hash(body) if body else ""
    return f"{timestamp}.{method.upper()}.{path}.{digest}"


def sign(secret_key: str, payload: str) -> str:
    mac = hmac.new(secret_key.encode(), payload.encode(), hashlib.sha256).digest()
    return base64.b64encode(mac).decode()


def write_headers(
    creds: BayseCredentials, method: str, path: str, body: bytes | str, timestamp: int
) -> dict[str, str]:
    payload = signing_payload(timestamp, method, path, body)
    headers = {
        "X-Public-Key": creds.public_key,
        "X-Timestamp": str(timestamp),
        "X-Signature": sign(creds.secret_key, payload),
    }
    if body:
        headers["Content-Type"] = "application/json"
    return headers


def build_limit_buy(
    outcome_id: str,
    amount_ngn: Decimal | int,
    price: Decimal,
    *,
    time_in_force: str = "GTD",
    expires_at: str | None = None,
) -> dict[str, Any]:
    """NGN LIMIT BUY body. ``amount`` is the NGN amount to spend."""
    if not (Decimal("0.01") <= price <= Decimal("0.99")):
        raise ValueError("limit price must be between 0.01 and 0.99")
    amount = Decimal(amount_ngn)
    body: dict[str, Any] = {
        "side": "BUY",
        "outcomeId": outcome_id,
        "amount": int(amount) if amount == int(amount) else float(amount),
        "type": "LIMIT",
        "price": float(price),
        "currency": "NGN",
        "timeInForce": time_in_force,
    }
    if time_in_force == "GTD":
        if not expires_at:
            raise ValueError("GTD orders require expiresAt")
        body["expiresAt"] = expires_at
    return body


def encode_body(body: Mapping[str, Any]) -> bytes:
    return json.dumps(body, separators=(",", ":")).encode()


class BayseTradingClient:
    def __init__(
        self,
        creds: BayseCredentials,
        base_url: str = BASE_URL,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        timeout_s: float = 10.0,
    ) -> None:
        self._creds = creds
        self.base_url = base_url.rstrip("/")
        self._clock = clock
        self._client = httpx.Client(timeout=timeout_s, transport=transport)

    def __repr__(self) -> str:
        return "BayseTradingClient(creds=[REDACTED])"

    def close(self) -> None:
        self._client.close()

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._creds.public_key, self._creds.secret_key)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        params: Mapping[str, Any] | None = None,
        write: bool = False,
    ) -> Any:
        if write:
            headers = write_headers(self._creds, method, path, body or b"", int(self._clock()))
        else:
            headers = {"X-Public-Key": self._creds.public_key}
        try:
            resp = self._client.request(
                method, self.base_url + path, headers=headers, content=body, params=params
            )
        except httpx.HTTPError as exc:
            raise BayseTradingError(
                self._redact(f"{method} {path} failed: {type(exc).__name__}: {exc}")
            ) from None
        if resp.status_code >= 400:
            raise BayseTradingError(
                self._redact(f"{method} {path} HTTP {resp.status_code}: {resp.text[:300]}")
            )
        try:
            return resp.json() if resp.content else {}
        except ValueError:
            raise BayseTradingError(f"{method} {path}: response was not JSON") from None

    # Reads ---------------------------------------------------------------

    def get_assets(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/v1/wallet/assets")
        assets = data.get("assets") if isinstance(data, dict) else data
        return [a for a in (assets or []) if isinstance(a, dict)]

    def balances(self) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for a in self.get_assets():
            sym = str(a.get("symbol", "")).upper()
            if sym:
                out[sym] = out.get(sym, Decimal(0)) + Decimal(str(a.get("availableBalance", 0)))
        return out

    def get_portfolio(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/v1/pm/portfolio")
        rows = data.get("outcomeBalances") if isinstance(data, dict) else data
        return [r for r in (rows or []) if isinstance(r, dict)]

    def list_orders(self, status: str | None = None, **filters: Any) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"page": 1, "size": 50, **filters}
        if status:
            params["status"] = status
        data = self._request("GET", "/v1/pm/orders", params=params)
        rows = data.get("orders") if isinstance(data, dict) else data
        return [r for r in (rows or []) if isinstance(r, dict)]

    def list_ngn_orders(self, max_pages: int = 3) -> list[dict[str, Any]]:
        """NGN orders. Bayse defaults GET /v1/pm/orders to USD, so currency is explicit."""
        rows: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            data = self._request(
                "GET", "/v1/pm/orders", params={"currency": "NGN", "page": page, "size": 50}
            )
            batch = data.get("orders") if isinstance(data, dict) else data
            rows += [r for r in (batch or []) if isinstance(r, dict)]
            pag = data.get("pagination") if isinstance(data, dict) else None
            last = int(pag.get("lastPage") or 1) if isinstance(pag, dict) else 1
            if page >= last:
                break
        return rows

    def get_order(self, order_id: str) -> dict[str, Any]:
        data = self._request("GET", f"/v1/pm/orders/{order_id}")
        return unwrap_order(data)

    # Writes --------------------------------------------------------------

    def place_limit_buy(
        self, event_id: str, market_id: str, body: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = f"/v1/pm/events/{event_id}/markets/{market_id}/orders"
        data = self._request("POST", path, body=encode_body(body), write=True)
        return dict(data) if isinstance(data, dict) else {}

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        data = self._request("DELETE", f"/v1/pm/orders/{order_id}", write=True)
        return dict(data) if isinstance(data, dict) else {}


def unwrap_order(resp: Any) -> dict[str, Any]:
    """Return the order object from any Bayse order response shape."""
    if not isinstance(resp, dict):
        return {}
    for key in ("order", "data", "result"):
        inner = resp.get(key)
        if isinstance(inner, dict):
            nested = inner.get("order")
            return dict(nested) if isinstance(nested, dict) else dict(inner)
    return dict(resp)


def extract_order_id(resp: Any) -> str | None:
    """Find the order id in id / orderId / order_id, nested or flat."""
    order = unwrap_order(resp)
    for source in (order, resp if isinstance(resp, dict) else {}):
        for key in ("id", "orderId", "order_id"):
            value = source.get(key)
            if isinstance(value, str | int) and str(value).strip():
                return str(value).strip()
    return None


def filled_shares_of(order: Mapping[str, Any]) -> Decimal:
    """Filled shares: Bayse list/get orders report filledSize (quantity on some shapes)."""
    for key in ("filledSize", "quantity", "filledQuantity"):
        value = order.get(key)
        if value not in (None, ""):
            try:
                shares = Decimal(str(value))
            except Exception:
                continue
            if shares > 0:
                return shares
    return Decimal(0)


# --- One-time email/password sign-in that mints an API key ------------------

LOGIN_PATH = "/v1/user/login"
CREATE_API_KEY_PATH = "/v1/user/me/api-keys"

SOCIAL_LOGIN_HINT = (
    "Check your email and password. If you signed up on Bayse with Google or Apple, "
    'set a password first using "Forgot Password" in the Bayse app, then try again.'
)


def _unwrap_payload(data: Any) -> Mapping[str, Any]:
    if isinstance(data, Mapping) and isinstance(data.get("data"), Mapping):
        return data["data"]  # type: ignore[no-any-return]
    if isinstance(data, Mapping):
        return data
    return {}


def provision_api_keys_via_login(
    email: str,
    password: str,
    *,
    key_name: str | None = None,
    base_url: str = BASE_URL,
    transport: httpx.BaseTransport | None = None,
    timeout_s: float = 15.0,
) -> BayseCredentials:
    """Log in once with email/password and mint a fresh Bayse API key pair.

    The password and session token are used only for these two requests and are
    never stored or logged. Errors never include the email, password or token.
    """
    base = base_url.rstrip("/")
    json_headers = {"Content-Type": "application/json"}
    with httpx.Client(timeout=timeout_s, transport=transport) as client:
        try:
            login = client.post(
                base + LOGIN_PATH,
                headers=json_headers,
                content=encode_body({"email": email, "password": password}),
            )
        except httpx.HTTPError as exc:
            raise BayseTradingError(
                f"Could not reach Bayse to sign in ({type(exc).__name__}). Please try again."
            ) from None
        if login.status_code == 429:
            raise BayseTradingError(
                "Bayse allows 1 sign-in per 2 minutes for each email. "
                "Please wait 2 minutes and try again."
            )
        if login.status_code in (400, 401, 403, 404, 422):
            raise BayseTradingError("Bayse sign-in failed. " + SOCIAL_LOGIN_HINT)
        if login.status_code >= 400:
            raise BayseTradingError(
                f"Bayse sign-in is unavailable right now (HTTP {login.status_code}). "
                "Please try again later."
            )
        try:
            payload = _unwrap_payload(login.json())
        except ValueError:
            raise BayseTradingError("Bayse sign-in returned an unexpected response.") from None
        token = str(payload.get("token") or "")
        device_id = str(payload.get("deviceId") or "")
        if not token or not device_id:
            raise BayseTradingError("Bayse sign-in did not return a session. " + SOCIAL_LOGIN_HINT)

        name = key_name or time.strftime("Kairos Bot %Y%m%d-%H%M%S", time.gmtime())
        try:
            created = client.post(
                base + CREATE_API_KEY_PATH,
                headers={
                    **json_headers,
                    "x-auth-token": token,
                    "x-device-id": device_id,
                },
                content=encode_body({"name": name}),
            )
        except httpx.HTTPError as exc:
            raise BayseTradingError(
                f"Could not reach Bayse to create your API key ({type(exc).__name__}). "
                "Please try again."
            ) from None
        token = ""
        if created.status_code == 429:
            raise BayseTradingError(
                "Bayse is limiting requests right now. Please wait 2 minutes and try again."
            )
        if created.status_code >= 400:
            raise BayseTradingError(
                f"Bayse could not create an API key for your account "
                f"(HTTP {created.status_code}). You can use 'Paste API Keys' instead."
            )
        try:
            key = _unwrap_payload(created.json())
        except ValueError:
            raise BayseTradingError("Bayse returned an unexpected API key response.") from None
        public_key = str(key.get("publicKey") or "")
        secret_key = str(key.get("secretKey") or "")
        if not public_key or not secret_key:
            raise BayseTradingError(
                "Bayse did not return a complete API key pair. "
                "You can use 'Paste API Keys' instead."
            )
        return BayseCredentials(public_key, secret_key)
