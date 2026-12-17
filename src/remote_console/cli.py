from __future__ import annotations

import argparse
import contextlib
import getpass
import re
import sys
from pathlib import Path

import uvicorn

from .config import Settings
from .db import Database
from .main import create_app
from .security import hash_password


def _serve(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    settings.host = args.host
    settings.port = args.port
    settings.data_dir = Path(args.data_dir).resolve()
    settings.default_cwd = Path(args.cwd).resolve()
    if args.static_dir:
        settings.static_dir = Path(args.static_dir).resolve()
    if args.cookie_secure is not None:
        settings.cookie_secure = args.cookie_secure
    if args.allowed_origin:
        settings.allowed_origins = tuple(
            item.rstrip("/") for item in args.allowed_origin
        )
    application = create_app(settings)
    uvicorn.run(
        application,
        host=settings.host,
        port=settings.port,
        log_level=args.log_level,
        access_log=args.access_log,
        proxy_headers=settings.trust_proxy,
        forwarded_allow_ips="127.0.0.1,::1",
        workers=1,
    )
    return 0


def _set_credentials(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(data_dir / "console.sqlite3")
    try:
        existing = db.get_owner()
        username = (
            args.username.strip()
            if args.username
            else (str(existing["username"]) if existing else "owner")
        )
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            print(
                "用户名需要 3–32 位，只能包含字母、数字、点、下划线和连字符。",
                file=sys.stderr,
            )
            return 2
        password = args.password or getpass.getpass("设置登录密码：")
        if len(password) < 12:
            print("密码至少需要 12 个字符。", file=sys.stderr)
            return 2
        if args.password is None:
            confirmation = getpass.getpass("再次输入密码：")
            if confirmation != password:
                print("两次输入的密码不同。", file=sys.stderr)
                return 2
        db.set_owner(username, hash_password(password))
    finally:
        db.close()
    print("账户凭据已设置。")
    print(f"用户名：{username}")
    print("所有失效前的登录会话均已作废；下次使用新密码登录。")
    return 0


def _set_speech_key(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    api_key = (args.api_key or "").strip()
    if args.from_env_file:
        source = Path(args.from_env_file).expanduser()
        try:
            lines = source.read_text(encoding="utf-8-sig").splitlines()
        except OSError as exc:
            print(f"无法读取配置文件：{exc}", file=sys.stderr)
            return 2
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            name, value = stripped.split("=", 1)
            if name.strip() == args.variable:
                api_key = value.strip().strip("'\"")
                break
    if not api_key and not args.from_env_file:
        api_key = getpass.getpass("豆包语音识别 API Key：").strip()
    if not api_key:
        print(
            f"没有在配置文件中找到非空的 {args.variable}。",
            file=sys.stderr,
        )
        return 2
    db = Database(data_dir / "console.sqlite3")
    try:
        db.set_setting("doubao_api_key", api_key)
    finally:
        db.close()
    print("豆包语音识别 API Key 已保存到本机服务配置，不会下发给浏览器。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="remote-console",
        description="Windows 持久命令行对话服务",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="启动网页与命令行服务")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--data-dir", default="data")
    serve.add_argument("--static-dir", default=None)
    serve.add_argument("--cwd", default=str(Path.cwd()))
    serve.add_argument(
        "--cookie-secure",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="强制 Secure Cookie；公网 HTTPS 下建议启用",
    )
    serve.add_argument("--allowed-origin", action="append", default=[])
    serve.add_argument("--log-level", default="info")
    serve.add_argument(
        "--access-log",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    serve.set_defaults(func=_serve)

    credentials = subparsers.add_parser(
        "set-credentials",
        help="在本机创建账户或修改用户名和密码；所有旧登录立即失效",
    )
    credentials.add_argument(
        "--username",
        default=None,
        help="新用户名；首次创建时默认 owner",
    )
    credentials.add_argument(
        "--password",
        default=None,
        help="新密码；建议省略并通过终端隐藏输入，避免进入命令历史",
    )
    credentials.add_argument("--data-dir", default="data")
    credentials.set_defaults(func=_set_credentials)

    speech = subparsers.add_parser(
        "set-speech-key", help="设置豆包语音识别 API Key（仅保存在电脑端）"
    )
    speech.add_argument("--api-key", default=None)
    speech.add_argument("--from-env-file", default=None)
    speech.add_argument(
        "--variable", default="CANOPY_STUDIO_DOUBAO_API_KEY"
    )
    speech.add_argument("--data-dir", default="data")
    speech.set_defaults(func=_set_speech_key)
    return parser


def main(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    result = args.func(args)
    raise SystemExit(result)


if __name__ == "__main__":
    main()

