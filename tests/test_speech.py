from __future__ import annotations

import gzip
import json
import struct

from remote_console.speech import (
    encode_audio_request,
    encode_full_request,
    parse_response,
    response_text,
)


def test_doubao_full_request_matches_reference_protocol() -> None:
    frame = encode_full_request(
        1,
        {
            "audio": {
                "format": "pcm",
                "rate": 16_000,
                "bits": 16,
                "channel": 1,
            },
            "request": {"model_name": "bigmodel"},
        },
    )
    assert list(frame[:4]) == [0x11, 0x11, 0x11, 0x00]
    assert struct.unpack_from(">i", frame, 4)[0] == 1
    size = struct.unpack_from(">I", frame, 8)[0]
    payload = json.loads(gzip.decompress(frame[12 : 12 + size]))
    assert payload["audio"]["rate"] == 16_000


def test_last_audio_packet_uses_negative_sequence() -> None:
    frame = encode_audio_request(7, b"\x01\x02", True)
    assert list(frame[:4]) == [0x11, 0x23, 0x11, 0x00]
    assert struct.unpack_from(">i", frame, 4)[0] == -7


def test_parse_final_server_response() -> None:
    payload = json.dumps(
        {"result": {"text": "测试语音转写"}, "audio_info": {"duration": 1200}},
        ensure_ascii=False,
    ).encode("utf-8")
    frame = (
        bytes([0x11, 0x93, 0x10, 0x00])
        + struct.pack(">i", 2)
        + struct.pack(">I", len(payload))
        + payload
    )
    response = parse_response(frame)
    assert response["is_last"] is True
    assert response["sequence"] == 2
    assert response_text(response["payload"]) == "测试语音转写"
