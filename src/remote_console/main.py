from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.websockets import WebSocketDisconnect

from .config import Settings
from .db import Database, utc_now
from .filesystem import list_directories
from .manager import (
    ConversationError,
    ConversationManager,
    SessionClosedError,
)
from .security import (
    LoginRateLimiter,
    hash_password,
    new_session_token,
    token_digest,
    verify_password,
)
from .speech import DoubaoSpeechService, speech_session_config
from .storage import EventStore
from .terminal import TerminalFactory

logger = logging.getLogger(__name__)


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


class CredentialsUpdateBody(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    username: str | None = Field(default=None, max_length=80)
    new_password: str | None = Field(default=None, max_length=256)


class SpeechConfigBody(BaseModel):
    api_key: str = Field(default="", max_length=1000)


class ConversationCreateBody(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    cwd: str | None = Field(default=None, max_length=1000)
    mode: Literal["chat", "terminal"] = "chat"


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), geolocation=(), microphone=(self)"
        )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "font-src 'self'; "
            "connect-src 'self' ws: wss:; "
            "manifest-src 'self'; "
            "worker-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        if request.url.path.startswith("/api/") or request.url.path.startswith("/ws/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def _public_origin(headers: Any, settings: Settings) -> str | None:
    if settings.allowed_origins:
        origin = headers.get("origin", "").rstrip("/")
        if origin in settings.allowed_origins:
            return origin
    origin = headers.get("origin")
    if not origin:
        return None
    parsed = urlsplit(origin)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        return None
    expected_hosts = set()
    if headers.get("host"):
        expected_hosts.add(headers["host"].lower())
    if settings.trust_proxy and headers.get("x-forwarded-host"):
        expected_hosts.update(
            value.strip().lower()
            for value in headers["x-forwarded-host"].split(",")
            if value.strip()
        )
    return origin.rstrip("/") if parsed.netloc.lower() in expected_hosts else None


def _is_secure_request(request: Request, settings: Settings) -> bool:
    if settings.cookie_secure:
        return True
    if settings.trust_proxy:
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        return proto == "https"
    return request.url.scheme == "https"


def _client_address(request: Request, settings: Settings) -> str:
    if settings.trust_proxy and request.headers.get("x-forwarded-for"):
        return request.headers["x-forwarded-for"].split(",")[0].strip()[:80]
    return (request.client.host if request.client else "")[:80]


def create_app(
    settings: Settings | None = None,
    terminal_factory: TerminalFactory | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.conversations_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.database_path)
    store = EventStore(settings.conversations_dir)
    manager = ConversationManager(settings, db, store, terminal_factory)
    speech = DoubaoSpeechService(
        db.get_setting("doubao_api_key") or settings.doubao_api_key,
        resource_id=settings.doubao_resource_id,
        websocket_url=settings.doubao_asr_ws_url,
        max_seconds=settings.speech_max_seconds,
    )
    limiter = LoginRateLimiter(
        settings.login_max_failures, settings.login_lock_seconds
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await manager.start()
        yield
        await manager.shutdown()
        db.close()

    app = FastAPI(
        title="Remote Console",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.db = db
    app.state.store = store
    app.state.manager = manager
    app.state.speech = speech
    app.state.limiter = limiter
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(ConversationError)
    async def conversation_error_handler(
        request: Request, exc: ConversationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    def set_auth_cookie(response: Response, request: Request, token: str) -> None:
        response.set_cookie(
            key=settings.cookie_name,
            value=token,
            max_age=settings.cookie_max_age_seconds,
            httponly=True,
            secure=_is_secure_request(request, settings),
            samesite="lax",
            path="/",
        )

    def current_auth(request: Request, response: Response) -> dict[str, Any]:
        token = request.cookies.get(settings.cookie_name)
        auth = db.get_session(token_digest(token)) if token else None
        if not auth:
            raise HTTPException(status_code=401, detail="请先登录")
        # The server session never expires from inactivity. Reissuing the
        # browser cookie on authenticated HTTP activity keeps its Max-Age
        # rolling for as long as the account credentials stay unchanged.
        set_auth_cookie(response, request, token)  # type: ignore[arg-type]
        return auth

    def csrf_auth(request: Request, response: Response) -> dict[str, Any]:
        auth = current_auth(request, response)
        if request.headers.get("x-rc-csrf") != "1":
            raise HTTPException(status_code=403, detail="缺少来源确认")
        if request.headers.get("origin") and not _public_origin(
            request.headers, settings
        ):
            raise HTTPException(status_code=403, detail="来源不被允许")
        return auth

    def serialize_conversation(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "cwd": row["cwd"],
            "mode": row.get("mode", "chat"),
            "status": row["status"],
            "close_reason": row["close_reason"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "last_seq": row["last_seq"],
        }

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "configured": db.has_owner(),
            "platform": "windows",
        }

    @app.post("/api/auth/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        key = f"{_client_address(request, settings)}|{body.username.strip().lower()}"
        retry = limiter.retry_after(key)
        if retry > 0:
            raise HTTPException(
                status_code=429,
                detail=f"登录尝试过多，请在 {retry} 秒后重试",
                headers={"Retry-After": str(retry)},
            )
        user = db.get_user_by_username(body.username.strip())
        if not user or not verify_password(user["password_hash"], body.password):
            limiter.record_failure(key)
            raise HTTPException(status_code=401, detail="用户名或密码不正确")
        limiter.reset(key)
        token = new_session_token()
        session_id = db.create_session(
            token_digest(token),
            int(user["id"]),
            int(user["credential_version"]),
            request.headers.get("user-agent", "")[:300],
            _client_address(request, settings),
        )
        set_auth_cookie(response, request, token)
        return {"user": {"id": user["id"], "username": user["username"]}, "session_id": session_id}

    @app.get("/api/auth/me")
    async def me(auth: dict[str, Any] = Depends(current_auth)) -> dict[str, Any]:
        return {
            "user": {"id": auth["user_id"], "username": auth["username"]},
            "session_id": auth["id"],
        }

    @app.post("/api/auth/logout")
    async def logout(
        response: Response,
        request: Request,
        auth: dict[str, Any] = Depends(csrf_auth),
    ) -> dict[str, Any]:
        token = request.cookies.get(settings.cookie_name)
        if token:
            db.revoke_session(token_digest(token))
        response.delete_cookie(settings.cookie_name, path="/")
        return {"ok": True}

    @app.post("/api/auth/update-credentials")
    async def update_credentials(
        body: CredentialsUpdateBody,
        request: Request,
        response: Response,
        auth: dict[str, Any] = Depends(csrf_auth),
    ) -> dict[str, Any]:
        key = f"credentials|{_client_address(request, settings)}|{int(auth['user_id'])}"
        retry = limiter.retry_after(key)
        if retry > 0:
            raise HTTPException(
                status_code=429,
                detail=f"密码验证失败次数过多，请在 {retry} 秒后重试",
                headers={"Retry-After": str(retry)},
            )
        user = db.get_user_by_id(int(auth["user_id"]))
        if not user or not verify_password(user["password_hash"], body.current_password):
            limiter.record_failure(key)
            raise HTTPException(status_code=400, detail="当前密码不正确")
        limiter.reset(key)
        new_username = (
            body.username.strip() if body.username is not None else str(user["username"])
        )
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", new_username):
            raise HTTPException(
                status_code=400,
                detail="用户名需要 3–32 位，只能包含字母、数字、点、下划线和连字符",
            )
        new_password = body.new_password
        if new_password is not None and len(new_password) < 12:
            raise HTTPException(status_code=400, detail="新密码至少需要 12 个字符")
        if new_username == user["username"] and new_password is None:
            raise HTTPException(status_code=400, detail="请填写新的用户名或新密码")
        password_hash = (
            hash_password(new_password)
            if new_password is not None
            else str(user["password_hash"])
        )
        try:
            db.update_credentials(int(user["id"]), new_username, password_hash)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="该用户名已经被使用") from exc
        response.delete_cookie(settings.cookie_name, path="/")
        return {
            "ok": True,
            "username": new_username,
            "relogin_required": True,
        }

    @app.get("/api/conversations")
    async def list_conversations(
        auth: dict[str, Any] = Depends(current_auth),
    ) -> dict[str, Any]:
        rows = db.list_conversations(int(auth["user_id"]))
        return {"conversations": [serialize_conversation(row) for row in rows]}

    @app.post("/api/conversations", status_code=201)
    async def create_conversation(
        body: ConversationCreateBody,
        auth: dict[str, Any] = Depends(csrf_auth),
    ) -> dict[str, Any]:
        row = await manager.create_conversation(
            int(auth["user_id"]), body.title, body.cwd, body.mode
        )
        return {"conversation": serialize_conversation(row)}

    @app.get("/api/conversations/{conversation_id}")
    async def get_conversation(
        conversation_id: str,
        auth: dict[str, Any] = Depends(current_auth),
    ) -> dict[str, Any]:
        row = db.get_conversation(conversation_id, int(auth["user_id"]))
        if not row:
            raise HTTPException(status_code=404, detail="对话不存在")
        return {"conversation": serialize_conversation(row)}

    @app.get("/api/conversations/{conversation_id}/events")
    async def conversation_events(
        conversation_id: str,
        after_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=2000, ge=1, le=5000),
        auth: dict[str, Any] = Depends(current_auth),
    ) -> dict[str, Any]:
        events, has_more = await manager.history(
            conversation_id, int(auth["user_id"]), after_seq, limit
        )
        row = db.get_conversation(conversation_id, int(auth["user_id"]))
        return {
            "conversation": serialize_conversation(row) if row else None,
            "events": events,
            "has_more": has_more,
            "next_after_seq": int(events[-1]["seq"]) if events else after_seq,
        }

    @app.post("/api/conversations/{conversation_id}/interrupt")
    async def interrupt_conversation(
        conversation_id: str,
        auth: dict[str, Any] = Depends(csrf_auth),
    ) -> dict[str, Any]:
        await manager.interrupt(conversation_id, int(auth["user_id"]))
        return {"ok": True}

    @app.post("/api/conversations/{conversation_id}/close")
    async def close_conversation(
        conversation_id: str,
        auth: dict[str, Any] = Depends(csrf_auth),
    ) -> dict[str, Any]:
        await manager.close(conversation_id, int(auth["user_id"]))
        return {"ok": True}

    @app.post("/api/conversations/{conversation_id}/start")
    async def start_conversation(
        conversation_id: str,
        auth: dict[str, Any] = Depends(csrf_auth),
    ) -> dict[str, Any]:
        row = await manager.start_conversation(
            conversation_id, int(auth["user_id"])
        )
        return {"conversation": serialize_conversation(row)}

    @app.delete("/api/conversations/{conversation_id}")
    async def delete_conversation(
        conversation_id: str,
        auth: dict[str, Any] = Depends(csrf_auth),
    ) -> dict[str, Any]:
        row = db.get_conversation(conversation_id, int(auth["user_id"]))
        if not row:
            raise HTTPException(status_code=404, detail="对话不存在")
        if row["status"] == "running":
            raise HTTPException(status_code=409, detail="请先关闭对话")
        if not db.delete_conversation(conversation_id, int(auth["user_id"])):
            raise HTTPException(status_code=409, detail="无法删除对话")
        store.delete(conversation_id)
        manager.forget_terminal(conversation_id)
        return {"ok": True}

    @app.get("/api/speech/status")
    async def speech_status(
        auth: dict[str, Any] = Depends(current_auth),
    ) -> dict[str, Any]:
        return speech_session_config(speech)

    @app.get("/api/filesystem/directories")
    async def filesystem_directories(
        path: str | None = Query(default=None, max_length=2000),
        auth: dict[str, Any] = Depends(current_auth),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                list_directories, path, settings.default_cwd
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/speech/config")
    async def speech_config(
        body: SpeechConfigBody,
        auth: dict[str, Any] = Depends(csrf_auth),
    ) -> dict[str, Any]:
        api_key = body.api_key.strip()
        db.set_setting("doubao_api_key", api_key)
        speech.update_api_key(api_key)
        return speech_session_config(speech)

    @app.websocket("/api/speech/ws")
    async def speech_socket(websocket: WebSocket) -> None:
        token = websocket.cookies.get(settings.cookie_name)
        auth = db.get_session(token_digest(token)) if token else None
        if not auth:
            await websocket.close(code=4401)
            return
        if not _public_origin(websocket.headers, settings):
            await websocket.close(code=4403)
            return
        await websocket.accept()
        await speech.handle(websocket)

    @app.websocket("/ws/conversations/{conversation_id}")
    async def conversation_socket(websocket: WebSocket, conversation_id: str) -> None:
        token = websocket.cookies.get(settings.cookie_name)
        auth = db.get_session(token_digest(token)) if token else None
        if not auth:
            await websocket.close(code=4401)
            return
        if not _public_origin(websocket.headers, settings):
            await websocket.close(code=4403)
            return
        row = db.get_conversation(conversation_id, int(auth["user_id"]))
        if not row:
            await websocket.close(code=4404)
            return
        if row.get("mode", "chat") != "chat":
            await websocket.close(code=4400)
            return
        try:
            after_seq = max(0, int(websocket.query_params.get("after_seq", "0")))
        except ValueError:
            await websocket.close(code=4400)
            return

        await websocket.accept()
        subscriber_queue: asyncio.Queue[dict[str, Any]] | None = None
        runtime = manager.runtime(conversation_id)
        try:
            if runtime and not runtime.closed:
                replay, subscriber_queue = await runtime.attach(after_seq)
                await websocket.send_json(
                    {
                        "type": "hello",
                        "conversation_id": conversation_id,
                        "status": "running",
                        "last_seq": runtime.last_seq,
                    }
                )
                for event in replay:
                    await websocket.send_json({"type": "event", "event": event})
            else:
                replay, _ = await manager.history(
                    conversation_id, int(auth["user_id"]), after_seq, 100_000
                )
                await websocket.send_json(
                    {
                        "type": "hello",
                        "conversation_id": conversation_id,
                        "status": row["status"],
                        "last_seq": int(row["last_seq"]),
                    }
                )
                for event in replay:
                    await websocket.send_json({"type": "event", "event": event})
                await websocket.send_json(
                    {
                        "type": "closed",
                        "reason": row["close_reason"] or "closed",
                    }
                )
                await websocket.close(code=1000)
                return

            async def sender() -> None:
                assert subscriber_queue is not None
                while True:
                    frame = await subscriber_queue.get()
                    await websocket.send_json(frame)
                    if frame.get("type") == "resync":
                        return

            async def auth_watcher() -> None:
                # Revocation must affect an already-open WSS connection, not
                # only future HTTP requests. Checking every few seconds keeps
                # the fast terminal path independent of the database while
                # bounding how long a revoked phone can keep receiving.
                session_hash = token_digest(token)  # type: ignore[arg-type]
                while True:
                    await asyncio.sleep(4)
                    if db.get_session(session_hash) is None:
                        with contextlib.suppress(Exception):
                            await websocket.close(code=4401)
                        return

            async def error_frame(
                code: str, message: str, client_message_id: str | None = None
            ) -> None:
                error: dict[str, Any] = {
                    "type": "error",
                    "code": code,
                    "message": message,
                }
                if client_message_id:
                    error["client_message_id"] = client_message_id
                await subscriber_queue.put(error)  # type: ignore[union-attr]

            async def receiver() -> None:
                nonlocal runtime
                while True:
                    raw = await websocket.receive_text()
                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        await error_frame("bad_json", "消息格式错误")
                        continue
                    if not isinstance(message, dict):
                        await error_frame("bad_message", "消息格式错误")
                        continue
                    kind = message.get("type")
                    if kind == "ping":
                        await subscriber_queue.put({"type": "pong"})  # type: ignore[union-attr]
                    elif kind == "input":
                        client_id = message.get("client_message_id")
                        text = message.get("text")
                        if not isinstance(client_id, str) or not isinstance(text, str):
                            await error_frame("bad_input", "输入格式错误")
                            continue
                        try:
                            seq = await manager.send_input(
                                conversation_id,
                                int(auth["user_id"]),
                                client_id,
                                text,
                            )
                            await subscriber_queue.put(  # type: ignore[union-attr]
                                {
                                    "type": "ack",
                                    "action": "input",
                                    "client_message_id": client_id,
                                    "seq": seq,
                                }
                            )
                        except ConversationError as exc:
                            await error_frame(exc.code, exc.message, client_id)
                    elif kind == "interrupt":
                        try:
                            await manager.interrupt(conversation_id, int(auth["user_id"]))
                            await subscriber_queue.put({"type": "ack", "action": "interrupt"})  # type: ignore[union-attr]
                        except ConversationError as exc:
                            await error_frame(exc.code, exc.message)
                    elif kind == "close":
                        try:
                            await manager.close(conversation_id, int(auth["user_id"]))
                            await subscriber_queue.put({"type": "ack", "action": "close"})  # type: ignore[union-attr]
                        except ConversationError as exc:
                            await error_frame(exc.code, exc.message)
                        return
                    else:
                        await error_frame("unknown_message", "不支持的消息类型")

            send_task = asyncio.create_task(sender())
            receive_task = asyncio.create_task(receiver())
            auth_task = asyncio.create_task(auth_watcher())
            done, pending = await asyncio.wait(
                {send_task, receive_task, auth_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect):
                    await task
            for task in done:
                with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                    task.result()
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("WebSocket conversation connection failed")
            with contextlib.suppress(Exception):
                await websocket.close(code=1011)
        finally:
            if subscriber_queue is not None and runtime:
                runtime.detach(subscriber_queue)

    @app.websocket("/ws/terminal/{conversation_id}")
    async def terminal_socket(websocket: WebSocket, conversation_id: str) -> None:
        token = websocket.cookies.get(settings.cookie_name)
        auth = db.get_session(token_digest(token)) if token else None
        if not auth:
            await websocket.close(code=4401)
            return
        if not _public_origin(websocket.headers, settings):
            await websocket.close(code=4403)
            return
        row = db.get_conversation(conversation_id, int(auth["user_id"]))
        if not row:
            await websocket.close(code=4404)
            return
        if row.get("mode", "chat") != "terminal":
            await websocket.close(code=4400)
            return
        try:
            cols = max(20, min(240, int(websocket.query_params.get("cols", "80"))))
            rows = max(8, min(100, int(websocket.query_params.get("rows", "24"))))
        except ValueError:
            await websocket.close(code=4400)
            return

        await websocket.accept()
        runtime = manager.runtime(conversation_id)
        terminal_queue: asyncio.Queue[bytes | dict[str, Any]] | None = None
        try:
            if not runtime or runtime.closed:
                stopped_snapshot = manager.stopped_screen(conversation_id)
                await websocket.send_json(
                    {
                        "type": "ready",
                        "status": "closed",
                        "cols": cols,
                        "rows": rows,
                    }
                )
                if stopped_snapshot:
                    await websocket.send_bytes(stopped_snapshot)
                await websocket.send_json(
                    {"type": "replay_complete", "status": "closed"}
                )
                await websocket.send_json(
                    {
                        "type": "closed",
                        "reason": row["close_reason"] or "closed",
                    }
                )
                await websocket.close(code=1000)
                return

            snapshot, terminal_queue, cols, rows = await runtime.attach_terminal(
                cols, rows
            )
            await websocket.send_json(
                {
                    "type": "ready",
                    "status": "running",
                    "cols": cols,
                    "rows": rows,
                }
            )
            if snapshot:
                await websocket.send_bytes(snapshot)
            # The browser keeps xterm input disabled while replaying this
            # snapshot, so old terminal queries cannot generate automatic
            # replies back into the live shell on refresh/reconnect.
            await websocket.send_json({"type": "replay_complete"})

            async def sender() -> None:
                assert terminal_queue is not None
                while True:
                    frame = await terminal_queue.get()
                    if isinstance(frame, bytes):
                        await websocket.send_bytes(frame)
                    else:
                        await websocket.send_json(frame)
                        if frame.get("type") in {"closed", "resync"}:
                            return

            async def receiver() -> None:
                assert terminal_queue is not None
                while True:
                    raw = await websocket.receive_text()
                    try:
                        message = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(message, dict):
                        continue
                    kind = message.get("type")
                    if kind == "input":
                        data = message.get("data")
                        if isinstance(data, str):
                            if len(data) <= 65_536:
                                await runtime.terminal_input(data)
                    elif kind == "resize":
                        try:
                            new_cols = max(
                                20, min(240, int(message.get("cols", cols)))
                            )
                            new_rows = max(
                                8, min(100, int(message.get("rows", rows)))
                            )
                            await runtime.resize_terminal(
                                terminal_queue, new_cols, new_rows
                            )
                        except (TypeError, ValueError):
                            pass
                    elif kind == "ping":
                        await terminal_queue.put({"type": "pong"})

            async def auth_watcher() -> None:
                session_hash = token_digest(token)  # type: ignore[arg-type]
                while True:
                    await asyncio.sleep(4)
                    if db.get_session(session_hash) is None:
                        with contextlib.suppress(Exception):
                            await websocket.close(code=4401)
                        return

            send_task = asyncio.create_task(sender())
            receive_task = asyncio.create_task(receiver())
            auth_task = asyncio.create_task(auth_watcher())
            done, pending = await asyncio.wait(
                {send_task, receive_task, auth_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect):
                    await task
            for task in done:
                with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                    task.result()
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("Terminal WebSocket connection failed")
            with contextlib.suppress(Exception):
                await websocket.close(code=1011)
        finally:
            if terminal_queue is not None and runtime:
                with contextlib.suppress(Exception):
                    await runtime.detach_terminal(terminal_queue)

    static_dir = settings.static_dir.resolve()
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
    icons_dir = static_dir / "icons"
    if icons_dir.is_dir():
        app.mount("/icons", StaticFiles(directory=icons_dir), name="icons")

    @app.get("/", include_in_schema=False)
    async def index() -> Response:
        index_file = static_dir / "index.html"
        if not index_file.is_file():
            return JSONResponse(
                status_code=503,
                content={"error": "前端尚未构建，请运行 npm run build"},
            )
        return FileResponse(
            index_file,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    @app.get("/favicon.svg", include_in_schema=False)
    async def favicon() -> Response:
        file = static_dir / "favicon.svg"
        if not file.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(file, headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest() -> Response:
        file = static_dir / "manifest.webmanifest"
        if not file.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(
            file,
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker() -> Response:
        file = static_dir / "sw.js"
        if not file.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(
            file,
            media_type="application/javascript",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Service-Worker-Allowed": "/",
            },
        )

    @app.get("/speech-pcm-worklet.js", include_in_schema=False)
    async def speech_worklet() -> Response:
        file = static_dir / "speech-pcm-worklet.js"
        if not file.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(
            file,
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    return app


