"""Linux child identity and explicitly *unverified* journal observations.

These primitives do not prove which GHost generation wrote which journal, do
not provide a cursor/marker/scan lease, and MUST NOT authorize reconciliation.
The existing fail-closed reconciliation entry point remains unchanged.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import errno
import fcntl
import json
import os
import re
import secrets
import select
import signal
import subprocess
import threading
import time

from .fs_primitives import read_proc_stat, rename_noreplace
from .lifecycle import _check_directory, _open_directory


class ProcessOwnershipError(RuntimeError):
    """The exact owned-child or observation proof could not be established."""


class ChildWaitAuthorityError(ProcessOwnershipError):
    """The legacy child can no longer be waited on or signalled safely."""


@dataclass(frozen=True)
class ProcessIdentity:
    boot_id: str
    observer_pid_namespace_device: int
    observer_pid_namespace_inode: int
    pid: int
    start_ticks: int
    uid: int


def _valid_identity(identity):
    return (type(identity) is ProcessIdentity
            and isinstance(identity.boot_id, str)
            and re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', identity.boot_id) is not None
            and all(type(value) is int and value >= 0 for value in
                    (identity.observer_pid_namespace_device, identity.observer_pid_namespace_inode, identity.uid))
            and identity.observer_pid_namespace_inode > 0 and type(identity.pid) is int and identity.pid > 0
            and type(identity.start_ticks) is int and identity.start_ticks > 0)


def _boot_id():
    with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as source:
        value = source.read(64).strip()
    if re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', value) is None:
        raise ProcessOwnershipError('BOOT_ID_UNAVAILABLE')
    return value


def _namespace():
    info = os.stat('/proc/self/ns/pid')
    return info.st_dev, info.st_ino


def _process(pid, *, proc_fd=None):
    # The kernel stat format encloses comm in parentheses; it may contain ')'.
    # This is metadata only, not cmdline, environment, process memory or logs.
    path = f'/proc/{pid}' if proc_fd is None else proc_fd
    try:
        if proc_fd is None:
            row = read_proc_stat(pid)
            ppid, start = row['ppid'], row['start_ticks']
        else:
            fd = os.open('stat', os.O_RDONLY | os.O_CLOEXEC, dir_fd=proc_fd)
            with os.fdopen(fd, encoding='utf-8', errors='replace') as source:
                text = source.read(65537)
            if len(text) > 65536:
                raise ProcessOwnershipError('PROCESS_STAT_INVALID')
            end = text.rfind(')')
            if end < 2:
                raise ValueError('missing comm')
            fields = text[end + 2:].split()
            ppid, start = int(fields[1]), int(fields[19])
        if start <= 0:
            raise ValueError('invalid starttime')
    except (ValueError, IndexError) as exc:
        raise ProcessOwnershipError('PROCESS_STAT_INVALID') from exc
    return ppid, start, os.stat(path).st_uid


def check_cycle_kernel_support():
    """Preflight Linux kernel capabilities needed for cycle child ownership & sealing."""
    if not hasattr(os, 'pidfd_open') or not hasattr(os, 'P_PIDFD'):
        raise ProcessOwnershipError('OWNED_CHILD_UNAVAILABLE')
    if not hasattr(os, 'memfd_create') or not hasattr(os, 'MFD_ALLOW_SEALING'):
        raise ProcessOwnershipError('PRELOAD_MEMFD_UNAVAILABLE')
    fd = None
    try:
        fd = os.pidfd_open(os.getpid(), 0)
    except OSError as exc:
        if exc.errno != errno.ENOSYS or not hasattr(os, 'waitid') or not hasattr(os, 'P_PID'):
            raise ProcessOwnershipError('OWNED_CHILD_UNAVAILABLE') from exc
    finally:
        if fd is not None:
            os.close(fd)
    mfd = None
    try:
        mfd = os.memfd_create('war3-preflight', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    except OSError as exc:
        raise ProcessOwnershipError('PRELOAD_MEMFD_UNAVAILABLE') from exc
    finally:
        if mfd is not None:
            os.close(mfd)


def _identity(pid, *, proc_fd=None):
    boot = _boot_id()
    ns_dev, ns_ino = _namespace()
    ppid, start, uid = _process(pid, proc_fd=proc_fd)
    return ProcessIdentity(boot, ns_dev, ns_ino, pid, start, uid), ppid


class OwnedChild:
    """Ownership of a still-running direct child of this Python process.

    The default is a retained pidfd. On ENOSYS, exclusive_wait may be asserted
    only by the trusted creator of a private Popen with sole wait authority.
    That caller must exclude raw waiters and SIGCHLD auto-reaping in the parent.
    Popen's wait lock fences its own reapers during each fallback operation.
    A direct child retains its PID until reaped. This proves the child lifetime
    only. Native stdout and journal binding require separate checks.
    """
    def __init__(self, child, *, exclusive_wait=False):
        if type(child) is not subprocess.Popen or not hasattr(os, 'pidfd_open') or not hasattr(os, 'P_PIDFD'):
            raise ProcessOwnershipError('OWNED_CHILD_UNAVAILABLE')
        if type(child.pid) is not int or child.pid <= 0 or child.returncode is not None:
            raise ProcessOwnershipError('OWNED_CHILD_UNAVAILABLE')
        self.child = child
        self.fd = None
        self.uses_waitid = False
        self._proc_fd = None
        self._verified_exit = None
        self._wait_lock = threading.RLock()
        try:
            try:
                self.fd = os.pidfd_open(child.pid, 0)
            except OSError as exc:
                if exc.errno != errno.ENOSYS or exclusive_wait is not True:
                    raise
                self.uses_waitid = True
                try:
                    self._capture_waitid_child()
                except ChildWaitAuthorityError:
                    raise
                except Exception as error:
                    raise ChildWaitAuthorityError('CHILD_WAIT_UNAVAILABLE') from error
                return
            first, parent = _identity(child.pid)
            if parent != os.getpid() or first.uid != os.geteuid():
                raise ProcessOwnershipError('NOT_OWNED_CHILD')
            self._assert_unreaped_running()
            second, parent2 = _identity(child.pid)
            if first != second or parent2 != parent:
                raise ProcessOwnershipError('CHILD_IDENTITY_CHANGED')
            self.identity = first
        except (OSError, ChildProcessError, ProcessOwnershipError) as exc:
            self.close()
            if isinstance(exc, ProcessOwnershipError):
                raise
            raise ProcessOwnershipError('OWNED_CHILD_UNAVAILABLE') from exc

    def _capture_waitid_child(self):
        self._pid = self.child.pid
        self._popen_wait_lock = getattr(self.child, '_waitpid_lock', None)
        if (type(self._popen_wait_lock) is not type(threading.Lock())
                or not hasattr(os, 'waitid') or not hasattr(os, 'P_PID')
                or os.readlink('/proc/self') != str(os.getpid())):
            raise ChildWaitAuthorityError('CHILD_WAIT_UNAVAILABLE')
        self._proc_fd = os.open(f'/proc/{self._pid}', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with self._waitid_authority():
            self.identity, parent = _identity(self._pid, proc_fd=self._proc_fd)
            ns = os.stat('ns/pid', dir_fd=self._proc_fd)
            if (parent != os.getpid() or self.identity.uid != os.geteuid()
                    or (ns.st_dev, ns.st_ino) != (self.identity.observer_pid_namespace_device,
                                                  self.identity.observer_pid_namespace_inode)):
                raise ChildWaitAuthorityError('NOT_OWNED_CHILD')
            if self._observe_waitid() is not None:
                raise ChildWaitAuthorityError('CHILD_ALREADY_EXITED')

    @contextmanager
    def _waitid_authority(self):
        with self._wait_lock:
            try:
                lock = self._popen_wait_lock
                if (self._proc_fd is None or self.child._waitpid_lock is not lock
                        or not lock.acquire(blocking=False)):
                    raise ChildWaitAuthorityError('CHILD_WAIT_UNAVAILABLE')
                try:
                    if (self.child.pid != self._pid or self.child.returncode is not None
                            or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL):
                        raise ChildWaitAuthorityError('CHILD_WAIT_UNAVAILABLE')
                    yield
                finally:
                    lock.release()
            except Exception as exc:
                # Never resume using a numeric PID after an ambiguous observation.
                self.close()
                if isinstance(exc, ChildWaitAuthorityError):
                    raise
                raise ChildWaitAuthorityError('CHILD_WAIT_UNAVAILABLE') from exc

    def _observe_waitid(self):
        # The retained proc directory refers to the original task even if its
        # numeric PID has since been reused. Bracket the kernel's wait check.
        current, parent = _identity(self._pid, proc_fd=self._proc_fd)
        result = os.waitid(os.P_PID, self._pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        after, parent_after = _identity(self._pid, proc_fd=self._proc_fd)
        if (current != self.identity or after != current or parent != os.getpid() or parent_after != parent
                or (result is not None and result.si_pid != self._pid)):
            raise ChildWaitAuthorityError('CHILD_IDENTITY_CHANGED')
        return result

    def signal_owned_group(self, sig):
        """Signal the legacy child's group while its direct child pins the PID."""
        if not self.uses_waitid:
            raise ProcessOwnershipError('CHILD_WAIT_UNAVAILABLE')
        with self._waitid_authority():
            self._observe_waitid()
            if os.getpgid(self._pid) != self._pid or os.getsid(self._pid) != self._pid:
                raise ChildWaitAuthorityError('CYCLE_PROCESS_GROUP_UNVERIFIED')
            self._observe_waitid()
            try:
                os.killpg(self._pid, sig)
            except ProcessLookupError:
                pass

    def _assert_unreaped_running(self):
        try:
            info = os.waitid(os.P_PIDFD, self.fd, os.WEXITED | os.WNOWAIT | os.WNOHANG)
        except (OSError, ChildProcessError) as exc:
            raise ProcessOwnershipError('CHILD_WAIT_UNAVAILABLE') from exc
        if info is not None:
            raise ProcessOwnershipError('CHILD_ALREADY_EXITED')

    def is_running(self):
        """Observe this child without reaping or asserting a verified exit.

        A return code alone cannot establish the handoff capability. On the
        legacy path another Popen reaper also invalidates liveness evidence.
        """
        with self._wait_lock:
            if self.uses_waitid:
                if self._verified_exit is not None:
                    return False
                with self._waitid_authority():
                    return self._observe_waitid() is None
            if self._verified_exit is not None or self.child.returncode is not None:
                return False
            if self.fd is None or self.child.pid != self.identity.pid:
                raise ProcessOwnershipError('CHILD_IDENTITY_CHANGED')
            try:
                result = os.waitid(os.P_PIDFD, self.fd, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except (OSError, ChildProcessError) as exc:
                raise ProcessOwnershipError('CHILD_WAIT_UNAVAILABLE') from exc
            if result is not None and result.si_pid != self.identity.pid:
                raise ProcessOwnershipError('CHILD_IDENTITY_CHANGED')
            return result is None

    def verify_running(self):
        if self.uses_waitid:
            with self._waitid_authority():
                if self._observe_waitid() is not None:
                    raise ProcessOwnershipError('CHILD_ALREADY_EXITED')
            return
        with self._wait_lock:
            if self.fd is None or self.child.pid != self.identity.pid:
                raise ProcessOwnershipError('CHILD_IDENTITY_CHANGED')
            self._assert_unreaped_running()
            try:
                current, parent = _identity(self.identity.pid)
            except (OSError, ProcessOwnershipError) as exc:
                raise ProcessOwnershipError('CHILD_IDENTITY_UNAVAILABLE') from exc
            if current != self.identity or parent != os.getpid():
                raise ProcessOwnershipError('CHILD_IDENTITY_CHANGED')
            self._assert_unreaped_running()

    @property
    def verified_exit(self):
        """Return (ProcessIdentity, returncode) once wait() has verified exit, else None."""
        with self._wait_lock:
            return self._verified_exit

    def wait(self, timeout=None):
        """Reap and verify this unreaped child."""
        if self.uses_waitid:
            return self._wait_legacy(timeout)
        with self._wait_lock:
            if self.fd is None or self.child.pid != self.identity.pid:
                raise ProcessOwnershipError('CHILD_IDENTITY_CHANGED')
            fd = self.fd
        poller = select.poll()
        poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        if timeout is None:
            poll_ms = None
        elif timeout <= 0:
            poll_ms = 0
        else:
            poll_ms = max(1, int(timeout * 1000))
        events = poller.poll(poll_ms)
        if not events:
            raise TimeoutError('CHILD_STILL_RUNNING')
        if any(mask & select.POLLNVAL for _, mask in events):
            raise ProcessOwnershipError('CHILD_WAIT_UNAVAILABLE')
        try:
            with self._wait_lock:
                if self.fd is None or self.child.pid != self.identity.pid:
                    raise ProcessOwnershipError('CHILD_IDENTITY_CHANGED')
                info = os.waitid(os.P_PIDFD, self.fd, os.WEXITED | os.WNOWAIT | os.WNOHANG)
                if info is None or info.si_pid != self.identity.pid:
                    raise ProcessOwnershipError('CHILD_WAIT_UNAVAILABLE')
                if info.si_code == os.CLD_EXITED:
                    expected = info.si_status
                elif info.si_code in (os.CLD_KILLED, os.CLD_DUMPED):
                    expected = -info.si_status
                else:
                    raise ProcessOwnershipError('CHILD_WAIT_UNAVAILABLE')
                actual = self.child.wait(timeout=0)
                if actual != expected:
                    raise ProcessOwnershipError('CHILD_EXIT_STATUS_MISMATCH')
                self._verified_exit = (self.identity, actual)
                return actual
        except (OSError, ChildProcessError, subprocess.TimeoutExpired) as exc:
            raise ProcessOwnershipError('CHILD_WAIT_UNAVAILABLE') from exc

    def _wait_legacy(self, timeout):
        deadline = None if timeout is None else time.monotonic() + max(0, int(timeout * 1000)) / 1000
        while True:
            with self._waitid_authority():
                info = self._observe_waitid()
                if info is not None:
                    if info.si_code == os.CLD_EXITED:
                        actual = info.si_status
                    elif info.si_code in (os.CLD_KILLED, os.CLD_DUMPED):
                        actual = -info.si_status
                    else:
                        raise ChildWaitAuthorityError('CHILD_WAIT_UNAVAILABLE')
                    # Popen.wait can synthesize a zero status on ECHILD. Require
                    # the kernel to return the same child and status on reap.
                    if os.waitid(os.P_PID, self._pid, os.WEXITED | os.WNOHANG) != info:
                        raise ChildWaitAuthorityError('CHILD_WAIT_UNAVAILABLE')
                    self.child.returncode = actual
                    self._verified_exit = (self.identity, actual)
                    return actual
            remaining = .02 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('CHILD_STILL_RUNNING')
            time.sleep(min(.02, remaining))

    def close(self):
        with self._wait_lock:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            if self._proc_fd is not None:
                os.close(self._proc_fd)
                self._proc_fd = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def inspect_saved_identity(identity):
    """Return diagnostic visibility only, never authorization to reconcile.

    An absent PID can also mean visibility/namespace/permission ambiguity.
    A reused PID identifies a different process, not the writer of a generation.
    """
    if not _valid_identity(identity):
        raise ProcessOwnershipError('IDENTITY_INVALID')
    try:
        boot, ns = _boot_id(), _namespace()
        if boot != identity.boot_id:
            return 'different_boot_unverified'
        if ns != (identity.observer_pid_namespace_device, identity.observer_pid_namespace_inode):
            return 'different_namespace_unverified'
        try:
            current, _ = _identity(identity.pid)
        except FileNotFoundError:
            return 'absent_unverified'
        if current == identity:
            return 'same_identity_visible'
        return 'pid_reused_or_identity_changed'
    except (OSError, ProcessOwnershipError):
        return 'visibility_ambiguous'


def write_unverified_observation(child, journal, reported_generation):
    """Durably write diagnostic metadata; this is explicitly *not* a binding.

    A caller-reported generation is not authenticated by Popen, pidfd or a
    directory inode. The record cannot be used to clear a reservation. Locking
    the journal during this write does not fence cursor or marker writers.
    """
    if not isinstance(child, OwnedChild) or not isinstance(reported_generation, str) or re.fullmatch(r'[0-9a-f]{32}', reported_generation) is None:
        raise ProcessOwnershipError('OBSERVATION_INVALID')
    if child.uses_waitid:
        raise ProcessOwnershipError('OBSERVATION_INVALID')
    child.verify_running()
    directory = os.fspath(journal)
    fd = _open_directory(directory)
    temporary = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ProcessOwnershipError('JOURNAL_BUSY') from exc
        _check_directory(directory, fd)
        info = os.fstat(fd)
        record = {'version': 1, 'kind': 'unverified_process_observation',
                  'verified_binding': False, 'reported_session_generation': reported_generation,
                  'process': asdict(child.identity),
                  'journal': {'device': info.st_dev, 'inode': info.st_ino}}
        data = (json.dumps(record, separators=(',', ':'), sort_keys=True) + '\n').encode('ascii')
        token = secrets.token_hex(16)
        temporary = '.observation-' + token + '.tmp'
        name = 'unverified-observation-' + token + '.json'
        out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        try:
            os.fchmod(out, 0o600)
            remaining = memoryview(data)
            while remaining:
                count = os.write(out, remaining)
                if count <= 0:
                    raise OSError('short observation write')
                remaining = remaining[count:]
            os.fsync(out)
        finally:
            os.close(out)
        child.verify_running()
        _check_directory(directory, fd)
        rename_noreplace(fd, temporary, name)
        temporary = None
        os.fsync(fd)
        _check_directory(directory, fd)
        return name
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass
        os.close(fd)
