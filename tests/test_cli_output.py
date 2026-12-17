"""CLI output never crashes on a console that cannot encode it (update-feedback R8):
`apply --dry-run` died with UnicodeEncodeError printing a diff to a cp1252 pipe."""
import io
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
