"""Low-level, zero-dependency OS/filesystem primitives for the War3 runtime.

This leaf module centralizes symlink-safe directory traversal, strict JSON
parsing, looped exact reads, atomic private writes, ``renameat2`` (with a
Linux ``syscall`` fallback for glibc < 2.28), ``prctl(PR_SET_PDEATHSIG)``, and
``/proc/<pid>/stat`` parsing so upper runtime modules stay acyclic and consistent.
"""
import ctypes
import errno
import json
import os
from pathlib import Path
import stat
import tempfile


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
_RENAME_NOREPLACE = 1
_PR_SET_PDEATHSIG = 1

# Linux syscall numbers for renameat2(2) when libc lacks the glibc >= 2.28 wrapper.
_SYS_RENAMEAT2 = {
    'x86_64': 316,
    'amd64': 316,
    'aarch64': 276,
    'arm64': 276,
    'i386': 353,
    'i686': 353,
}

_LIBC = ctypes.CDLL(None, use_errno=True)

_PRCTL = getattr(_LIBC, 'prctl', None)
if _PRCTL is not None:
    _PRCTL.argtypes = (ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)
    _PRCTL.restype = ctypes.c_int

_RENAMEAT2 = getattr(_LIBC, 'renameat2', None)
if _RENAMEAT2 is not None:
    _RENAMEAT2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    _RENAMEAT2.restype = ctypes.c_int

_SYSCALL = getattr(_LIBC, 'syscall', None)


def set_parent_death_signal(sig):
    """Call Linux prctl(PR_SET_PDEATHSIG, sig) with explicit ctypes ABI."""
    if _PRCTL is None:
        return -1
    return _PRCTL(_PR_SET_PDEATHSIG, int(sig), 0, 0, 0)


def rename_noreplace(dir_fd, source, target, *, target_dir_fd=None):
    """Atomically rename ``source`` to ``target`` failing with EEXIST if target exists."""
    dst_fd = dir_fd if target_dir_fd is None else target_dir_fd
    src_bytes = os.fsencode(source)
    dst_bytes = os.fsencode(target)
    if _RENAMEAT2 is not None:
        rc = _RENAMEAT2(dir_fd, src_bytes, dst_fd, dst_bytes, _RENAME_NOREPLACE)
    elif _SYSCALL is not None and os.uname().machine in _SYS_RENAMEAT2:
        nr = _SYS_RENAMEAT2[os.uname().machine]
        rc = int(_SYSCALL(
            ctypes.c_long(nr),
            ctypes.c_int(dir_fd),
            ctypes.c_char_p(src_bytes),
            ctypes.c_int(dst_fd),
            ctypes.c_char_p(dst_bytes),
            ctypes.c_uint(_RENAME_NOREPLACE),
        ))
    else:
        raise OSError(errno.ENOSYS, 'renameat2 unavailable')
    if rc != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def unique_pairs_hook(*, error=ValueError, message='duplicate field'):
    """Return an ``object_pairs_hook`` that rejects duplicate JSON object keys."""
    def _hook(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise error(message)
            result[key] = value
        return result
    return _hook


def strict_json_loads(raw, *, duplicate_message='duplicate field', constant_message='invalid constant'):
    """Parse UTF-8 JSON bytes/str rejecting duplicate keys and NaN/Infinity."""
    text = raw.decode('utf-8') if isinstance(raw, (bytes, bytearray)) else raw
    def _reject_constant(_value):
        raise ValueError(constant_message)
    return json.loads(
        text,
        object_pairs_hook=unique_pairs_hook(message=duplicate_message),
        parse_constant=_reject_constant,
    )


def open_dir_nofollow(
    path,
    *,
    error=ValueError,
    invalid_path_message='invalid directory path',
    invalid_text_message='path must be an absolute text path',
    mode_message='directory must be owned by the effective UID and mode 0700',
):
    """Walk an absolute directory path from '/' with O_NOFOLLOW and verify UID/0700."""
    path = os.fspath(path)
    if not isinstance(path, str) or not path.startswith('/') or '\0' in path:
        raise error(invalid_text_message)
    parts = path.split('/')[1:]
    if not parts or any(part in ('', '.', '..') for part in parts):
        raise error(invalid_path_message)
    fd = os.open('/', _DIR_FLAGS)
    try:
        for part in parts:
            new_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = new_fd
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise error(mode_message)
        return fd
    except BaseException:
        os.close(fd)
        raise


def check_dir_identity(
    path,
    held_fd,
    *,
    error=ValueError,
    replaced_message='directory was replaced',
    **open_kwargs,
):
    """Verify ``path`` still resolves to the exact (st_dev, st_ino) held by ``held_fd``."""
    current_fd = open_dir_nofollow(path, error=error, **open_kwargs)
    try:
        held, current = os.fstat(held_fd), os.fstat(current_fd)
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            raise error(replaced_message)
    finally:
        os.close(current_fd)


def sync_dir(path_or_fd):
    """fsync a directory path (with O_NOFOLLOW) or an already-open directory fd."""
    if isinstance(path_or_fd, int):
        os.fsync(path_or_fd)
        return
    fd = os.open(path_or_fd, _DIR_FLAGS)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_fd_bounded(fd, limit):
    """Read up to ``limit + 1`` bytes from ``fd``, looping past POSIX short reads."""
    chunks = []
    remaining = limit + 1
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b''.join(chunks)


def create_private_dirs(path, *, mode=0o700):
    """Create missing directories along ``path`` with explicit ``mode`` on every new component."""
    path = Path(path)
    missing = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, mode)
        except FileExistsError:
            pass
        else:
            os.chmod(directory, mode)


def read_proc_stat(pid, proc=Path('/proc')):
    """Parse Linux ``/proc/<pid>/stat`` safely even when comm contains ')' or spaces."""
    stat_path = Path(proc) / str(pid) / 'stat'
    with stat_path.open('r', encoding='utf-8', errors='replace') as source:
        text = source.read(65537)
    if len(text) > 65536:
        raise ValueError('PROCESS_STAT_INVALID')
    space = text.index(' ')
    if int(text[:space]) != int(pid):
        raise ValueError('PROCESS_STAT_INVALID')
    open_paren = text.index('(', space)
    close_paren = text.rindex(')')
    fields = text[close_paren + 2:].split()
    if len(fields) <= 19:
        raise ValueError('PROCESS_STAT_INVALID')
    return {
        'pid': int(pid),
        'name': text[open_paren + 1:close_paren],
        'state': fields[0],
        'ppid': int(fields[1]),
        'pgid': int(fields[2]),
        'start_ticks': int(fields[19]),
    }


def atomic_write_text(path, text, *, directory, sync_parent=False):
    """Atomically write a private 0600 UTF-8 text file via temp+fsync+replace."""
    fd, temp = tempfile.mkstemp(prefix='.' + Path(path).name + '.', dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
        if sync_parent:
            sync_dir(directory)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
