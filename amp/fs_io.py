"""Shared private file I/O, renameat2, strict JSON and ephemeral Docker cleanup for AMP helpers.

Designed to work both as ``amp.fs_io`` in a source checkout and as a flat
sibling module ``fs_io`` inside ``<instance>/control/``.
"""
import ctypes
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile


_SYS_RENAMEAT2 = {
    "x86_64": 316,
    "amd64": 316,
    "aarch64": 276,
    "arm64": 276,
    "i386": 353,
    "i686": 353,
}

_LIBC = ctypes.CDLL(None, use_errno=True)
_RENAMEAT2 = getattr(_LIBC, "renameat2", None)
if _RENAMEAT2 is not None:
    _RENAMEAT2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    _RENAMEAT2.restype = ctypes.c_int
_SYSCALL = getattr(_LIBC, "syscall", None)


def renameat2_paths(src, dst, flags, *, error_message="renameat2 rejected"):
    """Linux renameat2(AT_FDCWD, src, AT_FDCWD, dst, flags) with glibc < 2.28 syscall fallback."""
    src_bytes = os.fsencode(src)
    dst_bytes = os.fsencode(dst)
    if _RENAMEAT2 is not None:
        rc = _RENAMEAT2(-100, src_bytes, -100, dst_bytes, flags)
    elif _SYSCALL is not None and os.uname().machine in _SYS_RENAMEAT2:
        nr = _SYS_RENAMEAT2[os.uname().machine]
        rc = int(_SYSCALL(
            ctypes.c_long(nr),
            ctypes.c_int(-100),
            ctypes.c_char_p(src_bytes),
            ctypes.c_int(-100),
            ctypes.c_char_p(dst_bytes),
            ctypes.c_uint(flags),
        ))
    else:
        raise OSError(errno.ENOSYS, error_message)
    if rc != 0:
        raise OSError(ctypes.get_errno(), error_message)


def strict_json_loads(data, *, duplicate_message="duplicate JSON key", constant_message="non-finite JSON value"):
    """Parse JSON bytes/str rejecting duplicate object keys and NaN/Infinity."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(duplicate_message)
            result[key] = value
        return result

    def constant(_value):
        raise ValueError(constant_message)

    return json.loads(data, object_pairs_hook=pairs, parse_constant=constant)


def read_fd_bounded(fd, limit):
    """Read up to ``limit + 1`` bytes from ``fd``, looping past POSIX short reads."""
    chunks = []
    remaining = limit + 1
    while remaining > 0:
        part = os.read(fd, remaining)
        if not part:
            break
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def atomic_write_bytes(path, data, *, mode=0o600, prefix=".war3-tmp-", sync_parent=False):
    """Atomically write bytes to a private file via mkstemp + fsync + replace."""
    path = Path(path)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("symlinked private destination rejected")
    fd, temporary = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            os.fchmod(output.fileno(), mode)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        if sync_parent:
            dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_write_json(path, value, *, indent=2, sort_keys=True, sync_parent=False):
    """Atomically write a private 0600 JSON document."""
    payload = (json.dumps(value, indent=indent, sort_keys=sort_keys, allow_nan=False) + "\n").encode("utf-8")
    atomic_write_bytes(path, payload, mode=0o600, prefix=".war3-json-", sync_parent=sync_parent)


def cleanup_ephemeral_containers(docker_cmd, names, *, env, timeout=10, run=None):
    """Best-effort cleanup for ephemeral helper containers in ``finally:`` blocks.

    Never masks a primary exception or fails a completed operation if Docker is
    briefly slow to answer ``rm --force``.
    """
    clean = [name for name in names if name]
    if not clean:
        return
    runner = run or subprocess.run
    try:
        runner(
            [*docker_cmd, "rm", "--force", *clean],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        pass
