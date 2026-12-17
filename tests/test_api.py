from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from remote_console.main import create_app

from .conftest import FakeTerminal, make_settings, seed_owner


CSRF = {"X-RC-CSRF": "1"}
ORIGIN = {"Origin": "http://testserver"}


def login(client: TestClient, username: str, password: str):
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return response


@pytest.fixture
def app_client(tmp_path):
    created: list[FakeTerminal] = []

    def factory(argv, cwd, cols, rows):
        terminal = FakeTerminal()
        created.append(terminal)
        return terminal

    settings = make_settings(tmp_path, terminal_factory=factory)
    credentials = seed_owner(settings)
    app = create_app(settings, terminal_factory=factory)
    with TestClient(app) as client:
        yield client, credentials, created


def receive_until(
    websocket: Any,
    predicate,
    limit: int = 50,
) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for _ in range(limit):
        frame = websocket.receive_json()
        frames.append(frame)
        if predicate(frame):
            return frames
    raise AssertionError(f"condition not met; frames={frames}")


def receive_terminal_bytes(
    websocket: Any, needle: bytes, limit: int = 50
) -> bytes:
    received = b""
    for _ in range(limit):
        frame = websocket.receive()
        if frame["type"] == "websocket.close":
            raise AssertionError("terminal closed before expected output arrived")
        payload = frame.get("bytes")
        if payload:
            received += payload
        if needle in received:
            return received
    raise AssertionError(f"{needle!r} not received; got {received!r}")


def test_auth_is_required_and_login_is_rate_limited(tmp_path) -> None:
    settings = make_settings(tmp_path)
    username, password = seed_owner(settings)
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/conversations").status_code == 401
        bad = client.post(
            "/api/auth/login",
            json={"username": username, "password": "wrong-password"},
        )
        assert bad.status_code == 401
        response = login(client, username, password)
        cookie = response.headers["set-cookie"].lower()
        assert "max-age=34560000" in cookie
        assert "httponly" in cookie
        assert "samesite=lax" in cookie
        assert client.get("/api/auth/me").status_code == 200
        assert "max-age=34560000" in client.get("/api/auth/me").headers["set-cookie"].lower()
        no_csrf = client.post("/api/conversations", json={})
        assert no_csrf.status_code == 403


def test_credential_change_invalidates_every_old_session(tmp_path) -> None:
    settings = make_settings(tmp_path)
    username, password = seed_owner(settings)
    app = create_app(settings)
    with TestClient(app) as client:
        response = login(client, username, password)
        old_token = response.cookies[settings.cookie_name]
        assert client.get("/api/auth/me").status_code == 200

        wrong = client.post(
            "/api/auth/update-credentials",
            headers=CSRF,
            json={
                "current_password": "definitely-wrong",
                "new_password": "a-new-long-password",
            },
        )
        assert wrong.status_code == 400
        assert client.get("/api/auth/me").status_code == 200

        changed = client.post(
            "/api/auth/update-credentials",
            headers=CSRF,
            json={
                "current_password": password,
                "username": "new-owner",
                "new_password": "a-new-long-password",
            },
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["relogin_required"] is True
        assert client.get("/api/auth/me").status_code == 401

        # Even replaying the original opaque token cannot revive the session.
        client.cookies.set(settings.cookie_name, old_token)
        assert client.get("/api/auth/me").status_code == 401
        client.cookies.clear()
        assert (
            client.post(
                "/api/auth/login",
                json={"username": username, "password": password},
            ).status_code
            == 401
        )
        login(client, "new-owner", "a-new-long-password")
        assert client.get("/api/auth/me").json()["user"]["username"] == "new-owner"
        assert client.get("/api/auth/sessions").status_code == 404


def test_persistent_conversation_and_reconnect(app_client) -> None:
    client, (username, password), terminals = app_client
    login(client, username, password)
    created = client.post("/api/conversations", json={}, headers=CSRF)
    assert created.status_code == 201, created.text
    conversation = created.json()["conversation"]
    conversation_id = conversation["id"]

    with client.websocket_connect(
        f"/ws/conversations/{conversation_id}?after_seq=0", headers=ORIGIN
    ) as websocket:
        hello = websocket.receive_json()
        assert hello["type"] == "hello"
        websocket.send_json(
            {"type": "input", "client_message_id": "m1", "text": "one"}
        )
        frames = receive_until(
            websocket,
            lambda frame: frame.get("type") == "event"
            and frame["event"]["type"] == "output_append"
            and "RESULT:one" in frame["event"].get("data", {}).get("text", ""),
        )
        assert "RESULT:one" in frames[-1]["event"]["data"]["text"]
        if not any(frame.get("type") == "ack" for frame in frames):
            receive_until(websocket, lambda frame: frame.get("type") == "ack")
        # Same client message id is idempotent.
        websocket.send_json(
            {"type": "input", "client_message_id": "m1", "text": "one"}
        )
        duplicate_ack = receive_until(
            websocket, lambda frame: frame.get("type") == "ack"
        )[-1]
        user_event = next(
            frame["event"]
            for frame in frames
            if frame.get("type") == "event"
            and frame["event"]["type"] == "user_message"
        )
        assert duplicate_ack["seq"] == user_event["seq"]
        assert len(terminals[0].writes) == 1

    # Leaving the WebSocket did not close the command process.
    assert terminals[0].is_alive()
    history = client.get(
        f"/api/conversations/{conversation_id}/events?after_seq=0"
    ).json()
    last_seq = history["next_after_seq"]
    with client.websocket_connect(
        f"/ws/conversations/{conversation_id}?after_seq={last_seq}", headers=ORIGIN
    ) as websocket:
        assert websocket.receive_json()["type"] == "hello"
        websocket.send_json(
            {"type": "input", "client_message_id": "m2", "text": "two"}
        )
        frames = receive_until(
            websocket,
            lambda frame: frame.get("type") == "event"
            and frame["event"]["type"] == "output_append"
            and "RESULT:two" in frame["event"].get("data", {}).get("text", ""),
        )
        assert "RESULT:two" in frames[-1]["event"]["data"]["text"]
        websocket.send_json({"type": "close"})
        close_frames = receive_until(
            websocket,
            lambda frame: (
                frame.get("type") == "ack" and frame.get("action") == "close"
            )
            or frame.get("type") == "error",
        )
        assert any(
            frame.get("type") == "ack" and frame.get("action") == "close"
            for frame in close_frames
        ), close_frames

    assert not terminals[0].is_alive()
    closed = client.get(f"/api/conversations/{conversation_id}").json()["conversation"]
    assert closed["status"] == "closed"
    assert closed["close_reason"] == "user_closed"
    assert client.delete(f"/api/conversations/{conversation_id}", headers=CSRF).status_code == 200


def test_interactive_program_receives_follow_up_input(app_client) -> None:
    client, (username, password), terminals = app_client
    login(client, username, password)
    conversation_id = client.post(
        "/api/conversations", json={}, headers=CSRF
    ).json()["conversation"]["id"]
    with client.websocket_connect(
        f"/ws/conversations/{conversation_id}", headers=ORIGIN
    ) as websocket:
        assert websocket.receive_json()["type"] == "hello"
        websocket.send_json(
            {"type": "input", "client_message_id": "ask", "text": "ask"}
        )
        first = receive_until(
            websocket,
            lambda frame: frame.get("type") == "event"
            and "Your name?" in frame["event"].get("data", {}).get("text", ""),
        )
        assert terminals[0].waiting_for_answer is True
        websocket.send_json(
            {"type": "input", "client_message_id": "answer", "text": "Ada"}
        )
        frames = receive_until(
            websocket,
            lambda frame: frame.get("type") == "event"
            and "ANSWER:Ada" in frame["event"].get("data", {}).get("text", ""),
        )
        assert frames
        websocket.send_json({"type": "interrupt"})
        receive_until(
            websocket,
            lambda frame: frame.get("type") == "ack"
            and frame.get("action") == "interrupt",
        )
        assert terminals[0].writes[-1] == "\x03"
        websocket.send_json({"type": "close"})


def test_terminal_mode_streams_raw_pty_bytes_and_resizes(app_client) -> None:
    client, (username, password), terminals = app_client
    login(client, username, password)
    created = client.post(
        "/api/conversations",
        json={"mode": "terminal", "title": "TUI test"},
        headers=CSRF,
    )
    assert created.status_code == 201, created.text
    conversation = created.json()["conversation"]
    assert conversation["mode"] == "terminal"
    conversation_id = conversation["id"]
    with client.websocket_connect(
        f"/ws/terminal/{conversation_id}?cols=88&rows=26", headers=ORIGIN
    ) as websocket:
        ready = websocket.receive_json()
        assert ready == {
            "type": "ready",
            "status": "running",
            "cols": 88,
            "rows": 26,
        }
        websocket.send_json({"type": "input", "data": "hello\r"})
        raw = b""
        for _ in range(20):
            frame = websocket.receive()
            if frame["type"] == "websocket.send" and frame.get("bytes") is not None:
                raw += frame["bytes"]
            if b"RESULT:hello" in raw:
                break
        assert b"RESULT:hello" in raw
        assert (88, 26) in terminals[0].resizes
        websocket.send_json({"type": "close"})
        # Closing the conversation is still handled by the shared REST API.
    closed = client.post(
        f"/api/conversations/{conversation_id}/close", headers=CSRF
    )
    assert closed.status_code == 200
    assert not terminals[0].is_alive()


def test_multiple_devices_share_terminal_and_coordinate_size(app_client) -> None:
    client, (username, password), terminals = app_client
    login(client, username, password)
    created = client.post(
        "/api/conversations",
        json={"mode": "terminal", "title": "Shared terminal"},
        headers=CSRF,
    )
    assert created.status_code == 201, created.text
    conversation_id = created.json()["conversation"]["id"]

    with client.websocket_connect(
        f"/ws/terminal/{conversation_id}?cols=100&rows=30", headers=ORIGIN
    ) as desktop:
        assert desktop.receive_json() == {
            "type": "ready",
            "status": "running",
            "cols": 100,
            "rows": 30,
        }
        desktop.send_json({"type": "input", "data": "desktop-first\r"})
        receive_terminal_bytes(desktop, b"RESULT:desktop-first")

        with client.websocket_connect(
            f"/ws/terminal/{conversation_id}?cols=42&rows=16", headers=ORIGIN
        ) as phone:
            # A late client receives everything already drawn, followed by
            # live output from both devices.
            assert phone.receive_json() == {
                "type": "ready",
                "status": "running",
                "cols": 42,
                "rows": 16,
            }
            snapshot = phone.receive()
            assert snapshot["type"] == "websocket.send"
            assert b"RESULT:desktop-first" in snapshot.get("bytes", b"")
            assert phone.receive_json() == {"type": "replay_complete"}
            assert desktop.receive_json() == {
                "type": "geometry",
                "cols": 42,
                "rows": 16,
            }
            assert (42, 16) in terminals[0].resizes

            phone.send_json({"type": "input", "data": "from-phone\r"})
            receive_terminal_bytes(phone, b"RESULT:from-phone")
            receive_terminal_bytes(desktop, b"RESULT:from-phone")

            desktop.send_json({"type": "input", "data": "from-desktop\r"})
            receive_terminal_bytes(desktop, b"RESULT:from-desktop")
            receive_terminal_bytes(phone, b"RESULT:from-desktop")

            phone.send_json({"type": "resize", "cols": 38, "rows": 14})
            expected_small = {"type": "geometry", "cols": 38, "rows": 14}
            assert phone.receive_json() == expected_small
            assert desktop.receive_json() == expected_small
            assert terminals[0].resizes[-1] == (38, 14)

        # Once the smaller device leaves, the remaining device automatically
        # gets its own larger geometry back.
        assert desktop.receive_json() == {
            "type": "geometry",
            "cols": 100,
            "rows": 30,
        }
        assert terminals[0].resizes[-1] == (100, 30)

    assert client.post(
        f"/api/conversations/{conversation_id}/close", headers=CSRF
    ).status_code == 200


def test_terminal_reconnect_ignores_tiny_viewport_shift(app_client) -> None:
    client, (username, password), terminals = app_client
    login(client, username, password)
    conversation_id = client.post(
        "/api/conversations",
        json={"mode": "terminal", "title": "Stable reconnect"},
        headers=CSRF,
    ).json()["conversation"]["id"]

    with client.websocket_connect(
        f"/ws/terminal/{conversation_id}?cols=100&rows=30", headers=ORIGIN
    ) as websocket:
        assert websocket.receive_json()["rows"] == 30
    resize_count = len(terminals[0].resizes)

    # A mobile refresh can briefly measure a viewport two rows shorter before
    # browser chrome settles. Keep the live PTY untouched in that case.
    with client.websocket_connect(
        f"/ws/terminal/{conversation_id}?cols=100&rows=28", headers=ORIGIN
    ) as websocket:
        ready = websocket.receive_json()
        assert ready["cols"] == 100
        assert ready["rows"] == 30
        assert len(terminals[0].resizes) == resize_count

    assert client.post(
        f"/api/conversations/{conversation_id}/close", headers=CSRF
    ).status_code == 200


def test_stopped_terminal_can_restart_with_fresh_process_in_same_workspace(
    app_client,
) -> None:
    client, (username, password), terminals = app_client
    login(client, username, password)
    created = client.post(
        "/api/conversations",
        json={"mode": "terminal", "title": "Bound directory"},
        headers=CSRF,
    )
    conversation = created.json()["conversation"]
    conversation_id = conversation["id"]
    cwd = conversation["cwd"]
    assert client.post(
        f"/api/conversations/{conversation_id}/close", headers=CSRF
    ).status_code == 200
    assert not terminals[0].is_alive()

    restarted = client.post(
        f"/api/conversations/{conversation_id}/start", headers=CSRF
    )
    assert restarted.status_code == 200, restarted.text
    row = restarted.json()["conversation"]
    assert row["id"] == conversation_id
    assert row["status"] == "running"
    assert row["cwd"] == cwd
    assert len(terminals) == 2
    assert terminals[1].is_alive()

    assert client.post(
        f"/api/conversations/{conversation_id}/close", headers=CSRF
    ).status_code == 200
    assert not terminals[1].is_alive()


def test_service_shutdown_closes_running_history(tmp_path) -> None:
    terminals: list[FakeTerminal] = []

    def factory(argv, cwd, cols, rows):
        terminal = FakeTerminal()
        terminals.append(terminal)
        return terminal

    settings = make_settings(tmp_path, terminal_factory=factory)
    credentials = seed_owner(settings)
    app = create_app(settings, terminal_factory=factory)
    with TestClient(app) as client:
        response = login(client, *credentials)
        persistent_token = response.cookies[settings.cookie_name]
        conversation_id = client.post(
            "/api/conversations", json={}, headers=CSRF
        ).json()["conversation"]["id"]
    assert not terminals[0].is_alive()
    app2 = create_app(settings, terminal_factory=factory)
    with TestClient(app2) as client:
        client.cookies.set(settings.cookie_name, persistent_token)
        assert client.get("/api/auth/me").status_code == 200
        row = client.get(f"/api/conversations/{conversation_id}").json()["conversation"]
        assert row["status"] == "closed"
        assert row["close_reason"] == "server_stopped"
        events = client.get(
            f"/api/conversations/{conversation_id}/events"
        ).json()["events"]
        assert events[-1]["type"] == "closed"

