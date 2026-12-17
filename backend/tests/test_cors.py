"""Cross-origin policy on the IPC surface (ADR-014).

This is the gap that broke the browser path during M1 validation: the page is served from
one origin (Vite, or Tauri's custom protocol) and the backend sits on an ephemeral loopback
port, so the ticket exchange is a cross-origin request with a preflight. Each kind of
caller gets a different answer, and each answer is pinned here.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from maximus.agent.runtime import TurnRuntime
from maximus.config import ServerConfig, load_config
from maximus.server.app import create_app
from maximus.server.bus import EventBus
from tests.conftest import FakeProvider

TOKEN = "0" * 64  # test-only constant; real tokens come from secrets.token_hex(32)
DEV_ORIGIN = "http://127.0.0.1:5180"
STRANGER = "http://evil.example"

PREFLIGHT = {
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "authorization",
}


def build_client(*, allowed_origins: tuple[str, ...] = (DEV_ORIGIN,)) -> TestClient:
    provider = FakeProvider([])
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(provider, bus, health_interval_s=0.05)
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        allowed_origins=allowed_origins,
    )
    return TestClient(app)


# --------------------------------------------------------------------- admitted origin


def test_preflight_from_an_admitted_origin_is_answered():
    client = build_client()
    with client:
        res = client.options("/api/session", headers={"Origin": DEV_ORIGIN, **PREFLIGHT})
    assert res.status_code == 204
    assert res.headers["access-control-allow-origin"] == DEV_ORIGIN
    assert "POST" in res.headers["access-control-allow-methods"]
    assert "Authorization" in res.headers["access-control-allow-headers"]
    # A wildcard would let any page on the machine trade a guessed token for a ticket.
    assert res.headers["access-control-allow-origin"] != "*"
    assert "access-control-allow-credentials" not in res.headers


def test_the_ticket_exchange_itself_carries_the_grant():
    client = build_client()
    with client:
        res = client.post(
            "/api/session", headers={"Origin": DEV_ORIGIN, "Authorization": f"Bearer {TOKEN}"}
        )
    assert res.status_code == 200
    assert res.headers["access-control-allow-origin"] == DEV_ORIGIN
    assert len(res.json()["ticket"]) >= 24


def test_an_admitted_origin_can_also_read_a_rejection():
    # A 401 the browser cannot read looks exactly like a dead backend. The grant has to
    # cover failures, or the UI can only ever report "Failed to fetch".
    client = build_client()
    with client:
        res = client.post(
            "/api/session", headers={"Origin": DEV_ORIGIN, "Authorization": "Bearer wrong-token"}
        )
    assert res.status_code == 401
    assert res.headers["access-control-allow-origin"] == DEV_ORIGIN


def test_the_status_route_is_admitted_too():
    client = build_client()
    with client:
        res = client.get("/api/status", headers={"Origin": DEV_ORIGIN})
    assert res.status_code == 200
    assert res.headers["access-control-allow-origin"] == DEV_ORIGIN


def test_the_upload_route_is_preflighted_and_decorated_too():
    """ADR-066 added a third route the page fetches, and this allowlist is per route.

    A path left out here answers the preflight with a 405 and no grant, which reaches the page as
    "Failed to fetch" — the same sentence a dead backend produces. Measured in the real window on
    2026-10-20, where an attached file silently never arrived; nothing in this file or in
    test_attachments.py could see it, because a TestClient sends no Origin and preflights nothing.
    """
    client = build_client()
    with client:
        preflight = client.options("/api/attachments", headers={"Origin": DEV_ORIGIN, **PREFLIGHT})
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == DEV_ORIGIN
        # The upload sends a JSON body, so `Content-Type` has to survive the preflight as well as
        # the Authorization header does.
        assert "Content-Type" in preflight.headers["access-control-allow-headers"]
        # This build has no attachment store, so the answer is a 503 — and the browser still has to
        # be able to read it, or the composer's chip can only report a mystery.
        refused = client.post(
            "/api/attachments",
            headers={"Origin": DEV_ORIGIN, "Authorization": f"Bearer {TOKEN}"},
            json={"name": "a.txt", "data": "aGk="},
        )
        assert refused.status_code == 503
        assert refused.headers["access-control-allow-origin"] == DEV_ORIGIN


def test_an_unlisted_origin_cannot_upload_either():
    client = build_client()
    with client:
        res = client.post(
            "/api/attachments",
            headers={"Origin": STRANGER, "Authorization": f"Bearer {TOKEN}"},
            json={"name": "a.txt", "data": "aGk="},
        )
    assert res.status_code == 403
    assert res.json()["error"] == "origin_not_allowed"


def test_other_paths_are_not_decorated():
    # The allowlist is per route, not a blanket grant: only what the UI fetches is exposed.
    client = build_client()
    with client:
        res = client.get("/api/some-future-route", headers={"Origin": DEV_ORIGIN})
    assert res.status_code == 404
    assert "access-control-allow-origin" not in res.headers


# ------------------------------------------------------------------- stranger origin


def test_an_unlisted_origin_is_refused_by_name():
    client = build_client()
    with client:
        res = client.post(
            "/api/session", headers={"Origin": STRANGER, "Authorization": f"Bearer {TOKEN}"}
        )
    assert res.status_code == 403
    body = res.json()
    assert body["error"] == "origin_not_allowed"
    assert body["origin"] == STRANGER
    assert "--allow-origin" in body["hint"]
    assert "access-control-allow-origin" not in res.headers


def test_a_preflight_from_an_unlisted_origin_is_refused_as_well():
    client = build_client()
    with client:
        res = client.options("/api/session", headers={"Origin": STRANGER, **PREFLIGHT})
    assert res.status_code == 403
    assert "access-control-allow-origin" not in res.headers


def test_an_empty_allowlist_leaves_no_browser_in():
    client = build_client(allowed_origins=())
    with client:
        assert client.get("/api/status", headers={"Origin": DEV_ORIGIN}).status_code == 403
        assert (
            client.post(
                "/api/session", headers={"Origin": DEV_ORIGIN, "Authorization": f"Bearer {TOKEN}"}
            ).status_code
            == 403
        )


# -------------------------------------------------------------------- native client


def test_a_native_client_needs_no_allowance():
    """The Tauri shell, scripts/smoke.mjs and this suite send no Origin at all."""
    client = build_client(allowed_origins=())
    with client:
        res = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"})
    assert res.status_code == 200
    assert "access-control-allow-origin" not in res.headers


def test_the_websocket_gate_is_the_ticket_not_cors():
    client = build_client()
    with (
        client, pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/ws?ticket=not-a-real-ticket", headers={"Origin": STRANGER}),
    ):
        pass


# ------------------------------------------------------------------------ config


def test_a_wildcard_origin_is_rejected():
    with pytest.raises(ValidationError):
        ServerConfig(allowed_origins=("*",))
    with pytest.raises(ValidationError):
        ServerConfig(allowed_origins=("http://*",))


def test_a_bare_host_is_not_an_origin():
    with pytest.raises(ValidationError):
        ServerConfig(allowed_origins=("127.0.0.1:5180",))


def test_the_packaged_tauri_origins_are_allowed_without_being_asked():
    assert "http://tauri.localhost" in ServerConfig().allowed_origins


def test_the_environment_replaces_the_allowlist(tmp_path):
    config = load_config(
        env={"MAXIMUS_DATA_DIR": str(tmp_path), "MAXIMUS_ALLOWED_ORIGINS": f"{DEV_ORIGIN},,"}
    )
    assert config.server.allowed_origins == (DEV_ORIGIN,)


def test_a_command_line_host_override_still_hits_the_loopback_guard():
    """Regression: the CLI assigns these fields *after* load_config validated the file.

    Without validate_assignment, `--host 0.0.0.0` walked straight around the guard.
    """
    config = ServerConfig()
    with pytest.raises(ValidationError):
        config.bind_host = "0.0.0.0"
