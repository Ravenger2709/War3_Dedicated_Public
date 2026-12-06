"""Regression tests for Stages 1-3 architectural refactoring and cycle_admin."""
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.runtime import cycle_admin, fs_primitives
from src.runtime.catalog_requests import CatalogRequests
from src.runtime.config import gameplay_config, iccup_config
from src.runtime.controller import ICCupSupervisor, RuntimeBackend
from src.runtime.cycle_driver import CycleDriver
from src.runtime.cycle_state import CycleState
from src.runtime.files import atomic_json, private_directory
from src.runtime.operator_logs import OperatorLogMixin
from src.runtime.preload_catalog import PreparedPreload, PreparedPreset
from src.runtime.preload_inputs import MapInput, pin_preload_inputs
from src.runtime.preload_manifest import encode_startup_manifest, parse_startup_manifest, seal_startup_manifest
from src.runtime.presets import AI_OFF, short_title, validate_mapcfg
from src.runtime.process_ownership import ProcessOwnershipError
from src.runtime.production_cycle import ProductionCycleControl
from src.runtime.session_lease import SessionLease


def _make_manifest(tmp, ids=('one', 'two')):
    """Build a valid binary startup manifest bytes object using real sealed memfds."""
    gp = gameplay_config({})
    inputs = []
    entries = []
    default_size = None
    for idx, pid in enumerate(ids):
        payload = f'map-{pid}'.encode('utf-8')
        if default_size is None:
            default_size = len(payload)
        digest = hashlib.sha256(payload).hexdigest()
        mpath = Path(tmp) / f'{pid}.w3x'
        mpath.write_bytes(payload)
        inputs.append(MapInput(preset_id=pid, path=mpath, validated_sha256=digest))
        entries.append(PreparedPreset(
            preset_id=pid,
            fd_index=idx,
            map_sha256=digest,
            gameplay=dict(gp),
            ai=dict(AI_OFF),
            mapcfg=f'map_path = Maps\\Download\\{pid}.w3x\nmap_localpath = {pid}.w3x\n',
        ))
    pinned = pin_preload_inputs(inputs, default_map_bytes=default_size, max_games=2)
    prepared = PreparedPreload(
        pinned=pinned,
        entries=entries,
        max_games=2,
        default_map_bytes=default_size,
        preset_sha256='0' * 64,
    )
    manifest = encode_startup_manifest(prepared)
    return prepared, manifest


class FsPrimitivesTests(unittest.TestCase):
    def test_strict_json_loads_rejects_duplicate_keys_and_nonfinite(self):
        self.assertEqual(fs_primitives.strict_json_loads('{"a": 1, "b": 2}'), {'a': 1, 'b': 2})
        with self.assertRaises(ValueError):
            fs_primitives.strict_json_loads('{"a": 1, "a": 2}')
        with self.assertRaises(ValueError):
            fs_primitives.strict_json_loads('{"a": NaN}')
        with self.assertRaises(ValueError):
            fs_primitives.strict_json_loads('{"a": Infinity}')

    def test_create_private_dirs_sets_0700_on_created_parents(self):
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / 'a' / 'b' / 'c'
            fs_primitives.create_private_dirs(nested)
            for p in (Path(tmp) / 'a', Path(tmp) / 'a' / 'b', nested):
                self.assertEqual(stat.S_IMODE(p.lstat().st_mode), 0o700)

    def test_rename_noreplace_raises_on_existing_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            src = root / 'src.txt'
            dst = root / 'dst.txt'
            src.write_text('new')
            dst.write_text('old')
            dfd = fs_primitives.open_dir_nofollow(root)
            try:
                with self.assertRaises(FileExistsError):
                    fs_primitives.rename_noreplace(dfd, 'src.txt', 'dst.txt')
            finally:
                os.close(dfd)
            self.assertEqual(dst.read_text(), 'old')

    def test_read_fd_bounded_reads_up_to_limit_plus_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'data.bin'
            p.write_bytes(b'x' * 25)
            fd = os.open(p, os.O_RDONLY | os.O_CLOEXEC)
            try:
                data = fs_primitives.read_fd_bounded(fd, 19)
                self.assertEqual(len(data), 20)
                self.assertGreater(len(data), 19)
            finally:
                os.close(fd)

    def test_read_proc_stat_handles_parens_and_spaces_in_comm(self):
        # Live /proc/<self>/stat check.
        live = fs_primitives.read_proc_stat(os.getpid())
        self.assertEqual(live['pid'], os.getpid())
        self.assertGreater(live['start_ticks'], 0)
        # Synthetic /proc tree with ')' and spaces inside comm.
        sample = '4242 (weird (proc) name) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 987654 20\n'
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / '4242'
            pdir.mkdir()
            (pdir / 'stat').write_text(sample)
            parsed = fs_primitives.read_proc_stat(4242, proc=Path(tmp))
            self.assertEqual(parsed['name'], 'weird (proc) name')
            self.assertEqual(parsed['state'], 'S')
            self.assertEqual(parsed['start_ticks'], 987654)


class LeafRuntimeFixesTests(unittest.TestCase):
    def test_operator_log_mixin_component_stopped_avoids_mutual_recursion(self):
        class DummyBase:
            def __init__(self, out, runtime_dir):
                self.output = out
                self.config = {}
                self.guard = threading.RLock()
                self.runtime = Path(runtime_dir)

            def log(self, event, **fields):
                self.output.write(json.dumps({'event': event, **fields}) + '\n')

        class Dummy(OperatorLogMixin, DummyBase):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            d = Dummy(out, tmp)
            d.operator_native_line('[GAME: Test] [PlayerOne] joined the game')
            d.log('component_stopped', component='native', exit_code=0)
            text = out.getvalue()
            self.assertIn('Stopped (exit code 0).', text)

    def test_short_title_handles_wts_comments(self):
        wts = b'STRING 1\n// comment line\n{\n|cffffcc00Arena Map|r\n}\n'
        self.assertEqual(short_title(b'TRIGSTR_001', wts), 'Arena Map')

    def test_validate_mapcfg_rejects_overlong_map_path(self):
        long_path = 'Maps\\Download\\' + 'a' * 45 + '.w3x'
        self.assertGreater(len(long_path.encode('utf-8')), 53)
        with self.assertRaises(ValueError):
            validate_mapcfg('map_path = ' + long_path + '\nmap_localpath = x.w3x\n')

    def test_seal_startup_manifest_rewinds_fd_offset_to_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            prepared, expected = _make_manifest(tmp, ('one',))
            try:
                bundle = seal_startup_manifest(prepared)
                try:
                    self.assertEqual(os.lseek(bundle.manifest_fd, 0, os.SEEK_CUR), 0)
                    raw = os.read(bundle.manifest_fd, len(expected) + 16)
                    self.assertEqual(raw, expected)
                    parsed = parse_startup_manifest(raw)
                    self.assertEqual(parsed['entries'][0]['id'], 'one')
                finally:
                    bundle.close()
            finally:
                prepared.pinned.close()


class CycleStateAndAdminTests(unittest.TestCase):
    def test_cursor_claimed_rolled_back_on_init_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'cycle'
            lease = SessionLease.create(root, enabled=True)
            try:
                CycleState(lease.cursor, ['one', 'two'], lease=lease)
            finally:
                lease.close()
            with SessionLease(root, enabled=True) as lease:
                with self.assertRaises(ValueError):
                    CycleState(lease.cursor, ['one', 'three'], lease=lease)
                self.assertFalse(lease.cursor_claimed)
                state = CycleState(lease.cursor, ['one', 'two'], lease=lease)
                self.assertEqual(state.cycle, ['one', 'two'])

    def test_open_for_amendment_finishes_interrupted_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'cycle'
            lease = SessionLease.create(root, enabled=True)
            try:
                state = CycleState(lease.cursor, ['one', 'two'], lease=lease)

                def crash_before_marker(stage):
                    if stage == 'published_synced':
                        raise RuntimeError('simulated power cut before marker')

                state._migration_stage = crash_before_marker
                with self.assertRaises(RuntimeError):
                    state.reserve_external('a' * 32, 1)
                # Cursor JSON is still v1/v2 (not sqlite marker), while sqlite db exists.
                self.assertNotEqual(json.loads(lease.cursor.read_text()).get('version'), 'sqlite')
                self.assertTrue(state.db_path.exists())
            finally:
                lease.close()

            with SessionLease(root, enabled=True) as lease:
                cursor = CycleState.open_for_amendment(lease.cursor, lease)
                self.assertEqual(json.loads(lease.cursor.read_text())['version'], 'sqlite')
                changed = cursor.change_cycle(['two', 'three'])
                self.assertTrue(changed)
                self.assertEqual(cursor.cycle, ['two', 'three'])

    def test_wal_journal_mode_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'cycle'
            lease = SessionLease.create(root, enabled=True)
            try:
                state = CycleState(lease.cursor, ['one', 'two'], lease=lease)
                state.reserve_external('a' * 32, 1)
                db_path = state.db_path
            finally:
                lease.close()

            con = sqlite3.connect(db_path)
            try:
                con.execute('PRAGMA journal_mode=WAL')
                con.commit()
            finally:
                con.close()

            with SessionLease(root, enabled=True) as lease:
                with self.assertRaisesRegex(ValueError, 'MAP_CYCLE_DATABASE_REJECTED'):
                    CycleState(lease.cursor, ['one', 'two'], lease=lease)

    def test_catalog_v3_unbound_idle_close_rotates_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            prepared, manifest = _make_manifest(tmp, ('one', 'two'))
            try:
                root = Path(tmp) / 'cycle'
                lease = SessionLease.create(root, enabled=True)
                try:
                    state = CycleState(lease.cursor, ['one', 'two'], lease=lease)
                    ipc_dir = root / ('ipc-' + lease.journal.name)
                    private_directory(ipc_dir)
                    gen = 'a' * 32
                    cat_path = root / f'catalog-{gen}.json'
                    cat = CatalogRequests.initialize(cat_path, ipc_dir, manifest, gen)
                    req = cat.enqueue(state)
                    self.assertEqual(cat.dispatch(state), (req, None))
                    (ipc_dir / 'next.ready').unlink()
                    ack_path = ipc_dir / f'ack-{req.request_id}.ready'
                    ack_path.write_bytes(req.payload() + b'status=staged\n')
                    ack_path.chmod(0o600)
                    self.assertEqual(cat.dispatch(state), (req, 'staged'))
                    # Note: bind_reservation() NOT called, so pending['counter'] is still None.
                    self.assertIsNone(cat.data['pending']['counter'])
                    event = {
                        'version': 3,
                        'event': 'lobby_closed',
                        'session_generation': gen,
                        'manifest_sha256': cat.digest,
                        'request_id': req.request_id,
                        'catalog_index': 0,
                        'host_counter': 17,
                        'reason': 'empty_timeout',
                    }
                    cat.consume_catalog_close(state, event)
                    self.assertIsNone(cat.data['pending'])
                    self.assertEqual(cat.data['completed']['outcome'], 'closed')
                    self.assertEqual(cat.data['completed']['counter'], 17)
                    self.assertEqual(state.state['index'], 1)
                    self.assertEqual(state.current, 'two')
                finally:
                    lease.close()
            finally:
                prepared.pinned.close()

    def test_cycle_driver_returns_idle_rotated_with_counter_from_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            prepared, manifest = _make_manifest(tmp, ('one', 'two'))
            try:
                root = Path(tmp) / 'cycle'
                private_directory(root)
                journal = root / 'journal'
                private_directory(journal)
                state = CycleState(root / 'cursor.json', ['one', 'two'])
                ipc_dir = root / 'ipc-journal'
                private_directory(ipc_dir)
                gen = 'c' * 32
                cat_path = root / f'catalog-{gen}.json'
                cat = CatalogRequests.initialize(cat_path, ipc_dir, manifest, gen)
                req = cat.enqueue(state)
                self.assertEqual(cat.dispatch(state), (req, None))
                (ipc_dir / 'next.ready').unlink()
                ack_path = ipc_dir / f'ack-{req.request_id}.ready'
                ack_path.write_bytes(req.payload() + b'status=staged\n')
                ack_path.chmod(0o600)
                self.assertEqual(cat.dispatch(state), (req, 'staged'))
                close_file = journal / f'close-{gen}-19.json'
                close_file.write_text(json.dumps({
                    'version': 3,
                    'event': 'lobby_closed',
                    'session_generation': gen,
                    'manifest_sha256': cat.digest,
                    'request_id': req.request_id,
                    'catalog_index': 0,
                    'host_counter': 19,
                    'reason': 'empty_timeout',
                }))
                close_file.chmod(0o600)
                driver = CycleDriver(cat, state, journal)
                result = driver.step(capacity_available=True, select=False)
                self.assertEqual(result.state, 'idle_rotated')
                self.assertEqual(state.current, 'two')
            finally:
                prepared.pinned.close()

    def test_cycle_admin_doctor_set_next_amend_reconcile_and_live_lease_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'cycle'
            gen = 'e' * 32
            digest = 'f' * 64
            lease = SessionLease.create(root, enabled=True)
            try:
                state = CycleState(lease.cursor, ['one', 'two', 'three'], lease=lease)
                state.reserve_external(gen, 271)
                (lease.journal / f'session-{gen}.json').write_text(json.dumps({'session_generation': gen}))
                (lease.journal / f'session-{gen}.json').chmod(0o600)
                atomic_json(root / f'catalog-{gen}.json', {
                    'version': 2,
                    'generation': gen,
                    'digest': digest,
                    'indices': [0, 1, 2],
                    'pending': {'request_id': '1' * 32, 'index': 0, 'position': 0, 'counter': 271, 'status': 'staged'},
                    'completed': None,
                })
                close_path = lease.journal / f'close-{gen}-271.json'
                close_path.write_text(json.dumps({
                    'version': 2,
                    'event': 'lobby_closed',
                    'session_generation': gen,
                    'manifest_sha256': digest,
                    'request_id': '1' * 32,
                    'catalog_index': 0,
                    'host_counter': 271,
                }))
                close_path.chmod(0o600)
                atomic_json(root / ('native-launch-' + lease.journal.name + '.json'), {'generation': 1})
                # While lease is held, doctor reports lease_held and reconcile refuses.
                live_doc = cycle_admin.inspect_cycle(root)
                self.assertFalse(live_doc['lease_available'])
                self.assertIn('lease_held', live_doc['blockers'])
                with self.assertRaises(BlockingIOError):
                    cycle_admin.reconcile_stopped(root)
            finally:
                lease.close()

            doc = cycle_admin.inspect_cycle(root)
            self.assertTrue(doc['lease_available'])
            self.assertIn('journal_not_empty', doc['blockers'])
            self.assertIn('launch_claim_present', doc['blockers'])
            self.assertIn('pending_reservation', doc['blockers'])

            rec = cycle_admin.reconcile_stopped(root)
            self.assertEqual(rec['processed'], 1)
            self.assertTrue(rec['journal_advanced'])

            after = cycle_admin.inspect_cycle(root)
            self.assertEqual(after['blockers'], [])

            moved = cycle_admin.set_next(root, preset='three')
            self.assertTrue(moved['changed'])
            self.assertEqual(moved['current'], 'three')

            amended = cycle_admin.amend_cycle(root, ['three', 'four'])
            self.assertTrue(amended['changed'])
            self.assertEqual(amended['cycle'], ['three', 'four'])


class ControllerAndCycleControlFixesTests(unittest.TestCase):
    def _dummy_supervisor(self, tmp):
        s = object.__new__(ICCupSupervisor)
        s.guard = threading.RLock()
        s.config = {
            'runtime_dir': str(Path(tmp) / 'supervisor'),
            'iccup': iccup_config({'bridge_dir': str(Path(tmp) / 'bridge')}),
            'gameplay': gameplay_config({}),
            'recovery': {'max_restarts': 2, 'backoff_initial': 0.1, 'backoff_max': 0.2, 'stable_seconds': 30},
        }
        s.children = {}
        s.relay_observation = {}
        s.star_observation = {}
        s.native_observation = {}
        s.native_initialized = False
        s.native_observed_at = 0
        s.native_listener = False
        s.want_running = True
        s.stopping = False
        s.state = 'STARTING'
        s.reason = 'starting'
        s.created_at = 0.0
        s.component_attempts = {'native': 0, 'realm': 0}
        s.component_exits = {}
        s.child_generations = {'native': 0, 'relay': 0, 'star': 0}
        s.circuit_open = set()
        s.permanent_errors = {}
        s.retry_times = {'native': 0.0, 'realm': 0.0}
        s.last_exit_code = None
        s.last_log_time = None
        s.engine_observed = False
        s.history = []
        s.cycle_status = None
        s.cycle_failed = False
        s.cycle_session_read = None
        s.cycle_control = None
        s.transitions = []
        s.transition = lambda st, rsn: s.transitions.append((st, rsn))
        return s

    def test_snapshot_is_side_effect_free_on_pidfd_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = self._dummy_supervisor(tmp)
            blocked = []
            s._cycle_block = lambda reason: blocked.append(reason)

            class BrokenOwner:
                def is_running(self):
                    raise ProcessOwnershipError('transient pidfd error')

            child = SimpleNamespace(
                process=SimpleNamespace(pid=99999, poll=lambda: None),
                generation=1,
                started=0.0,
                session_owner=BrokenOwner(),
                session_reader=None,
            )
            s.children['native'] = child
            snap = s.snapshot()
            self.assertTrue(snap['child_alive'])
            self.assertEqual(blocked, [])
            self.assertTrue(s.alive('native'))
            self.assertEqual(blocked, ['CYCLE_CHILD_OBSERVATION_UNAVAILABLE'])

    def test_state_preserves_permanent_error_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = self._dummy_supervisor(tmp)
            s.circuit_open.add('realm')
            s.permanent_errors['realm'] = 'AUTHENTICATION_REJECTED'
            s._state()
            self.assertEqual(s.transitions[-1], ('ERROR', 'AUTHENTICATION_REJECTED'))

    def test_cleanup_prefix_ignores_star_worker_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefix = root / 'prefix'
            private_directory(prefix)
            (prefix / '.star-worker.lock').write_text('')
            (prefix / '.star-worker.lock').chmod(0o600)
            backend = object.__new__(RuntimeBackend)
            backend.settings = {'prefix': str(prefix)}
            self.assertTrue(backend.cleanup_prefix()['cleaned'])

    def test_spawn_blocker_detects_leftover_ipc_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'cycle'
            lease = SessionLease.create(root, enabled=True)
            try:
                CycleState(lease.cursor, ['one', 'two'], lease=lease)
            finally:
                lease.close()
            control = ProductionCycleControl(root, ['one', 'two'])
            try:
                self.assertIsNone(control.spawn_blocker())
                ipc_dir = root / ('ipc-' + control.lease.journal.name)
                private_directory(ipc_dir)
                self.assertEqual(control.spawn_blocker(), 'ipc_dir_present')
            finally:
                control.close()


if __name__ == '__main__':
    unittest.main()
