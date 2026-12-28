"""Private files shared by the desktop login, installer and audit log."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile


def _secure_fd(fd: int, *, directory: bool = False) -> None:
    info = os.fstat(fd)
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("invalid private directory")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("invalid private file")
    if os.name == "posix":
        if info.st_uid != os.getuid():
            raise OSError("invalid owner")
        expected = 0o700 if directory else 0o600
        if stat.S_IMODE(info.st_mode) != expected:
            os.fchmod(fd, expected)


def private_directory(path: Path, *, create: bool) -> None:
    """For the dedicated app directory only, never a caller's working directory."""
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _secure_fd(fd, directory=True)
        finally:
            os.close(fd)
    elif not path.is_dir() or path.is_symlink() or path.is_junction():
        raise OSError("invalid private directory")


def open_private(path: str, flags: int) -> int:
    if os.name != "posix" and Path(path).is_symlink():
        raise OSError("invalid private file")
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        _secure_fd(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def atomic_write(path: Path, data: bytes) -> None:
    """Stage in the destination directory. A failed write leaves the old file in place."""
    if path.is_symlink():
        raise OSError("invalid private destination")
    with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        f.close()
        os.replace(f.name, path)
