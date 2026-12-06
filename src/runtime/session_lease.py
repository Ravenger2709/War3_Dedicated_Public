"""Opt-in exclusive ownership of one private cursor and journal session.

Only cooperating versions of this runtime are fenced. A trusted supervisor
must create a fresh session root, keep it private, and never rename or mutate
its marker. This is not a sandbox against other processes of the same UID.
"""
import fcntl
import os
import re
import secrets
import stat
import threading
from pathlib import Path

from .files import atomic_json, private_json
from .fs_primitives import check_dir_identity, open_dir_nofollow, sync_dir


class SessionLeaseError(RuntimeError):
    pass


def _open_directory(path):
    return open_dir_nofollow(
        path,
        error=RuntimeError,
        invalid_text_message='journal path must be an absolute text path',
        invalid_path_message='invalid journal directory path',
        mode_message='journal directory must be owned by the effective UID and mode 0700',
    )


def _check_directory(path, held_fd):
    check_dir_identity(
        path,
        held_fd,
        error=RuntimeError,
        replaced_message='journal directory was replaced',
        invalid_text_message='journal path must be an absolute text path',
        invalid_path_message='invalid journal directory path',
        mode_message='journal directory must be owned by the effective UID and mode 0700',
    )


_MARKER = '.phase4-managed-session'
_CONTENTS = b'phase4-managed-session-v1\n'
_CATALOG = '.phase4-journals.json'
_LOCK = re.compile(r'lock:[ \t]+[0-9]+:[ \t]+FLOCK[ \t]+ADVISORY[ \t]+WRITE[ \t]+'
                   r'([0-9]+)[ \t]+([0-9a-f]{1,8}):([0-9a-f]{1,8}):([0-9]+)[ \t]+0[ \t]+EOF')


def _btrfs_mount_device(fdinfo):
    ids = [line.partition(':')[2].strip() for line in fdinfo if line.startswith('mnt_id:')]
    if len(ids) != 1 or re.fullmatch(r'[1-9][0-9]{0,9}', ids[0]) is None:
        return None
    mount_id = int(ids[0])
    device = None
    with open('/proc/self/mountinfo', encoding='ascii', errors='surrogateescape') as source:
        for line in source:
            fields = line.split(None, 1)
            if (not fields or re.fullmatch(r'[0-9]{1,10}', fields[0]) is None
                    or int(fields[0]) != mount_id):
                continue
            before, separator, after = line.partition(' - ')
            mount, filesystem = before.split(), after.split()
            if (device is not None or not separator or len(mount) < 6
                    or len(filesystem) != 3 or filesystem[0] != 'btrfs'
                    or re.fullmatch(r'[1-9][0-9]{0,9}', mount[1]) is None
                    or not mount[3].startswith('/') or not mount[4].startswith('/')
                    or mount[5].split(',', 1)[0] not in ('ro', 'rw')
                    or filesystem[2].split(',', 1)[0] not in ('ro', 'rw')):
                return None
            numbers = re.fullmatch(r'([0-9]{1,10}):([0-9]{1,10})', mount[2])
            if numbers is None:
                return None
            device = tuple(map(int, numbers.groups()))
    return device


def _marker(root):
    try:
        fd = os.open(root / _MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or os.read(fd, len(_CONTENTS) + 1) != _CONTENTS):
            raise SessionLeaseError('invalid managed session marker')
        return True
    finally:
        os.close(fd)


class SessionLease:
    """One nonblocking flock held for the complete supervisor session."""
    def __init__(self, root, *, enabled=False):
        if enabled is not True:
            raise SessionLeaseError('managed session feature disabled')
        self.root = Path(os.path.abspath(os.fspath(root)))
        self.journal = self.root / 'journal'
        self.cursor = self.root / 'cursor.json'
        self.owner_pid = os.getpid()
        self.owner_thread = threading.get_ident()
        self.cursor_claimed = False
        self._native_reader = None
        self._reader_claimed = False
        self._native_generation = None
        self.fd = _open_directory(str(self.root))
        self.journal_fd = None
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not _marker(self.root):
                raise SessionLeaseError('session marker missing')
            self._catalog = self._read_catalog()
            self.journal = self.root / self._catalog['journals'][-1]['name']
            self.journal_fd = _open_directory(str(self.journal))
            self.check()
        except BaseException:
            self.close()
            raise

    @classmethod
    def create(cls, root, *, enabled=False):
        """Create a new empty, private, supervisor-owned session root."""
        if enabled is not True:
            raise SessionLeaseError('managed session feature disabled')
        root = Path(os.path.abspath(os.fspath(root)))
        os.mkdir(root, 0o700)
        root_fd = _open_directory(str(root))
        try:
            os.mkdir('journal', 0o700, dir_fd=root_fd)
            fd = os.open(_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=root_fd)
            try:
                os.fchmod(fd, 0o600)
                if os.write(fd, _CONTENTS) != len(_CONTENTS):
                    raise OSError('short session marker write')
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(root_fd)
            parent_fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        finally:
            os.close(root_fd)
        return cls(root, enabled=True)

    def _read_catalog(self):
        """Read all retained journal identities; unlisted directories block use."""
        catalog_path = self.root / _CATALOG
        if not catalog_path.exists() and not catalog_path.is_symlink():
            info = os.stat('journal', dir_fd=self.fd, follow_symlinks=False)
            value = {'version': 1, 'journals': [{'name':'journal', 'device':info.st_dev, 'inode':info.st_ino}]}
        else:
            value = private_json(catalog_path, limit=131072)
        if (type(value) is not dict or set(value) != {'version','journals'}
                or type(value['version']) is not int or value['version'] != 1
                or type(value['journals']) is not list or not 1 <= len(value['journals']) <= 1024):
            raise SessionLeaseError('journal catalog rejected')
        names = set()
        for index, entry in enumerate(value['journals']):
            if (type(entry) is not dict or set(entry) != {'name','device','inode'}
                    or type(entry['name']) is not str
                    or (entry['name'] != 'journal' if index == 0 else
                        re.fullmatch(r'journal-[0-9a-f]{32}',entry['name']) is None)
                    or entry['name'] in names or type(entry['device']) is not int or entry['device'] < 0
                    or type(entry['inode']) is not int or entry['inode'] <= 0):
                raise SessionLeaseError('journal catalog rejected')
            names.add(entry['name'])
            try:
                info = os.stat(entry['name'], dir_fd=self.fd, follow_symlinks=False)
            except OSError as exc:
                raise SessionLeaseError('retained journal identity changed') from exc
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o700
                    or (info.st_dev, info.st_ino) != (entry['device'], entry['inode'])):
                raise SessionLeaseError('retained journal identity changed')
        disk_names = {name for name in os.listdir(self.fd) if name == 'journal' or name.startswith('journal-')}
        if disk_names != names:
            raise SessionLeaseError('unlisted journal directory')
        return value

    @property
    def native_reader(self):
        return self._native_reader

    @property
    def native_generation(self):
        return self._native_generation

    @property
    def journal_count(self):
        return len(self._catalog['journals'])

    def claim_reader(self):
        self.check()
        if self._reader_claimed or any(name.startswith(('session-', '.session-'))
                                       for name in os.listdir(self.journal_fd)):
            return False
        self._reader_claimed = True
        return True

    def bind_reader(self, reader, generation):
        self._native_reader = reader
        self._native_generation = generation

    def advance_journal(self):
        return self._advance_journal()

    def _advance_journal(self):
        """Publish a fresh journal slot after the caller verified handoff."""
        self.check()
        if len(self._catalog['journals']) >= 1024:
            raise SessionLeaseError('journal catalog full')
        name = 'journal-' + secrets.token_hex(16)
        os.mkdir(name, 0o700, dir_fd=self.fd)
        new_fd = None
        try:
            os.fsync(self.fd)
            new_fd = _open_directory(str(self.root / name))
            info = os.fstat(new_fd)
            catalog = {'version': 1, 'journals': self._catalog['journals'] +
                       [{'name': name, 'device': info.st_dev, 'inode': info.st_ino}]}
            atomic_json(self.root / _CATALOG, catalog)
            os.fsync(self.fd)
            old_fd = self.journal_fd
            old_reader = self._native_reader
            self._catalog = catalog
            self.journal = self.root / name
            self.journal_fd = new_fd
            new_fd = None
            self._native_reader = None
            self._native_generation = None
            self._reader_claimed = False
            if old_reader is not None:
                try:
                    old_reader.close()
                except OSError:
                    pass
            os.close(old_fd)
            self.check()
            return self.journal
        finally:
            if new_fd is not None:
                os.close(new_fd)

    def check(self, journal=None, cursor=None):
        if self.fd is None or self.journal_fd is None or self.owner_pid != os.getpid() or self.owner_thread != threading.get_ident():
            raise SessionLeaseError('lease unavailable or inherited across fork')
        try:
            info = os.fstat(self.fd)
            with open(f'/proc/self/fdinfo/{self.fd}', encoding='ascii') as source:
                lines = source.read(65537)
            if len(lines) > 65536:
                raise SessionLeaseError('lease fdinfo too large')
            fdinfo = lines.splitlines()
            devices = [(int(match[2], 16), int(match[3], 16)) for line in fdinfo
                       if (match := _LOCK.fullmatch(line)) is not None
                       and match[1] == str(self.owner_pid) and match[4] == str(info.st_ino)]
            device = (os.major(info.st_dev), os.minor(info.st_dev))
            # Btrfs may expose a subvolume device in fstat while fdinfo's
            # lock reports the mount superblock device. Use this FD's mount ID.
            if device not in devices and (len(devices) != 1 or devices[0] != _btrfs_mount_device(fdinfo)):
                raise SessionLeaseError('lease lock not held by this descriptor')
            _check_directory(str(self.root), self.fd)
            if self._read_catalog() != self._catalog:
                raise SessionLeaseError('journal catalog changed')
            _check_directory(str(self.journal), self.journal_fd)
            if not _marker(self.root):
                raise SessionLeaseError('session marker missing')
            if journal is not None and Path(os.path.abspath(os.fspath(journal))) != self.journal:
                raise SessionLeaseError('journal outside session')
            if cursor is not None and Path(os.path.abspath(os.fspath(cursor))) != self.cursor:
                raise SessionLeaseError('cursor outside session')
        except (OSError, RuntimeError, ValueError, UnicodeError) as exc:
            if isinstance(exc, SessionLeaseError):
                raise
            raise SessionLeaseError('session identity unavailable') from exc

    def require_native(self, generation):
        self.check()
        if self._native_reader is None or self._native_generation != generation:
            raise SessionLeaseError('durable native session binding required')
        self._native_reader._verify()

    def close(self):
        if self.journal_fd is not None:
            os.close(self.journal_fd)
            self.journal_fd = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        self.check()
        return self

    def __exit__(self, *_):
        self.close()


def require_cursor(path, lease):
    path = Path(os.path.abspath(os.fspath(path)))
    if lease is not None:
        if type(lease) is not SessionLease:
            raise SessionLeaseError('invalid lease')
        lease.check(cursor=path)
    elif _marker(path.parent):
        raise SessionLeaseError('managed cursor requires lease')


def require_journal(path, lease):
    path = Path(os.path.abspath(os.fspath(path)))
    if lease is not None:
        if type(lease) is not SessionLease:
            raise SessionLeaseError('invalid lease')
        lease.check(journal=path)
    elif _marker(path.parent):
        raise SessionLeaseError('managed journal requires lease')
