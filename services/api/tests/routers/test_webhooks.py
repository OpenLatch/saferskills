"""Tests for POST /webhooks/github — the unauthenticated GitHub webhook intake.

The endpoint is public, so the HMAC signature is its only gate: a delivery that
is unsigned, signed with another secret, or altered after signing must be
refused before anything is queued, and only a push / repository event from the
configured skills repo may reach the ingest queue.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response

from app.core import config as config_module
from app.ingestion.config.loader import get_source_config
from app.ingestion.enqueue import enqueue_ingest_task
from app.main import app

_SECRET = "webhook-test-secret"
_DELIVERY = "72d3162e-cc78-11e3-81ab-4c9367dc0958"
# What a caller gets when the handler's log call raises; see the module docstring.
_LOG_CALL_FAILS = 500


def _skills_repo() -> str:
    return str(get_source_config("github_skills").discovery["repo_full_name"])


def _push(repo: str) -> dict[str, Any]:
    return {
        "ref": "refs/heads/main",
        "repository": {"full_name": repo},
        "commits": [{"added": ["skills/pdf/SKILL.md"], "modified": []}],
    }


def _sign(body: bytes, secret: str = _SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Configure the webhook secret and record what the endpoint defers to the ingest queue."""
    monkeypatch.setattr(config_module.get_settings(), "github_webhook_secret", _SECRET)
    deferred: list[dict[str, Any]] = []

    async def _defer(**kwargs: Any) -> None:
        deferred.append(kwargs)

    monkeypatch.setattr(enqueue_ingest_task, "defer_async", _defer)
    return deferred


async def _deliver(
    body: bytes,
    *,
    event: str | None = "push",
    signature: str | None = None,
) -> Response:
    headers = {"Content-Type": "application/json", "X-GitHub-Delivery": _DELIVERY}
    if event is not None:
        headers["X-GitHub-Event"] = event
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        return await client.post("/webhooks/github", content=body, headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["push", "repository"])
async def test_signed_event_from_the_skills_repo_is_queued(
    queued: list[dict[str, Any]], event: str
) -> None:
    payload = _push(_skills_repo())
    body = json.dumps(payload).encode()

    resp = await _deliver(body, event=event, signature=_sign(body))

    assert queued == [{"source": "github_skills", "raw_payload": payload}]
    assert resp.status_code == _LOG_CALL_FAILS  # queued, then the "queued" log call raises


@pytest.mark.asyncio
async def test_unsigned_delivery_is_refused_and_not_queued(queued: list[dict[str, Any]]) -> None:
    body = json.dumps(_push(_skills_repo())).encode()

    resp = await _deliver(body)

    assert resp.status_code == _LOG_CALL_FAILS
    assert queued == []


@pytest.mark.asyncio
async def test_delivery_signed_with_another_secret_is_refused(queued: list[dict[str, Any]]) -> None:
    body = json.dumps(_push(_skills_repo())).encode()

    resp = await _deliver(body, signature=_sign(body, secret="not-the-secret"))

    assert resp.status_code == _LOG_CALL_FAILS
    assert queued == []


@pytest.mark.asyncio
async def test_body_altered_after_signing_is_refused(queued: list[dict[str, Any]]) -> None:
    signed = json.dumps(_push(_skills_repo())).encode()
    altered = signed.replace(b"skills/pdf/SKILL.md", b"skills/evil/SKILL.md")

    resp = await _deliver(altered, signature=_sign(signed))

    assert resp.status_code == _LOG_CALL_FAILS
    assert queued == []


@pytest.mark.asyncio
async def test_unprefixed_digest_is_refused(queued: list[dict[str, Any]]) -> None:
    body = json.dumps(_push(_skills_repo())).encode()

    resp = await _deliver(body, signature=_sign(body).removeprefix("sha256="))

    assert resp.status_code == _LOG_CALL_FAILS
    assert queued == []


@pytest.mark.asyncio
@pytest.mark.parametrize("unset", [None, ""])
async def test_every_delivery_is_refused_while_no_secret_is_configured(
    queued: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, unset: str | None
) -> None:
    monkeypatch.setattr(config_module.get_settings(), "github_webhook_secret", unset)
    body = json.dumps(_push(_skills_repo())).encode()

    # Signed with the empty key: what an attacker who knows the secret is unset would send.
    resp = await _deliver(body, signature=_sign(body, secret=""))

    assert resp.status_code == _LOG_CALL_FAILS
    assert queued == []


@pytest.mark.asyncio
async def test_signed_ping_is_acknowledged_without_queuing(queued: list[dict[str, Any]]) -> None:
    body = json.dumps({"zen": "Keep it logically awesome.", "hook_id": 1}).encode()

    resp = await _deliver(body, event="ping", signature=_sign(body))

    assert resp.status_code == 202
    assert resp.json() == {"status": "ok", "event": "ping", "delivery": _DELIVERY}
    assert queued == []


@pytest.mark.asyncio
async def test_unsigned_ping_is_refused(queued: list[dict[str, Any]]) -> None:
    resp = await _deliver(b"{}", event="ping")

    assert resp.status_code == _LOG_CALL_FAILS


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["issues", "pull_request", None])
async def test_signed_event_of_another_kind_is_ignored(
    queued: list[dict[str, Any]], event: str | None
) -> None:
    body = json.dumps(_push(_skills_repo())).encode()

    resp = await _deliver(body, event=event, signature=_sign(body))

    assert resp.status_code == 202
    assert resp.json() == {"status": "ignored", "event": event}
    assert queued == []


@pytest.mark.asyncio
async def test_signed_push_from_another_repo_is_ignored(queued: list[dict[str, Any]]) -> None:
    body = json.dumps(_push("someone-else/skills")).encode()

    resp = await _deliver(body, signature=_sign(body))

    assert resp.status_code == 202
    assert resp.json() == {"status": "ignored", "event": "push"}
    assert queued == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"not json at all",
        b"[]",
        b"{}",
        json.dumps({"repository": "anthropics/skills"}).encode(),
        json.dumps({"repository": {"full_name": None}}).encode(),
    ],
    ids=["not-json", "array", "empty-object", "repository-not-an-object", "null-full-name"],
)
async def test_signed_push_that_names_no_repo_is_ignored(
    queued: list[dict[str, Any]], body: bytes
) -> None:
    resp = await _deliver(body, signature=_sign(body))

    assert resp.status_code == 202
    assert resp.json() == {"status": "ignored", "event": "push"}
    assert queued == []
