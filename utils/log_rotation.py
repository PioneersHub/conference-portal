"""
A midnight-rotating log file that several server processes can share.

The app runs as several worker processes, and every one of them writes the same three log files.
Python's ``TimedRotatingFileHandler`` assumes it is the only writer. At midnight each process
rotates on its own: the first renames ``django.log`` to the dated name, and a later one finds that
name taken, skips its rename, but keeps writing to the file it already had open, which is now the
dated one. Its records for the whole new day land in yesterday's file. Two processes rotating at the
same instant can also both rename, and the second rename replaces the first one's dated file.
"""

import fcntl
import os
from contextlib import contextmanager, suppress
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterator


class SharedTimedRotatingFileHandler(TimedRotatingFileHandler):
    """
    Rotate under a lock that all processes share, then follow the file that is current.

    The lock is a file next to the log, held with ``flock`` only while one process rotates, so the
    check for an existing dated file and the rename happen as one step. After rotating, or after
    finding the rotation done, a process reopens the log if its open file is no longer the one at
    the log's path.
    """

    def doRollover(self) -> None:  # noqa: N802  # the name the logging module calls
        """Rotate once across all processes, and make sure this one writes to the new file."""
        with _exclusive_lock(f"{self.baseFilename}.lock"):
            super().doRollover()
        self._follow_current_file()

    def _follow_current_file(self) -> None:
        """Reopen the log if the open file is not the one at the log's path any more."""
        if self.stream is None:
            return
        opened = os.fstat(self.stream.fileno())
        try:
            current = Path(self.baseFilename).stat()
        except FileNotFoundError:
            current = None
        if current is None or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            self.stream.close()
            self.stream = self._open()


@contextmanager
def _exclusive_lock(path: str) -> Iterator[None]:
    """Hold an exclusive ``flock`` on *path*, creating it if needed, for the ``with`` block."""
    # Owner only: the server processes and the management commands that log here share one user.
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        # The mode above counts only for a new file, and older releases made it group-readable.
        # Some bind mounts refuse the change. An error here would stop the rotation, and the handler
        # would then lose every later record, which is far worse than a lock that is too open.
        with suppress(OSError):
            os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)  # closing the descriptor also releases the lock
