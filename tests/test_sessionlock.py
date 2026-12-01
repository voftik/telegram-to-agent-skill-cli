"""Cross-process session ownership (tg_cli.sessionlock)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time

import pytest
from click.testing import CliRunner

from tg_cli import sessionlock as sl
from tg_cli.cli.main import cli

pytestmark = pytest.mark.skipif(sl.fcntl is None, reason="POSIX flock only")


def _hold_lock_in_child(data_dir, seconds: float) -> subprocess.Popen:
    """Hold the session lock from another process, like autosync would."""
    code = textwrap.dedent(
        f"""
        import os, sys, time
        os.environ["DATA_DIR"] = {str(data_dir)!r}
        from tg_cli.sessionlock import session_lock
        with session_lock(0):
            print("locked", flush=True)
            time.sleep({seconds})
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "locked"
    return proc


def test_lock_is_reentrant_across_sequential_uses():
    with sl.session_lock(0):
        pass
    with sl.session_lock(0):
        assert sl.session_busy() is True  # another fd in this process
    assert sl.session_busy() is False


def test_busy_session_fails_fast_for_background_callers(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    proc = _hold_lock_in_child(tmp_path, 5)
    try:
        assert sl.session_busy() is True
        with pytest.raises(sl.SessionBusyError):
            with sl.session_lock(0):
                pass
        assert sl.yield_requested() is False  # wait=0 never asks to yield
    finally:
        proc.kill()
        proc.wait()


def test_waiter_requests_yield_and_gets_lock_after_release(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    proc = _hold_lock_in_child(tmp_path, 1.5)
    waited = []
    t0 = time.monotonic()
    try:
        with sl.session_lock(10, on_wait=lambda: waited.append(True)):
            elapsed = time.monotonic() - t0
    finally:
        proc.wait()
    assert waited == [True]
    assert 0.5 < elapsed < 10
    assert sl.yield_requested() is False  # cleared once acquired


def test_waiter_times_out_with_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    proc = _hold_lock_in_child(tmp_path, 5)
    try:
        with pytest.raises(sl.SessionBusyError, match="busy"):
            with sl.session_lock(0.6):
                pass
        assert sl.yield_requested() is True  # the holder was asked to yield
    finally:
        proc.kill()
        proc.wait()


def test_crashed_holder_never_wedges_the_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    proc = _hold_lock_in_child(tmp_path, 30)
    proc.kill()
    proc.wait()
    with sl.session_lock(0):
        pass


def test_default_wait_env_override(monkeypatch):
    monkeypatch.setenv("TG_SESSION_WAIT", "7")
    assert sl.default_wait() == 7.0
    monkeypatch.setenv("TG_SESSION_WAIT", "junk")
    assert sl.default_wait() == sl.DEFAULT_WAIT_SECONDS


def test_autosync_tick_skips_quietly_when_session_busy(monkeypatch):
    from tg_cli.cli import tg as tg_cli_mod

    async def _busy(**kwargs):
        assert kwargs["wait"] == 0
        assert kwargs["should_yield"] is sl.yield_requested
        raise sl.SessionBusyError("busy")

    monkeypatch.setattr(tg_cli_mod, "sync_all_dialogs", _busy)
    result = CliRunner().invoke(cli, ["autosync", "run"])
    assert result.exit_code == 0, result.output
    assert "skipping this tick" in result.output


@pytest.mark.asyncio
async def test_check_auth_reports_busy_with_cached_identity(tmp_path, monkeypatch):
    import json

    from tg_cli.client import check_auth

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    (tmp_path / "me.json").write_text(
        json.dumps({"id": 42, "username": "alice", "name": "Alice Smith"})
    )
    proc = _hold_lock_in_child(tmp_path, 5)
    try:
        info = await check_auth(wait=0)
    finally:
        proc.kill()
        proc.wait()
    assert info["busy"] is True
    assert info["authenticated"] is True
    assert info["id"] == 42 and info["first_name"] == "Alice"
    assert info["error"] is None
