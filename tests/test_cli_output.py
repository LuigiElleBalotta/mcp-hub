"""CLI output never crashes on a console that cannot encode it (update-feedback R8):
`apply --dry-run` died with UnicodeEncodeError printing a diff to a cp1252 pipe."""
import io
import pytest
import sys

from mcp_hub import __main__ as cli


def test_robust_output_replaces_what_the_console_cannot_encode(monkeypatch):
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")  # strict, like a Windows pipe
    err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    cli._robust_output()
    print("block \u2588 end")  # U+2588 has no cp1252 code point; an em dash would
    out.flush()
    assert out.buffer.getvalue().replace(b"\r\n", b"\n") == b"block ? end\n"


def test_robust_output_tolerates_missing_streams(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)  # a windowed exe has no stdout
    monkeypatch.setattr(sys, "stderr", object())  # and some hosts give an object without reconfigure()
    cli._robust_output()


# ------------------------------------------------------------ hub-start-diagnostics R5

def test_wait_for_port_returns_at_once_when_the_port_is_free():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert cli.wait_for_port("127.0.0.1", port, seconds=5, sleep=lambda x: pytest.fail("must not wait")) is True


def test_wait_for_port_waits_for_a_closing_hub_then_gives_up():
    import socket
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    try:
        ticks = []
        clock = iter(range(0, 1000))
        assert cli.wait_for_port("127.0.0.1", port, seconds=3, interval=1, sleep=ticks.append,
                                 clock=lambda: next(clock)) is False
        assert ticks, "it did wait"
        holder.close()  # the old hub finally lets go
        assert cli.wait_for_port("127.0.0.1", port, seconds=3, sleep=lambda x: None) is True
    finally:
        holder.close()
