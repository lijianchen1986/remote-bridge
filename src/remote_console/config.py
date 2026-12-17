from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(slots=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path("data").resolve())
    static_dir: Path = field(
        default_factory=lambda: Path(__file__).resolve().parent / "static"
    )
    host: str = "127.0.0.1"
    port: int = 8000
    cookie_name: str = "rc_session"
    cookie_secure: bool = False
    trust_proxy: bool = True
    allowed_origins: tuple[str, ...] = ()
    # Browsers cap persistent cookies at about 400 days. The server-side
    # session does not expire; the browser cookie is renewed on each API use.
    cookie_max_age_seconds: int = 400 * 24 * 60 * 60
    max_conversations: int = 8
    max_input_chars: int = 8_000
    max_output_bytes: int = 20 * 1024 * 1024
    terminal_cols: int = 120
    terminal_rows: int = 30
    default_cwd: Path = field(default_factory=Path.cwd)
    shell_argv: tuple[str, ...] = (
        "powershell.exe",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-NoExit",
        "-Command",
        (
            "function global:prompt { "
            "'__RC_PROMPT_71c9__:' + "
            "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($PWD.Path)) + "
            "':__RC_PROMPT_END__' }"
        ),
    )
    terminal_shell_argv: tuple[str, ...] = (
        "powershell.exe",
        "-NoLogo",
        "-NoProfile",
    )
    login_max_failures: int = 5
    login_lock_seconds: int = 300
    doubao_api_key: str | None = None
    doubao_resource_id: str = "volc.seedasr.sauc.duration"
    doubao_asr_ws_url: str = (
        "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"
    )
    speech_max_seconds: int = 60

    @property
    def database_path(self) -> Path:
        return self.data_dir / "console.sqlite3"

    @property
    def conversations_dir(self) -> Path:
        return self.data_dir / "conversations"

    @classmethod
    def from_env(cls) -> "Settings":
        allowed = tuple(
            value.strip().rstrip("/")
            for value in os.getenv("RC_ALLOWED_ORIGINS", "").split(",")
            if value.strip()
        )
        default_cwd = Path(os.getenv("RC_DEFAULT_CWD", str(Path.cwd()))).resolve()
        args = list(cls().shell_argv)
        custom_shell = os.getenv("RC_SHELL")
        if custom_shell:
            args = [custom_shell]
        return cls(
            data_dir=Path(os.getenv("RC_DATA_DIR", "data")).resolve(),
            host=os.getenv("RC_HOST", "127.0.0.1"),
            port=_env_int("RC_PORT", 8000),
            cookie_secure=_env_bool("RC_COOKIE_SECURE", False),
            trust_proxy=_env_bool("RC_TRUST_PROXY", True),
            allowed_origins=allowed,
            cookie_max_age_seconds=_env_int(
                "RC_COOKIE_MAX_AGE_SECONDS", 400 * 24 * 60 * 60
            ),
            max_conversations=_env_int("RC_MAX_CONVERSATIONS", 8),
            max_input_chars=_env_int("RC_MAX_INPUT_CHARS", 8_000),
            max_output_bytes=_env_int("RC_MAX_OUTPUT_BYTES", 20 * 1024 * 1024),
            terminal_cols=_env_int("RC_TERMINAL_COLS", 120),
            terminal_rows=_env_int("RC_TERMINAL_ROWS", 30),
            default_cwd=default_cwd,
            shell_argv=tuple(args),
            doubao_api_key=(
                os.getenv("RC_DOUBAO_API_KEY")
                or os.getenv("DOUBAO_API_KEY")
                or None
            ),
            doubao_resource_id=os.getenv(
                "RC_DOUBAO_RESOURCE_ID", "volc.seedasr.sauc.duration"
            ),
            doubao_asr_ws_url=os.getenv(
                "RC_DOUBAO_ASR_WS_URL",
                "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream",
            ),
            speech_max_seconds=_env_int("RC_SPEECH_MAX_SECONDS", 60),
        )

