"""Shared outbound HTTP clients.

One long-lived ``httpx.AsyncClient`` is used per upstream provider so the
process does not pay TLS/connection setup on every webhook. Clients are created
by the FastAPI lifespan and closed on shutdown; ``get_*`` lazily creates one if a
caller runs outside the lifespan (for example a unit test or a script).

Tests can inject a fake with ``set_meta_client`` / ``set_paystack_client`` /
``set_n8n_client``.
"""
from __future__ import annotations

import httpx

CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 15.0
WRITE_TIMEOUT = 10.0
POOL_TIMEOUT = 5.0

DEFAULT_TIMEOUT = httpx.Timeout(
    connect=CONNECT_TIMEOUT,
    read=READ_TIMEOUT,
    write=WRITE_TIMEOUT,
    pool=POOL_TIMEOUT,
)
# Media upload/download and document sending legitimately take longer.
MEDIA_TIMEOUT = httpx.Timeout(connect=5.0, read=120.0, write=60.0, pool=5.0)
# n8n is a best-effort mirror; it must never hold up the customer flow.
N8N_TIMEOUT = httpx.Timeout(5.0, connect=5.0)

LIMITS = httpx.Limits(
    max_connections=50,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)

_meta_client: httpx.AsyncClient | None = None
_paystack_client: httpx.AsyncClient | None = None
_n8n_client: httpx.AsyncClient | None = None


def _build_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=DEFAULT_TIMEOUT,
        limits=LIMITS,
        follow_redirects=True,
    )


def get_meta_client() -> httpx.AsyncClient:
    global _meta_client
    if _meta_client is None:
        _meta_client = _build_client()
    return _meta_client


def get_paystack_client() -> httpx.AsyncClient:
    global _paystack_client
    if _paystack_client is None:
        _paystack_client = _build_client()
    return _paystack_client


def get_n8n_client() -> httpx.AsyncClient:
    global _n8n_client
    if _n8n_client is None:
        _n8n_client = _build_client()
    return _n8n_client


class _SharedClientContext:
    """Async context manager that yields a shared client without closing it.

    Lets call sites keep the familiar ``async with ... as client`` shape while
    reusing the process-wide connection pool.
    """

    def __init__(self, getter):
        self._getter = getter

    async def __aenter__(self):
        return self._getter()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def meta_client() -> _SharedClientContext:
    return _SharedClientContext(get_meta_client)


def paystack_client() -> _SharedClientContext:
    return _SharedClientContext(get_paystack_client)


def n8n_client() -> _SharedClientContext:
    return _SharedClientContext(get_n8n_client)


def set_meta_client(client) -> None:
    global _meta_client
    _meta_client = client


def set_paystack_client(client) -> None:
    global _paystack_client
    _paystack_client = client


def set_n8n_client(client) -> None:
    global _n8n_client
    _n8n_client = client


async def start_shared_clients() -> None:
    """Create the three shared clients once during application startup."""
    get_meta_client()
    get_paystack_client()
    get_n8n_client()


async def close_shared_clients() -> None:
    """Close every shared client and reset the module state."""
    global _meta_client, _paystack_client, _n8n_client
    clients = (_meta_client, _paystack_client, _n8n_client)
    _meta_client = _paystack_client = _n8n_client = None
    for client in clients:
        if client is None:
            continue
        try:
            await client.aclose()
        except Exception:  # pragma: no cover - shutdown must never fail hard
            pass
