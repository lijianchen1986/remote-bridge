import base64

from remote_console.normalizer import (
    PROMPT_END,
    PROMPT_SENTINEL,
    PseudoConsoleTextNormalizer,
)


def test_filters_shell_echo_and_prompt() -> None:
    normalizer = PseudoConsoleTextNormalizer()
    normalizer.expect_echo("Write-Output 'HELLO_RC'; 1+1")
    raw = (
        "\x1b[1t\x1b[c\x1b[?1004h\x1b[?9001h"
        + PROMPT_SENTINEL
        + "\x1b[1;28HWrite-Output 'HELLO_RC'; 1+1"
        "\x1b[1;56H\x1b[1;56H\r\nHELLO_RC\r\n2\r\n"
        + PROMPT_SENTINEL
    )
    updates = normalizer.feed(raw)
    assert [(u.kind, u.text) for u in updates] == [("append", "HELLO_RC\n2\n")]
    assert normalizer.flush() is None


def test_handles_split_escape_sequence_and_child_prompt_echo() -> None:
    normalizer = PseudoConsoleTextNormalizer()
    normalizer.expect_echo("1+1")
    assert normalizer.feed("\x1b]0;title") == []
    updates = normalizer.feed("\x07\x1b[32m>>> 1+1\x1b[0m\r\n2\r\n")
    assert [(u.kind, u.text) for u in updates] == [("append", "2\n")]


def test_carriage_return_and_backspace_update_active_line() -> None:
    normalizer = PseudoConsoleTextNormalizer()
    updates = normalizer.feed("abc\rX\nhello\b!\n")
    assert [(u.kind, u.text) for u in updates] == [("append", "Xbc\nhell!\n")]


def test_output_without_newline_can_be_flushed_on_exit() -> None:
    normalizer = PseudoConsoleTextNormalizer()
    updates = normalizer.feed("last line")
    assert [(u.kind, u.text) for u in updates] == [("replace", "last line")]
    assert normalizer.flush() == "last line\n"


def test_prompt_marker_reports_current_directory_without_showing_marker() -> None:
    normalizer = PseudoConsoleTextNormalizer()
    cwd = r"D:\git\davy\remote-ssh"
    encoded = base64.b64encode(cwd.encode("utf-8")).decode("ascii")
    marker = f"{PROMPT_SENTINEL}:{encoded}:{PROMPT_END}"
    updates = normalizer.feed(marker)
    assert [(u.kind, u.text) for u in updates] == [("prompt", cwd)]
    assert normalizer.feed(marker) == []
    normalizer.expect_echo("cd ..")
    updates = normalizer.feed("\x1b[1;14Hcd ..\x1b[1;20H\x1b[1;20H\r\n" + marker)
    assert not any("RC_PROMPT" in update.text for update in updates)

