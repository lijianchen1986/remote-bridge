from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Database, utc_now
from .normalizer import PseudoConsoleTextNormalizer
from .storage import EventStore
from .terminal import TerminalFactory, TerminalProcess, create_windows_terminal

logger = logging.getLogger(__name__)


class ConversationError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class SessionClosedError(ConversationError):
    def __init__(self, message: str = "对话已经关闭") -> None:
        super().__init__("conversation_closed", message, 409)


@dataclass(slots=True, eq=False)
class Subscriber:
    queue: asyncio.Queue[dict[str, Any]]


class ConversationSession:
    def __init__(
        self,
        manager: "ConversationManager",
        conversation_id: str,
        user_id: int,
        terminal: TerminalProcess,
        lock: asyncio.Lock,
        auto_title: bool,
        mode: str = "chat",
    ) -> None:
        self.manager = manager
        self.id = conversation_id
        self.user_id = user_id
        self.terminal = terminal
        self.mode = mode
        self.normalizer = PseudoConsoleTextNormalizer()
        self._event_lock = lock
        self._commands: asyncio.Queue[tuple[Any, ...]] = asyncio.Queue(maxsize=256)
        self._loop = asyncio.get_running_loop()
        self._subscribers: set[Subscriber] = set()
        self._terminal_subscribers: set[asyncio.Queue[bytes | dict[str, Any]]] = set()
        self._terminal_geometry_lock = asyncio.Lock()
        self._terminal_clients: dict[
            asyncio.Queue[bytes | dict[str, Any]], tuple[int, int]
        ] = {}
        self._terminal_size: tuple[int, int] | None = None
        self._raw_chunks: deque[str] = deque()
        self._raw_size = 0
        self._recent: OrderedDict[str, int] = OrderedDict()
        self._last_seq = 0
        self._stored_bytes = 0
        self._truncated = False
        self._closing = False
        self._closed = False
        self._close_reason: str | None = None
        self._auto_title = auto_title
        self._title_dirty = False
        self._title = ""
        self._actor_task: asyncio.Task[None] | None = None
        self._reader: threading.Thread | None = None

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def last_seq(self) -> int:
        return self._last_seq

    async def start(self) -> None:
        self._last_seq = await asyncio.to_thread(self.manager.store.repair, self.id)
        self._actor_task = asyncio.create_task(
            self._actor_loop(), name=f"conversation-{self.id}"
        )
        self._reader = threading.Thread(
            target=self._read_loop,
            name=f"pty-reader-{self.id[:8]}",
            daemon=True,
        )
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                data = self.terminal.read(8192)
                if not data:
                    if not self.terminal.is_alive():
                        break
                    continue
                try:
                    future = asyncio.run_coroutine_threadsafe(
                        self._commands.put(("output", data)), self._loop
                    )
                    future.result(timeout=30)
                except (RuntimeError, TimeoutError, asyncio.CancelledError):
                    break
        except (EOFError, OSError):
            pass
        except Exception:
            # The process might disappear at exactly the same time as we
            # terminate it. EOF below still closes the conversation.
            pass
        if not self._loop.is_closed():
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(
                    self._commands.put_nowait, ("eof",)
                )

    async def _actor_loop(self) -> None:
        while True:
            try:
                command = await self._commands.get()
            except asyncio.CancelledError:
                break
            operation = command[0]
            try:
                if operation == "output":
                    await self._handle_output(command[1])
                elif operation == "input":
                    await self._handle_input(command[1], command[2], command[3])
                elif operation == "interrupt":
                    self._handle_interrupt(command[1])
                elif operation == "terminal_input":
                    self._handle_terminal_input(command[1], command[2])
                elif operation == "terminal_resize":
                    await self._handle_terminal_resize(
                        command[1], command[2], command[3]
                    )
                elif operation == "close":
                    await self._finish(command[1], "user_closed", None)
                elif operation == "shutdown":
                    await self._finish(command[1], "server_stopped", None)
                elif operation == "eof":
                    await self._finish(None, "process_exited", None)
                elif operation == "write_failed":
                    await self._finish(None, "backend_error", command[1])
            except Exception as exc:
                logger.exception("Conversation actor command %s failed", operation)
                futures = [part for part in command if isinstance(part, asyncio.Future)]
                for future in futures:
                    if not future.done():
                        future.set_exception(
                            ConversationError(
                                "session_error", f"会话操作失败：{type(exc).__name__}"
                            )
                        )
                if not self._closed:
                    await self._finish(None, "backend_error", None)
            if self._closed and self._closing:
                break
        self._fail_queued_commands()

    def _fail_queued_commands(self) -> None:
        while True:
            try:
                command = self._commands.get_nowait()
            except asyncio.QueueEmpty:
                break
            for part in command:
                if isinstance(part, asyncio.Future) and not part.done():
                    part.set_exception(SessionClosedError())

    async def _handle_output(self, data: str | bytes) -> None:
        if self._closed:
            return
        if self.mode == "terminal":
            await self._publish_raw(data)
            return
        updates = self.normalizer.feed(data)
        for update in updates:
            text = update.text
            if not text:
                continue
            size = len(text.encode("utf-8"))
            if self._stored_bytes + size > self.manager.settings.max_output_bytes:
                if not self._truncated:
                    self._truncated = True
                    await self._publish(
                        "state",
                        {
                            "state": "output_truncated",
                            "message": "输出已达到保存上限，后续内容不再记录或显示。",
                        },
                    )
                continue
            self._stored_bytes += size
            if update.kind == "prompt":
                await self._publish("prompt", {"cwd": text})
                continue
            await self._publish(
                "output_append" if update.kind == "append" else "output_replace",
                {"text": text},
            )

    async def _publish_raw(self, data: str | bytes) -> None:
        if isinstance(data, str):
            text = data
            payload = data.encode("utf-8")
        else:
            payload = data
            text = data.decode("utf-8", errors="replace")
        if not payload:
            return
        limit = max(1024, int(self.manager.settings.max_output_bytes))
        async with self._event_lock:
            self._raw_chunks.append(text)
            self._raw_size += len(payload)
            while self._raw_size > limit and len(self._raw_chunks) > 1:
                removed = self._raw_chunks.popleft()
                self._raw_size -= len(removed.encode("utf-8"))
            for subscriber in tuple(self._terminal_subscribers):
                if subscriber.full():
                    while not subscriber.empty():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            subscriber.get_nowait()
                    subscriber.put_nowait({"type": "resync"})
                else:
                    subscriber.put_nowait(payload)

    async def _publish_terminal_control(self, frame: dict[str, Any]) -> None:
        async with self._event_lock:
            for subscriber in tuple(self._terminal_subscribers):
                if subscriber.full():
                    while not subscriber.empty():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            subscriber.get_nowait()
                subscriber.put_nowait(frame)

    @staticmethod
    def _shared_terminal_size(
        clients: dict[asyncio.Queue[bytes | dict[str, Any]], tuple[int, int]],
        current: tuple[int, int] | None = None,
    ) -> tuple[int, int] | None:
        """Return a terminal geometry that fits every connected device."""
        if not clients:
            return None
        requested = (
            min(cols for cols, _ in clients.values()),
            min(rows for _, rows in clients.values()),
        )
        # Mobile browser chrome, fonts and visual viewport can shift by a few
        # rows while a page reloads. Resizing ConPTY for that tiny difference
        # makes TUIs redraw and can inject cursor replies into old shells.
        if (
            current is not None
            and abs(requested[0] - current[0]) <= 2
            and abs(requested[1] - current[1]) <= 2
        ):
            return current
        return requested

    async def _resize_shared_terminal(
        self, cols: int, rows: int, *, force: bool = False
    ) -> None:
        if not force and self._terminal_size == (cols, rows):
            return
        await self.terminal_resize(cols, rows)
        self._terminal_size = (cols, rows)

    async def attach_terminal(
        self, cols: int, rows: int
    ) -> tuple[bytes, asyncio.Queue[bytes | dict[str, Any]], int, int]:
        queue: asyncio.Queue[bytes | dict[str, Any]] = asyncio.Queue(maxsize=1024)
        async with self._terminal_geometry_lock:
            self._terminal_clients[queue] = (cols, rows)
            try:
                effective = self._shared_terminal_size(
                    self._terminal_clients, self._terminal_size
                )
                assert effective is not None
                # A viewport jitter accepted by hysteresis must not be kept as
                # the client's raw size, otherwise it can leak into a later
                # multi-device minimum calculation.
                self._terminal_clients[queue] = effective
                await self._resize_shared_terminal(
                    *effective, force=self._terminal_size is None
                )
                # Subscribe and capture the snapshot atomically after the
                # resize. Earlier output is in the snapshot; later output
                # reaches the live queue exactly once.
                async with self._event_lock:
                    snapshot = "".join(self._raw_chunks).encode("utf-8")
                    self._terminal_subscribers.add(queue)
            except BaseException:
                self._terminal_clients.pop(queue, None)
                raise
        return snapshot, queue, effective[0], effective[1]

    async def resize_terminal(
        self, queue: asyncio.Queue[bytes | dict[str, Any]], cols: int, rows: int
    ) -> None:
        async with self._terminal_geometry_lock:
            if queue not in self._terminal_clients:
                return
            self._terminal_clients[queue] = (cols, rows)
            effective = self._shared_terminal_size(
                self._terminal_clients, self._terminal_size
            )
            assert effective is not None
            self._terminal_clients[queue] = effective
            await self._resize_shared_terminal(*effective)

    async def detach_terminal(
        self, queue: asyncio.Queue[bytes | dict[str, Any]]
    ) -> None:
        async with self._terminal_geometry_lock:
            self._terminal_clients.pop(queue, None)
            async with self._event_lock:
                self._terminal_subscribers.discard(queue)
            effective = self._shared_terminal_size(
                self._terminal_clients, self._terminal_size
            )
            if effective is not None:
                await self._resize_shared_terminal(*effective)

    async def _handle_input(
        self, client_message_id: str, text: str, future: asyncio.Future[int]
    ) -> None:
        if self._closed:
            if not future.done():
                future.set_exception(SessionClosedError())
            return
        existing = self._recent.get(client_message_id)
        if existing is not None:
            if not future.done():
                future.set_result(existing)
            return
        if self._auto_title and not self._title_dirty:
            self._title = text.strip()[:48] or "新对话"
            self._title_dirty = True
            self._auto_title = False
        event = await self._publish(
            "user_message",
            {"text": text, "client_message_id": client_message_id},
        )
        seq = int(event["seq"])
        self._recent[client_message_id] = seq
        while len(self._recent) > 256:
            self._recent.popitem(last=False)
        try:
            self.normalizer.expect_echo(text)
            self.terminal.write(text + "\r")
        except Exception as exc:
            with contextlib.suppress(asyncio.QueueFull):
                self._commands.put_nowait(
                    ("write_failed", f"{type(exc).__name__}: {exc}")
                )
        if not future.done():
            future.set_result(seq)

    def _handle_interrupt(self, future: asyncio.Future[None]) -> None:
        if self._closed:
            if not future.done():
                future.set_exception(SessionClosedError())
            return
        try:
            self.terminal.write("\x03")
            if not future.done():
                future.set_result(None)
        except Exception as exc:
            if not future.done():
                future.set_exception(
                    ConversationError(
                        "interrupt_failed", f"无法发送中断：{type(exc).__name__}"
                    )
                )

    def _handle_terminal_input(
        self, data: str, future: asyncio.Future[None]
    ) -> None:
        if self._closed:
            if not future.done():
                future.set_exception(SessionClosedError())
            return
        try:
            self.terminal.write(data)
            if not future.done():
                future.set_result(None)
        except Exception as exc:
            if not future.done():
                future.set_exception(
                    ConversationError(
                        "terminal_write_failed",
                        f"无法写入终端：{type(exc).__name__}",
                    )
                )

    async def _handle_terminal_resize(
        self, cols: int, rows: int, future: asyncio.Future[None]
    ) -> None:
        if self._closed:
            if not future.done():
                future.set_exception(SessionClosedError())
            return
        try:
            self.terminal.resize(cols, rows)
            # The actor cannot publish ConPTY's resize output until this
            # handler yields, so clients still receive the grid change first.
            await self._publish_terminal_control(
                {"type": "geometry", "cols": cols, "rows": rows}
            )
            if not future.done():
                future.set_result(None)
        except Exception as exc:
            if not future.done():
                future.set_exception(
                    ConversationError(
                        "terminal_resize_failed",
                        f"无法调整终端：{type(exc).__name__}",
                    )
                )

    async def _finish(
        self,
        future: asyncio.Future[None] | None,
        reason: str,
        detail: str | None,
    ) -> None:
        if self._closed:
            if future is not None and not future.done():
                future.set_result(None)
            return
        self._closing = True
        remainder = self.normalizer.flush()
        if remainder and not self._truncated:
            with contextlib.suppress(Exception):
                await self._publish("output_append", {"text": remainder})
        if reason in {"user_closed", "server_stopped"}:
            await asyncio.to_thread(self.terminal.terminate_tree)
        await asyncio.to_thread(self.terminal.close)
        payload: dict[str, Any] = {"reason": reason}
        if detail:
            payload["detail"] = detail
        event = await self._publish("closed", payload)
        await self._publish_terminal_control(
            {"type": "closed", "reason": reason}
        )
        self._closed = True
        self._close_reason = reason
        self.manager.db.mark_closed(self.id, reason, int(event["seq"]))
        self.manager._runtime_closed(self.id)
        if future is not None and not future.done():
            future.set_result(None)

    async def _publish(
        self, event_type: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        async with self._event_lock:
            seq = self._last_seq + 1
            event = {
                "seq": seq,
                "type": event_type,
                "ts": utc_now(),
                "data": data,
            }
            await asyncio.to_thread(self.manager.store.append, self.id, event)
            self._last_seq = seq
            if self._title_dirty:
                self.manager.db.update_conversation_seq(
                    self.id, seq, title=self._title
                )
                self._title_dirty = False
            else:
                self.manager.db.update_conversation_seq(self.id, seq)
            frame = {"type": "event", "event": event}
            for subscriber in tuple(self._subscribers):
                if subscriber.queue.full():
                    while not subscriber.queue.empty():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            subscriber.queue.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        subscriber.queue.put_nowait({"type": "resync"})
                else:
                    subscriber.queue.put_nowait(frame)
            return event

    async def attach(
        self, after_seq: int
    ) -> tuple[list[dict[str, Any]], asyncio.Queue[dict[str, Any]]]:
        async with self._event_lock:
            replay, _ = await asyncio.to_thread(
                self.manager.store.read_events, self.id, after_seq, None
            )
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=512)
            self._subscribers.add(Subscriber(queue))
            return replay, queue

    def detach(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers = {
            item for item in self._subscribers if item.queue is not queue
        }

    async def submit_input(self, client_message_id: str, text: str) -> int:
        if self._closed:
            raise SessionClosedError()
        future: asyncio.Future[int] = self._loop.create_future()
        await self._commands.put(("input", client_message_id, text, future))
        return await future

    async def interrupt(self) -> None:
        if self._closed:
            raise SessionClosedError()
        future: asyncio.Future[None] = self._loop.create_future()
        await self._commands.put(("interrupt", future))
        await future

    async def terminal_input(self, data: str) -> None:
        if self._closed:
            raise SessionClosedError()
        future: asyncio.Future[None] = self._loop.create_future()
        await self._commands.put(("terminal_input", data, future))
        await future

    async def terminal_resize(self, cols: int, rows: int) -> None:
        if self._closed:
            return
        future: asyncio.Future[None] = self._loop.create_future()
        await self._commands.put(("terminal_resize", cols, rows, future))
        await future

    async def close(self, shutdown: bool = False) -> None:
        if self._closed:
            return
        future: asyncio.Future[None] = self._loop.create_future()
        operation = "shutdown" if shutdown else "close"
        await self._commands.put((operation, future))
        await future


class ConversationManager:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        store: EventStore,
        terminal_factory: TerminalFactory | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.store = store
        self._sessions: dict[str, ConversationSession] = {}
        self._stopped_screens: OrderedDict[str, bytes] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self._terminal_factory = terminal_factory or create_windows_terminal
        self._shutting_down = False

    def _lock_for(self, conversation_id: str) -> asyncio.Lock:
        return self._locks.setdefault(conversation_id, asyncio.Lock())

    async def start(self) -> None:
        self.settings.conversations_dir.mkdir(parents=True, exist_ok=True)
        for conversation in self.db.running_conversations():
            conversation_id = conversation["id"]
            last_seq = await asyncio.to_thread(self.store.repair, conversation_id)
            events, _ = await asyncio.to_thread(
                self.store.read_events, conversation_id, max(0, last_seq - 1), 1
            )
            if events and events[-1].get("type") == "closed":
                reason = events[-1].get("data", {}).get("reason", "server_restarted")
                self.db.mark_closed(conversation_id, reason, int(events[-1]["seq"]))
                continue
            seq = last_seq + 1
            event = {
                "seq": seq,
                "type": "closed",
                "ts": utc_now(),
                "data": {
                    "reason": "server_restarted",
                    "message": "服务端已重启，原来的命令行进程不能恢复。",
                },
            }
            await asyncio.to_thread(self.store.append, conversation_id, event)
            self.db.mark_closed(conversation_id, "server_restarted", seq)

    def _runtime_closed(self, conversation_id: str) -> None:
        session = self._sessions.pop(conversation_id, None)
        if session and session.mode == "terminal":
            snapshot = "".join(session._raw_chunks).encode("utf-8")
            if snapshot:
                self._stopped_screens[conversation_id] = snapshot
                self._stopped_screens.move_to_end(conversation_id)
                # Only a small recent-screen cache lives in memory; it is not
                # persisted and disappears on server restart.
                while len(self._stopped_screens) > 8:
                    self._stopped_screens.popitem(last=False)

    def stopped_screen(self, conversation_id: str) -> bytes:
        return self._stopped_screens.get(conversation_id, b"")

    def forget_terminal(self, conversation_id: str) -> None:
        self._stopped_screens.pop(conversation_id, None)

    async def shutdown(self) -> None:
        self._shutting_down = True
        sessions = list(self._sessions.values())
        if sessions:
            await asyncio.gather(
                *(session.close(shutdown=True) for session in sessions),
                return_exceptions=True,
            )
        self._sessions.clear()
        for session in sessions:
            actor = session._actor_task
            if actor and not actor.done():
                actor.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await actor

    async def create_conversation(
        self,
        user_id: int,
        title: str | None,
        cwd: str | None,
        mode: str = "chat",
    ) -> dict[str, Any]:
        if self._shutting_down:
            raise ConversationError("shutting_down", "服务正在关闭", 503)
        running = [
            item
            for item in self.db.list_conversations(user_id)
            if item["status"] == "running"
        ]
        if len(running) >= self.settings.max_conversations:
            raise ConversationError(
                "too_many_conversations",
                f"最多同时保留 {self.settings.max_conversations} 个运行中的对话。",
                409,
            )
        workdir = (
            Path(cwd).expanduser().resolve()
            if cwd and cwd.strip()
            else self.settings.default_cwd
        )
        if not workdir.is_dir():
            raise ConversationError("invalid_cwd", "工作目录不存在或不是文件夹。")
        if mode not in {"chat", "terminal"}:
            raise ConversationError("invalid_mode", "不支持的对话模式。")
        conversation_id = str(uuid.uuid4())
        custom_title = bool(title and title.strip())
        display_title = (
            title.strip()[:80]
            if custom_title and title
            else f"对话 {datetime.now().astimezone().strftime('%m-%d %H:%M')}"
        )
        try:
            shell_argv = (
                self.settings.terminal_shell_argv
                if mode == "terminal"
                else self.settings.shell_argv
            )
            terminal = await asyncio.to_thread(
                self._terminal_factory,
                shell_argv,
                workdir,
                self.settings.terminal_cols,
                self.settings.terminal_rows,
            )
        except Exception as exc:
            raise ConversationError(
                "terminal_start_failed",
                f"无法启动 PowerShell：{type(exc).__name__}",
                503,
            ) from exc
        self.db.create_conversation(
            conversation_id, user_id, display_title, str(workdir), mode
        )
        session = ConversationSession(
            self,
            conversation_id,
            user_id,
            terminal,
            self._lock_for(conversation_id),
            auto_title=not custom_title,
            mode=mode,
        )
        self._stopped_screens.pop(conversation_id, None)
        self._sessions[conversation_id] = session
        await session.start()
        return self.db.get_conversation(conversation_id, user_id)  # type: ignore[return-value]

    async def start_conversation(
        self, conversation_id: str, user_id: int
    ) -> dict[str, Any]:
        """Start a fresh process for an existing stopped terminal workspace."""
        row = self.db.get_conversation(conversation_id, user_id)
        if not row:
            raise ConversationError("not_found", "终端不存在。", 404)
        if row.get("mode", "terminal") != "terminal":
            raise ConversationError("unsupported_mode", "该记录不能重新启动。", 409)
        if row["status"] == "running" and conversation_id in self._sessions:
            return row
        if self._shutting_down:
            raise ConversationError("shutting_down", "服务正在关闭", 503)
        workdir = Path(row["cwd"])
        if not workdir.is_dir():
            raise ConversationError(
                "invalid_cwd", "终端绑定的工作目录已经不存在。", 409
            )
        try:
            terminal = await asyncio.to_thread(
                self._terminal_factory,
                self.settings.terminal_shell_argv,
                workdir,
                self.settings.terminal_cols,
                self.settings.terminal_rows,
            )
        except Exception as exc:
            raise ConversationError(
                "terminal_start_failed",
                f"无法启动 PowerShell：{type(exc).__name__}",
                503,
            ) from exc
        session = ConversationSession(
            self,
            conversation_id,
            user_id,
            terminal,
            self._lock_for(conversation_id),
            auto_title=False,
            mode="terminal",
        )
        self._stopped_screens.pop(conversation_id, None)
        self._sessions[conversation_id] = session
        self.db.mark_running(conversation_id, user_id)
        await session.start()
        return self.db.get_conversation(conversation_id, user_id)  # type: ignore[return-value]

    def runtime(self, conversation_id: str) -> ConversationSession | None:
        return self._sessions.get(conversation_id)

    def validate_input(self, text: str) -> str:
        if not isinstance(text, str) or not text.strip():
            raise ConversationError("empty_input", "消息不能为空。")
        if len(text) > self.settings.max_input_chars:
            raise ConversationError(
                "input_too_long",
                f"单条消息最多 {self.settings.max_input_chars} 个字符。",
            )
        if any(char in text for char in "\r\n\x00"):
            raise ConversationError(
                "multiline_input", "每条消息只能包含一行输入。"
            )
        if any(ord(char) < 32 and char != "\t" for char in text):
            raise ConversationError(
                "control_character", "消息包含不允许的控制字符。"
            )
        return text

    async def send_input(
        self,
        conversation_id: str,
        user_id: int,
        client_message_id: str,
        text: str,
    ) -> int:
        conversation = self.db.get_conversation(conversation_id, user_id)
        if not conversation:
            raise ConversationError("not_found", "对话不存在。", 404)
        if conversation["status"] != "running":
            raise SessionClosedError()
        if not client_message_id or len(client_message_id) > 80:
            raise ConversationError("invalid_message_id", "消息编号无效。")
        clean = self.validate_input(text)
        session = self._sessions.get(conversation_id)
        if not session:
            self.db.mark_closed(conversation_id, "server_restarted")
            raise SessionClosedError("服务端已重启，请新建对话。")
        return await session.submit_input(client_message_id, clean)

    async def interrupt(self, conversation_id: str, user_id: int) -> None:
        conversation = self.db.get_conversation(conversation_id, user_id)
        if not conversation:
            raise ConversationError("not_found", "对话不存在。", 404)
        session = self._sessions.get(conversation_id)
        if not session or conversation["status"] != "running":
            raise SessionClosedError()
        await session.interrupt()

    async def close(self, conversation_id: str, user_id: int) -> None:
        conversation = self.db.get_conversation(conversation_id, user_id)
        if not conversation:
            raise ConversationError("not_found", "对话不存在。", 404)
        session = self._sessions.get(conversation_id)
        if not session:
            raise SessionClosedError()
        await session.close()

    async def history(
        self,
        conversation_id: str,
        user_id: int,
        after_seq: int,
        limit: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        if not self.db.get_conversation(conversation_id, user_id):
            raise ConversationError("not_found", "对话不存在。", 404)
        return await asyncio.to_thread(
            self.store.read_events, conversation_id, after_seq, limit
        )

