from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from remote_console.config import Settings
from remote_console.db import Database
from remote_console.manager import ConversationManager
from remote_console.security import hash_password
from remote_console.storage import EventStore


pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows ConPTY integration test"
)


@pytest.mark.asyncio
async def test_real_powershell_keeps_state_and_accepts_follow_up(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        static_dir=tmp_path / "static",
        default_cwd=tmp_path,
    )
    db = Database(settings.database_path)
    db.set_owner("owner", hash_password("x" * 20))
    user_id = int(db.get_user_by_username("owner")["id"])  # type: ignore[index]
    manager = ConversationManager(
        settings, db, EventStore(settings.conversations_dir)
    )
    await manager.start()
    conversation = await manager.create_conversation(
        user_id, "ConPTY integration", str(tmp_path)
    )
    conversation_id = conversation["id"]
    try:
        await manager.send_input(
            conversation_id, user_id, "state-1", "$rc_value = 40"
        )
        await manager.send_input(
            conversation_id, user_id, "state-2", "Write-Output ('RCX_' + ($rc_value + 2))"
        )
        deadline = time.monotonic() + 12
        output = ""
        while time.monotonic() < deadline:
            events, _ = await manager.history(
                conversation_id, user_id, 0, 500
            )
            output = "".join(
                event.get("data", {}).get("text", "")
                for event in events
                if event["type"] == "output_append"
            )
            if "RCX_42" in output:
                break
            await asyncio.sleep(0.1)
        assert "RCX_42" in output
        assert "Write-Output ('RCX_'" not in output

        await manager.send_input(
            conversation_id, user_id, "cd-windows", r"Set-Location C:\Windows"
        )
        deadline = time.monotonic() + 8
        prompt_cwds: list[str] = []
        while time.monotonic() < deadline:
            events, _ = await manager.history(
                conversation_id, user_id, 0, 500
            )
            prompt_cwds = [
                str(event["data"].get("cwd", ""))
                for event in events
                if event["type"] == "prompt"
            ]
            if prompt_cwds and prompt_cwds[-1].lower() == r"c:\windows":
                break
            await asyncio.sleep(0.1)
        assert prompt_cwds and prompt_cwds[-1].lower() == r"c:\windows"

        await manager.send_input(conversation_id, user_id, "sleep", "Start-Sleep 20")
        await asyncio.sleep(0.4)
        await manager.interrupt(conversation_id, user_id)
        await asyncio.sleep(0.3)
        await manager.send_input(
            conversation_id, user_id, "after-interrupt", "Write-Output 'AFTER_CTRL_C'"
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            events, _ = await manager.history(
                conversation_id, user_id, 0, 500
            )
            output = "".join(
                event.get("data", {}).get("text", "")
                for event in events
                if event["type"] == "output_append"
            )
            if "AFTER_CTRL_C" in output:
                break
            await asyncio.sleep(0.1)
        assert "AFTER_CTRL_C" in output
    finally:
        await manager.close(conversation_id, user_id)
        await manager.shutdown()
        db.close()

