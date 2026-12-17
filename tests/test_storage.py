from __future__ import annotations

import json
from pathlib import Path

from remote_console.storage import EventStore


def event(seq: int, text: str) -> dict:
    return {"seq": seq, "type": "output_append", "ts": "now", "data": {"text": text}}


def test_append_read_and_delete(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    for seq in (1, 2, 3):
        store.append("conversation-1", event(seq, str(seq)))
    events, more = store.read_events("conversation-1", after_seq=1, limit=1)
    assert [e["seq"] for e in events] == [2]
    assert more is True
    store.delete("conversation-1")
    assert store.read_events("conversation-1")[0] == []


def test_repair_discards_only_partial_tail(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    store.append("conversation-1", event(1, "one"))
    store.append("conversation-1", event(2, "two"))
    path = store.path("conversation-1")
    with path.open("ab") as handle:
        handle.write(b'{"seq":3,"type":"output_append"')
    assert store.repair("conversation-1") == 2
    events, _ = store.read_events("conversation-1")
    assert [e["seq"] for e in events] == [1, 2]
    with path.open("r", encoding="utf-8") as handle:
        assert all(json.loads(line)["seq"] in (1, 2) for line in handle)

