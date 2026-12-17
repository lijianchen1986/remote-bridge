"""End-to-end smoke test for a running service behind the public HTTPS tunnel.

Run with:
    uv run python scripts/e2e_cpolar.py --base-url https://your-tunnel.example

The owner credentials are read from .local/credentials.json by default.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path

import httpx
import websockets


class Smoke:
    def __init__(self, base_url: str, username: str, password: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.cookie = ""
        self.http = httpx.AsyncClient(base_url=self.base_url, timeout=20)
        self.conversation_id: str | None = None
        self.events: list[dict] = []

    async def login(self) -> None:
        response = await self.http.post(
            "/api/auth/login",
            json={
                "username": self.username,
                "password": self.password,
            },
        )
        assert response.status_code == 200, f"login failed: {response.status_code} {response.text}"
        set_cookie = response.headers.get("set-cookie", "")
        self.cookie = set_cookie.split(";", 1)[0]
        assert self.cookie.startswith("rc_session="), "session cookie missing"
        print("PASS  public HTTPS username/password login")

    async def create_conversation(self) -> None:
        response = await self.http.post(
            "/api/conversations",
            headers={"X-RC-CSRF": "1"},
            json={"title": "Cpolar 公网自测", "cwd": str(Path.cwd())},
        )
        assert response.status_code == 201, f"create failed: {response.status_code} {response.text}"
        self.conversation_id = response.json()["conversation"]["id"]
        print(f"PASS  create persistent conversation ({self.conversation_id[:8]}…)")

    async def socket(self, after_seq: int | None = None):
        assert self.conversation_id
        ws_url = (
            self.base_url.replace("https://", "wss://", 1)
            + f"/ws/conversations/{self.conversation_id}"
            + f"?after_seq={after_seq if after_seq is not None else self.last_seq()}"
        )
        return await websockets.connect(
            ws_url,
            additional_headers={"Origin": self.base_url, "Cookie": self.cookie},
            open_timeout=15,
            ping_interval=20,
            max_size=8 * 1024 * 1024,
        )

    def last_seq(self) -> int:
        return max((int(event["seq"]) for event in self.events), default=0)

    def record(self, frame: dict) -> None:
        if frame.get("type") == "event":
            event = frame["event"]
            if all(existing["seq"] != event["seq"] for existing in self.events):
                self.events.append(event)

    async def wait_for_text(self, ws, needle: str, timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=deadline - time.monotonic()))
            self.record(frame)
            text = frame.get("event", {}).get("data", {}).get("text", "")
            if needle in text:
                return
            if frame.get("type") == "error":
                raise AssertionError(f"server error: {frame}")
        raise AssertionError(f"timed out waiting for output: {needle}")

    async def send(self, ws, text: str) -> None:
        await ws.send(
            json.dumps(
                {
                    "type": "input",
                    "client_message_id": str(uuid.uuid4()),
                    "text": text,
                }
            )
        )

    async def run_conversation_checks(self) -> None:
        async with await self.socket(0) as ws:
            hello = json.loads(await ws.recv())
            assert hello["type"] == "hello", hello
            print("PASS  WSS handshake through Cpolar")
            await self.send(ws, "$rc_e2e_value = 40")
            await self.send(ws, "Write-Output ('RC_E2E_' + ($rc_e2e_value + 2))")
            await self.wait_for_text(ws, "RC_E2E_42")
            print("PASS  persistent PowerShell state + streamed output")

            await self.send(ws, "Start-Sleep 20")
            await asyncio.sleep(0.5)
            await ws.send(json.dumps({"type": "interrupt"}))
            await asyncio.sleep(0.5)
            await self.send(ws, "Write-Output 'AFTER_CPOLAR_INTERRUPT'")
            await self.wait_for_text(ws, "AFTER_CPOLAR_INTERRUPT")
            print("PASS  interrupt foreground program and keep conversation")

            await self.send(ws, "Start-Sleep 1; Write-Output 'OUTPUT_WHILE_DISCONNECTED'")
        # The WebSocket is deliberately closed; the command process stays alive.
        await asyncio.sleep(2.0)
        response = await self.http.get(
            f"/api/conversations/{self.conversation_id}/events?after_seq=0"
        )
        assert response.status_code == 200, response.text
        history = response.json()["events"]
        self.events = history.copy()
        combined = "".join(
            str(event.get("data", {}).get("text", ""))
            for event in history
            if event["type"] in {"output_append", "output_replace"}
        )
        assert "OUTPUT_WHILE_DISCONNECTED" in combined, combined[-1000:]
        print("PASS  command and output continue while browser is disconnected")

        async with await self.socket(self.last_seq()) as ws:
            hello = json.loads(await ws.recv())
            assert hello["status"] == "running"
            await self.send(ws, "Write-Output ('RESUMED_' + ($rc_e2e_value + 2))")
            await self.wait_for_text(ws, "RESUMED_42")
            print("PASS  reconnect by sequence without losing process state")
            await ws.send(json.dumps({"type": "close"}))
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                self.record(frame)
                if frame.get("type") == "event" and frame["event"]["type"] == "closed":
                    break

        row = await self.http.get(f"/api/conversations/{self.conversation_id}")
        conversation = row.json()["conversation"]
        assert conversation["status"] == "closed", conversation
        assert conversation["close_reason"] == "user_closed", conversation
        print("PASS  explicit close ends conversation and closes WSS")

    async def clean(self) -> None:
        if self.conversation_id:
            response = await self.http.delete(
                f"/api/conversations/{self.conversation_id}",
                headers={"X-RC-CSRF": "1"},
            )
            if response.status_code in {200, 404}:
                print("PASS  delete closed conversation")
        if self.cookie:
            response = await self.http.post(
                "/api/auth/logout", headers={"X-RC-CSRF": "1"}
            )
            if response.status_code == 200:
                print("PASS  logout revokes test browser session")
        await self.http.aclose()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--username", default=os.getenv("RC_TEST_USERNAME", "owner"))
    parser.add_argument("--password", default=os.getenv("RC_TEST_PASSWORD"))
    args = parser.parse_args()
    if not args.password:
        parser.error("provide --password or set RC_TEST_PASSWORD")
    smoke = Smoke(args.base_url, args.username, args.password)
    try:
        await smoke.login()
        await smoke.create_conversation()
        await smoke.run_conversation_checks()
        return 0
    finally:
        await smoke.clean()


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        print(f"FAIL  {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
