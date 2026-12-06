"""Owned atomic runtime metadata; failures never echo private file contents."""
import json
import os
from pathlib import Path
import stat

from .fs_primitives import (
    atomic_write_text,
    create_private_dirs,
    read_fd_bounded,
    strict_json_loads,
)


def no_symlinks(path):
    path = Path(path).absolute()
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('RUNTIME_SYMLINK_REJECTED')
    return path


def private_directory(path):
    path = no_symlinks(path)
    create_private_dirs(path, mode=0o700)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('RUNTIME_DIRECTORY_REJECTED')
    return path


def private_bytes(path, limit=65536):
    path = no_symlinks(path)
    for attempt in range(3):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            # Atomic replacement can unlink the opened inode before fstat.
            if info.st_nlink == 0 and attempt < 2:
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                    or info.st_size > limit):
                raise ValueError('RUNTIME_METADATA_REJECTED')
            data = read_fd_bounded(fd, limit)
            after = os.fstat(fd)
            if (len(data) != info.st_size
                    or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                    != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)):
                raise ValueError('RUNTIME_METADATA_CHANGED')
            return data
        finally:
            os.close(fd)


def private_json(path, limit=65536):
    try:
        obj = strict_json_loads(private_bytes(path, limit))
        if not isinstance(obj, dict):
            raise ValueError()
        return obj
    except Exception:
        raise ValueError('RUNTIME_METADATA_REJECTED') from None


def atomic_text(path, text, *, sync_parent=False):
    path = no_symlinks(path)
    directory = private_directory(path.parent)
    if path.exists():
        private_bytes(path, 1024 * 1024)
    atomic_write_text(path, text, directory=directory, sync_parent=sync_parent)


def atomic_json(path, obj, *, sync_parent=False):
    atomic_text(
        path,
        json.dumps(obj, ensure_ascii=False, allow_nan=False) + '\n',
        sync_parent=sync_parent,
    )
