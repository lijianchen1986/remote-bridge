from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import struct
import uuid
from typing import Any

from fastapi import WebSocket
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

PROTOCOL_VERSION = 0b0001
CLIENT_FULL_REQUEST = 0b0001
CLIENT_AUDIO_ONLY_REQUEST = 0b0010
SERVER_FULL_RESPONSE = 0b1001
SERVER_ERROR_RESPONSE = 0b1111
POS_SEQUENCE = 0b0001
NEG_WITH_SEQUENCE = 0b0011
JSON_SERIALIZATION = 0b0001
GZIP_COMPRESSION = 0b0001


def _header(message_type: int, message_flags: int) -> bytes:
    return bytes(
        [
            (PROTOCOL_VERSION << 4) | 1,
            (message_type << 4) | message_flags,
            (JSON_SERIALIZATION << 4) | GZIP_COMPRESSION,
            0,
        ]
    )


def encode_full_request(sequence: int, payload: dict[str, Any]) -> bytes:
    compressed = gzip.compress(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )
    return (
        _header(CLIENT_FULL_REQUEST, POS_SEQUENCE)
        + struct.pack(">i", sequence)
        + struct.pack(">I", len(compressed))
        + compressed
    )


def encode_audio_request(
    sequence: int, audio: bytes, is_last: bool
) -> bytes:
    compressed = gzip.compress(audio)
    return (
        _header(
            CLIENT_AUDIO_ONLY_REQUEST,
            NEG_WITH_SEQUENCE if is_last else POS_SEQUENCE,
        )
        + struct.pack(">i", -sequence if is_last else sequence)
        + struct.pack(">I", len(compressed))
        + compressed
    )


def parse_response(message: bytes) -> dict[str, Any]:
    if len(message) < 4:
        raise ValueError("Doubao returned a truncated response")
    header_size = (message[0] & 0x0F) * 4
    message_type = message[1] >> 4
    flags = message[1] & 0x0F
    serialization = message[2] >> 4
    compression = message[2] & 0x0F
    offset = header_size
    response: dict[str, Any] = {
        "code": 0,
        "event": 0,
        "is_last": bool(flags & 0b0010),
        "sequence": 0,
        "payload": None,
    }
    if flags & 0b0001:
        response["sequence"] = struct.unpack_from(">i", message, offset)[0]
        offset += 4
    if flags & 0b0100:
        response["event"] = struct.unpack_from(">i", message, offset)[0]
        offset += 4
    if message_type == SERVER_ERROR_RESPONSE:
        response["code"] = struct.unpack_from(">i", message, offset)[0]
        offset += 4
    if message_type in {SERVER_FULL_RESPONSE, SERVER_ERROR_RESPONSE}:
        payload_size = struct.unpack_from(">I", message, offset)[0]
        offset += 4
        payload = message[offset : offset + payload_size]
        if len(payload) != payload_size:
            raise ValueError("Doubao returned an incomplete payload")
        if payload:
            decoded = gzip.decompress(payload) if compression == GZIP_COMPRESSION else payload
            if serialization == JSON_SERIALIZATION:
                response["payload"] = json.loads(decoded.decode("utf-8"))
    return response


def response_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    result = payload.get("result")
    if isinstance(result, list):
        return "".join(
            str(item.get("text", "")).strip()
            for item in result
            if isinstance(item, dict) and item.get("text")
        )
    if isinstance(result, dict):
        return str(result.get("text", "")).strip()
    return ""


class DoubaoSpeechService:
    """Server-side bridge to Doubao one-sentence streaming ASR.

    The browser only sends PCM16 audio to this host. The API key is used for
    the outbound upstream connection and is never included in client frames.
    """

    def __init__(
        self,
        api_key: str | None,
        *,
        resource_id: str = "volc.seedasr.sauc.duration",
        websocket_url: str = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream",
        max_seconds: int = 60,
        upstream_connect: Any = None,
    ) -> None:
        self.api_key = (api_key or "").strip() or None
        self.resource_id = resource_id
        self.websocket_url = websocket_url
        self.max_seconds = max(1, max_seconds)
        self._connect = upstream_connect or connect

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def update_api_key(self, api_key: str | None) -> None:
        self.api_key = (api_key or "").strip() or None

    async def handle(self, client: WebSocket) -> None:
        if not self.api_key:
            await self._send(client, {"type": "error", "message": "语音识别尚未配置"})
            with contextlib.suppress(Exception):
                await client.close(code=1008)
            return
        proxy = _DoubaoSession(self, client)
        await proxy.run()

    @staticmethod
    async def _send(client: WebSocket, frame: dict[str, Any]) -> None:
        with contextlib.suppress(RuntimeError, WebSocketDisconnectError):
            await client.send_json(frame)


class WebSocketDisconnectError(Exception):
    """Internal marker; actual disconnect exceptions are also suppressed by callers."""


class _DoubaoSession:
    def __init__(self, service: DoubaoSpeechService, client: WebSocket) -> None:
        self.service = service
        self.client = client
        self.sequence = 1
        self.ready = False
        self.stopping = False
        self.cancelled = False
        self.completed = False
        self.pending_audio: list[bytes] = []
        self.latest_text = ""
        self.upstream: Any = None
        self.send_lock = asyncio.Lock()

    async def run(self) -> None:
        headers = {
            "X-Api-Key": self.service.api_key or "",
            "X-Api-Resource-Id": self.service.resource_id,
            "X-Api-Request-Id": str(uuid.uuid4()),
        }
        try:
            async with asyncio.timeout(120):
                async with self.service._connect(
                    self.service.websocket_url,
                    additional_headers=headers,
                    open_timeout=15,
                    max_size=None,
                    compression=None,
                ) as upstream:
                    self.upstream = upstream
                    await self._send_upstream(
                        encode_full_request(
                            self.sequence,
                            {
                                "audio": {
                                    "format": "pcm",
                                    "codec": "raw",
                                    "rate": 16_000,
                                    "bits": 16,
                                    "channel": 1,
                                },
                                "request": {
                                    "model_name": "bigmodel",
                                    "enable_itn": True,
                                    "enable_punc": True,
                                    "enable_ddc": True,
                                    "show_utterances": False,
                                },
                            },
                        )
                    )
                    self.sequence += 1
                    browser_task = asyncio.create_task(self._browser_loop())
                    upstream_task = asyncio.create_task(self._upstream_loop())
                    done, pending = await asyncio.wait(
                        {browser_task, upstream_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                    for task in done:
                        with contextlib.suppress(asyncio.CancelledError):
                            task.result()
        except TimeoutError:
            await self._send_client({"type": "error", "message": "语音识别超时"})
        except ConnectionClosed:
            if not self.completed:
                await self._send_client({"type": "error", "message": "语音识别连接中断"})
        except Exception:
            if not self.completed:
                await self._send_client({"type": "error", "message": "语音识别服务暂时不可用"})
        finally:
            if not self.cancelled:
                with contextlib.suppress(Exception):
                    await self.client.close(code=1000 if self.completed else 1011)

    async def _send_upstream(self, data: bytes) -> None:
        async with self.send_lock:
            await self.upstream.send(data)

    async def _send_client(self, frame: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            await self.client.send_json(frame)

    async def _browser_loop(self) -> None:
        while not self.completed:
            message = await self.client.receive()
            if message.get("type") == "websocket.disconnect":
                self.cancel()
                return
            if message.get("bytes") is not None:
                audio = bytes(message["bytes"])
                if audio and not self.stopping and not self.completed:
                    self.pending_audio.append(audio)
                    if self.ready:
                        await self._flush_audio(False)
                continue
            text = message.get("text")
            if not text:
                continue
            try:
                command = json.loads(text)
            except json.JSONDecodeError:
                continue
            kind = command.get("type")
            if kind == "stop":
                if not self.stopping and not self.completed:
                    self.stopping = True
                    await self._flush_audio(True)
            elif kind == "cancel":
                self.cancel()
                return

    def cancel(self) -> None:
        self.cancelled = True
        self.completed = True
        if self.upstream is not None:
            with contextlib.suppress(Exception):
                asyncio.create_task(self.upstream.close())

    async def _flush_audio(self, finalize: bool) -> None:
        if not self.ready or self.upstream is None or self.completed:
            return
        if finalize:
            remaining = self.pending_audio[:]
            self.pending_audio.clear()
            if not remaining:
                await self._send_upstream(
                    encode_audio_request(self.sequence, b"", True)
                )
                return
            for index, audio in enumerate(remaining):
                is_last = index == len(remaining) - 1
                await self._send_upstream(
                    encode_audio_request(self.sequence, audio, is_last)
                )
                if not is_last:
                    self.sequence += 1
            return
        while len(self.pending_audio) > 1:
            audio = self.pending_audio.pop(0)
            await self._send_upstream(
                encode_audio_request(self.sequence, audio, False)
            )
            self.sequence += 1

    async def _upstream_loop(self) -> None:
        assert self.upstream is not None
        timeout = 15.0
        while True:
            try:
                raw = await asyncio.wait_for(self.upstream.recv(), timeout=timeout)
            except TimeoutError:
                raise TimeoutError from None
            if not isinstance(raw, bytes):
                continue
            response = parse_response(raw)
            if response["code"] != 0:
                raise RuntimeError("Doubao speech recognition failed")
            text = response_text(response["payload"])
            if text:
                self.latest_text = text
            if not self.ready:
                self.ready = True
                timeout = 35.0
                await self._send_client({"type": "ready"})
                await self._flush_audio(self.stopping)
            if response["is_last"]:
                final_text = (text or self.latest_text).strip()
                if not final_text:
                    await self._send_client(
                        {"type": "error", "message": "没有识别到内容，请重新说一次"}
                    )
                    self.completed = True
                    return
                self.completed = True
                await self._send_client({"type": "final", "text": final_text})
                return


def speech_session_config(service: DoubaoSpeechService) -> dict[str, Any]:
    return {
        "provider": "doubao",
        "configured": service.configured,
        "websocket_url": "/api/speech/ws",
        "format": "pcm",
        "sample_rate": 16_000,
        "max_seconds": service.max_seconds,
    }
