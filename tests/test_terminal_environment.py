from remote_console.terminal import build_terminal_environment


def test_pty_environment_overrides_inherited_dumb_terminal() -> None:
    environment = build_terminal_environment(
        {"TERM": "dumb", "PATH": r"C:\Windows\System32", "NO_COLOR": "1"}
    )
    assert environment["TERM"] == "xterm-256color"
    assert environment["COLORTERM"] == "truecolor"
    assert environment["PATH"] == r"C:\Windows\System32"
    assert "NO_COLOR" not in environment
