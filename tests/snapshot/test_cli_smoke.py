"""End-to-end CLI smoke tests for snapshot flag wiring in `tkt`."""

from __future__ import annotations

import io
import sys

import pytest

from tickster.__main__ import main
from tickster.snapshot import store

from .conftest import make_snapshot


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "list", "--snapshot", "x", "--watch", "y"],
        ["pr", "list", "--diff", "x", "--watch", "y"],
        ["issue", "list", "--snapshot", "x", "--watch", "y"],
        ["review", "--snapshot", "x", "--watch", "y"],
    ],
)
def test_watch_mutex_errors_cleanly_via_argparse(argv, capsys):
    # Expect argparse's SystemExit(2), not a bare Python traceback.
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--watch cannot be combined with --snapshot or --diff" in err
    # Should carry the standard argparse "usage:" preamble, proving it went
    # through parser.error rather than a raised ValueError bubbling up.
    assert "usage:" in err


def test_diff_include_unchanged_flag_parses(capsys):
    # Rename check: the new spelling parses. We expect this to fail *past*
    # argparse (missing GITHUB_TOKEN / network), but not with "unrecognized
    # arguments". Argparse exits 2 for unknown flags, so just assert the
    # error (if any) is not about our flag.
    try:
        main(["pr", "list", "--diff-include-unchanged", "--snapshot", "x"])
    except SystemExit:
        pass
    except Exception:
        pass
    captured = capsys.readouterr()
    assert "unrecognized arguments" not in captured.err
    assert "--diff-include-unchanged" not in captured.err or "unrecognized" not in captured.err


@pytest.mark.parametrize(
    ("module", "argv"),
    [
        ("tickster.pr.cli", ["pr", "list"]),
        ("tickster.issue.cli", ["issue", "list"]),
        ("tickster.review.cli", ["review"]),
    ],
)
def test_diff_resolve_flag_reaches_the_list_command(module, argv, monkeypatch):
    seen: list[bool] = []
    tty = io.StringIO()
    tty.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr(sys, "stdin", tty)
    monkeypatch.setattr(
        f"{module}.cmd_list", lambda **kw: seen.append(kw["diff_resolve"]) or 0, raising=True
    )
    assert main([*argv, "--watch", "w"]) == 0
    assert main([*argv, "--watch", "w", "--diff-resolve"]) == 0
    assert seen == [False, True]


def test_snapshot_ack_is_wired_through_main(tkt_home, capsys):  # noqa: ARG001
    assert main(["snapshot", "ack", "pr/poll"]) == 1
    assert "nothing to ack: pr/poll has no pending baseline" in capsys.readouterr().err

    store.save_pending(make_snapshot(name="poll"))
    assert main(["snapshot", "ack", "pr/poll"]) == 0
    assert store.exists("pr", "poll")
