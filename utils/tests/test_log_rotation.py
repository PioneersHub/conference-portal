"""
Several server processes share each log file, and its midnight rotation must work for all of them.

Two handlers on one file stand in for two worker processes: each has its own open file and its own
rollover time, as separate processes do.
"""

import logging
import os
import stat
import time
from typing import TYPE_CHECKING

import pytest

from utils.log_rotation import SharedTimedRotatingFileHandler


if TYPE_CHECKING:
    from pathlib import Path


def _handler(path: Path) -> SharedTimedRotatingFileHandler:
    """
    Return a midnight handler on *path*.

    A test moves it past midnight with ``_midnight``.
    """
    handler = SharedTimedRotatingFileHandler(path, when="midnight", backupCount=3)
    handler.setFormatter(logging.Formatter("%(message)s"))
    return handler


def _midnight(*handlers: SharedTimedRotatingFileHandler) -> None:
    """Make the next record each handler writes the first one after midnight."""
    for handler in handlers:
        handler.rolloverAt = int(time.time()) - 1


def _emit(handler: SharedTimedRotatingFileHandler, message: str) -> None:
    handler.handle(logging.makeLogRecord({"msg": message, "levelno": logging.INFO}))
    handler.flush()


def _rotated(path: Path) -> list[Path]:
    return sorted(p for p in path.parent.iterdir() if p.name.startswith(f"{path.name}."))


def test_a_process_that_finds_the_file_rotated_writes_to_the_new_one(tmp_path: Path) -> None:
    """
    The second process logs into today's file, not into the file the first one just rotated.

    Python's handler sees the dated file already exists and skips its own rename, but kept writing
    to the file it had open, which by then was yesterday's: its whole day went to the wrong file.
    """
    path = tmp_path / "django.log"
    first, second = _handler(path), _handler(path)
    _emit(first, "yesterday, first")
    _emit(second, "yesterday, second")
    _midnight(first, second)

    _emit(first, "today, first")
    _emit(second, "today, second")
    first.close()
    second.close()

    assert path.read_text().splitlines() == ["today, first", "today, second"]
    [rotated] = [p for p in _rotated(path) if not p.name.endswith(".lock")]
    assert rotated.read_text().splitlines() == ["yesterday, first", "yesterday, second"]


def test_a_single_process_still_rotates(tmp_path: Path) -> None:
    """The ordinary case, one process alone, behaves as Python's own handler does."""
    path = tmp_path / "django.log"
    handler = _handler(path)
    _emit(handler, "before")
    _midnight(handler)

    _emit(handler, "after")
    handler.close()

    assert path.read_text().splitlines() == ["after"]
    assert [p.read_text() for p in _rotated(path) if not p.name.endswith(".lock")] == ["before\n"]


def test_the_lock_file_is_not_taken_for_an_old_log(tmp_path: Path) -> None:
    """Cleaning up old logs must never delete the lock the other processes rotate under."""
    path = tmp_path / "django.log"
    handler = _handler(path)
    _emit(handler, "x")
    _midnight(handler)
    _emit(handler, "y")

    assert str(tmp_path / "django.log.lock") not in handler.getFilesToDelete()
    handler.close()


@pytest.mark.parametrize("left_by_an_older_release", [False, True])
def test_only_the_owner_can_open_the_lock_file(
    tmp_path: Path, *, left_by_an_older_release: bool
) -> None:
    """Another account that can open the lock could hold it, and block every process at midnight."""
    path = tmp_path / "django.log"
    lock = tmp_path / "django.log.lock"
    if left_by_an_older_release:
        lock.touch()
        lock.chmod(0o640)
    handler = _handler(path)
    _emit(handler, "x")
    _midnight(handler)
    # Without a umask, so that a strict one on this machine cannot hide a mode that is too open
    previous_umask = os.umask(0)
    try:
        _emit(handler, "y")
    finally:
        os.umask(previous_umask)
    handler.close()

    assert stat.S_IMODE(lock.stat().st_mode) == 0o600  # noqa: PLR2004


def test_a_lock_whose_mode_cannot_change_does_not_stop_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mount that refuses the mode change must not cost the records written after midnight."""

    def refuse(descriptor: int, mode: int) -> None:
        raise PermissionError(descriptor, mode)

    monkeypatch.setattr("utils.log_rotation.os.fchmod", refuse)
    path = tmp_path / "django.log"
    handler = _handler(path)
    _emit(handler, "before")
    _midnight(handler)

    _emit(handler, "after")
    handler.close()

    assert path.read_text().splitlines() == ["after"]
