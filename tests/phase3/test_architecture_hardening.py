"""Regression tests for Stages 4-5 architectural hardening (Bridge, AMP, CLI)."""
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from amp import power_recovery, production
from scripts import war3
from src.bridge.star_relay import Settings, StarRelay
from src.runtime.config import gameplay_config, iccup_config
from src.runtime.cycle_state import CycleState
from src.runtime.files import atomic_json
from src.runtime.native import prepare_native
from src.runtime.process_ownership import _identity
from src.runtime.session_lease import SessionLease


def _relay_config(bridge_dir):
    bridge = Path(bridge_dir)
    return Settings(
        upstream='127.0.0.1',
        upstream_port=6112,
        expected_username='TestHost',
        intent=bridge / 'native-intent.json',
        status=bridge / 'relay-status.json',
        refresh_request=bridge / 'refresh-request.json',
        game_port=6113,
        listen_port=0,
        publish=True,
        continuous=True,
    )


class StarRelayHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_withdraw_cancels_inflight_chat_return_without_deadlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay = StarRelay(_relay_config(tmp))
            relay.connected = True
            relay.channel = True
            relay.identity = True
            relay.advertised = True
            relay.netgameport_sent = True
            relay.original_enterchat_packet = b'\xff\x0a\x06\x00\x00\x00'
            relay.chat_return_started = time.monotonic()
            relay.chat_return_join_pending = True
            relay.chat_return_context = (1, 0)
            epoch_before = relay.epoch

            start = time.monotonic()
            await relay.withdraw()
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 1.0)
            self.assertIsNone(relay.chat_return_started)
            self.assertFalse(relay.chat_return_join_pending)
            self.assertIsNone(relay.chat_return_context)
            self.assertTrue(relay.chat_return_required)
            self.assertEqual(relay.epoch, epoch_before + 1)
            self.assertFalse(relay.advertised)

    async def test_initial_startup_unpublish_skips_spurious_stopadv(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = Path(tmp)
            relay = StarRelay(_relay_config(bridge))
            relay.connected = True
            relay.identity = True
            relay.channel = True
            relay.welcome = True
            relay.realm_welcome = True
            relay.advertised = False
            relay.upstream = object()
            relay.native_watermarks[(1234, 1)] = 0
            sent = []

            async def fake_send(raw, *args, **kwargs):
                sent.append(raw)

            relay.send = fake_send
            now = time.monotonic()
            atomic_json(bridge / 'native-intent.json', {
                'version': 1,
                'pid': 1234,
                'generation': 1,
                'operation': 'unpublish',
                'host_counter': 0,
                'sequence': 1,
                'observed_monotonic_seconds': now,
                'created_monotonic_seconds': now,
            })
            await relay.intent_tick()
            self.assertEqual(sent, [])
            self.assertEqual(relay.withdrawals, 0)
            self.assertFalse(relay.chat_return_required)
            self.assertIsNone(relay.chat_return_started)

    async def test_consumed_refresh_snapshot_does_not_reject_after_age_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = Path(tmp)
            relay = StarRelay(_relay_config(bridge))
            relay.connected = True
            relay.identity = True
            relay.channel = True
            relay.welcome = True
            relay.realm_welcome = True
            relay.advertised = True
            relay.last_native = time.monotonic()
            relay.last_sent = time.monotonic()
            relay.last_query = time.monotonic()
            relay.generation = (4321, 1)
            relay.sequence = 2
            relay.last_published_sequence = 2
            relay.current = ({
                'version': 1,
                'pid': 4321,
                'generation': 1,
                'operation': 'publish',
                'host_counter': 5,
                'sequence': 2,
                'game_name': 'Test Lobby',
            }, b'\xff\x1c' + b'\x00' * 16, 'Test Lobby')
            old_ts = time.monotonic() - 30.0
            payload = {
                'version': 1,
                'pid': 4321,
                'generation': 1,
                'host_counter': 5,
                'sequence': 1,
                'observed_monotonic_seconds': old_ts,
            }
            atomic_json(bridge / 'refresh-request.json', payload)
            raw = (bridge / 'refresh-request.json').read_bytes()
            relay._consumed_refresh_snapshot = (relay.lobby_key(), raw)
            relay.refresh_watermarks[(4321, 1, 5)] = 1
            await relay.intent_tick()
            self.assertIsNone(relay.error)
            self.assertIsNone(relay.refresh_request_error)

    async def test_watermark_maps_are_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay = StarRelay(_relay_config(tmp))
            for i in range(1500):
                relay.native_watermarks[(i, 1)] = i
                relay.retired_generations.add((i, 1))
                relay.refresh_watermarks[((i, 1), i)] = i
            relay._prune_watermarks(limit=1024)
            self.assertLessEqual(len(relay.native_watermarks), 1024)
            self.assertLessEqual(len(relay.retired_generations), 1024)
            self.assertLessEqual(len(relay.refresh_watermarks), 1024)


class AmpAndCliHardeningTests(unittest.TestCase):
    def test_war3_and_bootstrap_share_single_production_module(self):
        self.assertIs(war3.production, war3.bootstrap.production)
        self.assertIs(war3.production.SettingsError, war3.bootstrap.production.SettingsError)

    def test_reconfigure_cycle_stopped_uses_distinct_container_names_and_single_rm(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = Path(tmp)
            os.chmod(inst, 0o700)
            (inst / 'control').mkdir(mode=0o700)
            (inst / 'data/state/cycle').mkdir(parents=True, mode=0o700)
            spec = {
                'uid': os.geteuid(),
                'gid': os.getegid(),
                'image_id': 'sha256:' + 'a' * 64,
            }
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                stdout = b'{"recovered": false}\n' if len(calls) == 1 else b''
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=b'')

            with patch.object(production, 'image_preflight'), \
                 patch.object(production, 'stopped'), \
                 patch.object(production.subprocess, 'run', side_effect=fake_run):
                production.reconfigure_cycle_stopped(inst, spec, {'map_cycle': ['one', 'two']})

            self.assertEqual(len(calls), 3)
            rec_name = calls[0][calls[0].index('--name') + 1]
            amend_name = calls[1][calls[1].index('--name') + 1]
            self.assertNotEqual(rec_name, amend_name)
            self.assertTrue(rec_name.startswith('war3-boot-recovery-'))
            self.assertTrue(amend_name.startswith('war3-cycle-amend-'))
            self.assertEqual(calls[2][-2:], [rec_name, amend_name])
            self.assertEqual(calls[1][-1], production._CYCLE_AMEND_SCRIPT)

    def test_check_retained_history_prunes_verified_metadata_beyond_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = Path(tmp)
            os.chmod(inst, 0o700)
            hist = inst / 'control/preset-metadata-history'
            hist.mkdir(parents=True, mode=0o700)
            os.chmod(inst / 'control', 0o700)
            total = production.MAX_RETAINED_HISTORY + 5
            for i in range(total):
                entry = hist / f'war3-preset-{i:04d}'
                entry.mkdir(mode=0o700)
                data = f'{{"entry": {i}}}\n'.encode()
                (entry / 'displaced.json').write_bytes(data)
                (entry / 'displaced.json').chmod(0o600)
                meta = {'version': 1, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                (entry / 'retained-baseline.json').write_text(json.dumps(meta))
                (entry / 'retained-baseline.json').chmod(0o600)
                t = 1_700_000_000 + i
                os.utime(entry, (t, t))

            production.check_retained_history(inst)
            remaining = sorted(p.name for p in hist.iterdir())
            self.assertEqual(len(remaining), production.MAX_RETAINED_HISTORY)
            self.assertEqual(remaining[0], 'war3-preset-0005')
            self.assertEqual(remaining[-1], f'war3-preset-{total - 1:04d}')

    def test_power_recovery_replays_v3_staged_unbound_idle_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'cycle'
            gen = 'a' * 32
            digest = 'b' * 64
            old_boot = '11111111-1111-1111-1111-111111111111'
            new_boot = '22222222-2222-2222-2222-222222222222'
            lease = SessionLease.create(root, enabled=True)
            try:
                state = CycleState(lease.cursor, ['one', 'two'], lease=lease)
                state.reserve_external('0' * 32, 1)
                state.consume_close({
                    'version': 1,
                    'event': 'lobby_closed',
                    'session_generation': '0' * 32,
                    'host_counter': 1,
                })
                st = lease.journal.stat()
                atomic_json(root / ('native-launch-' + lease.journal.name + '.json'), {
                    'version': 1, 'journal_device': st.st_dev,
                    'journal_inode': st.st_ino, 'nonce': 'd' * 32,
                })
                ipc = root / ('ipc-' + lease.journal.name)
                ipc.mkdir(mode=0o700)
                identity, _ = _identity(os.getpid())
                identity = replace(identity, boot_id=old_boot)
                exe = Path('/proc/self/exe').stat()
                atomic_json(lease.journal / f'session-{gen}.json', {
                    'version': 2, 'kind': 'native_session_binding',
                    'session': {
                        'version': 2, 'session_generation': gen, 'pid': identity.pid,
                        'journal_device': st.st_dev, 'journal_inode': st.st_ino,
                        'ipc_device': ipc.stat().st_dev, 'ipc_inode': ipc.stat().st_ino,
                    },
                    'process': asdict(identity),
                    'executable': {'device': exe.st_dev, 'inode': exe.st_ino},
                    'native': {
                        'boot_id': old_boot, 'pid': identity.pid,
                        'start_ticks': identity.start_ticks,
                        'pid_namespace_device': identity.observer_pid_namespace_device,
                        'pid_namespace_inode': identity.observer_pid_namespace_inode,
                        'exe_device': exe.st_dev, 'exe_inode': exe.st_ino,
                    },
                })
                atomic_json(root / f'catalog-{gen}.json', {
                    'version': 2,
                    'generation': gen,
                    'digest': digest,
                    'pending': {
                        'request_id': '2' * 32,
                        'index': 0,
                        'position': 0,
                        'counter': None,
                        'status': 'staged',
                    },
                    'completed': None,
                })
                close_path = lease.journal / f'close-{gen}-33.json'
                close_path.write_text(json.dumps({
                    'version': 3,
                    'event': 'lobby_closed',
                    'session_generation': gen,
                    'manifest_sha256': digest,
                    'request_id': '2' * 32,
                    'catalog_index': 0,
                    'host_counter': 33,
                    'reason': 'empty_timeout',
                }))
                close_path.chmod(0o600)
            finally:
                lease.close()

            with patch.object(power_recovery, '_boot_id', return_value=new_boot):
                result = power_recovery.recover(root, new_boot)
            self.assertTrue(result['recovered'])
            with SessionLease(root, enabled=True) as lease:
                cur = CycleState(lease.cursor, ['one', 'two'], lease=lease)
                self.assertEqual(cur.current, 'two')

    def test_prepare_native_applies_fast_download_defaults_and_respects_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / 'config'
            cfg_dir.mkdir(mode=0o700)
            (cfg_dir / 'maps').mkdir(mode=0o700)
            (cfg_dir / 'ghost.cfg').write_text('bnet_server =\nbot_defaultmap = selected.cfg\n')
            cfg = {
                'runtime_dir': str(root / 'supervisor'),
                'hostbot': {'cwd': str(root)},
                'iccup': {**iccup_config({}), 'bridge_dir': str(root / 'bridge'), 'native_config': str(cfg_dir / 'ghost.cfg')},
                'gameplay': gameplay_config({}),
            }
            out = prepare_native(cfg, 'FastHost').read_text()
            self.assertIn('bot_maxdownloaders = 12\n', out)
            self.assertIn('bot_maxdownloadspeed = 8192\n', out)
            self.assertIn('tcp_nodelay = 1\n', out)
            # Explicit operator override in ghost.cfg must win over defaults.
            (cfg_dir / 'ghost.cfg').write_text(
                'bnet_server =\nbot_defaultmap = selected.cfg\nbot_maxdownloadspeed = 2048\nbot_maxdownloaders = 6\ntcp_nodelay = 0\n'
            )
            custom = prepare_native(cfg, 'FastHost').read_text()
            self.assertIn('bot_maxdownloaders = 6\n', custom)
            self.assertIn('bot_maxdownloadspeed = 2048\n', custom)
            self.assertIn('tcp_nodelay = 0\n', custom)


if __name__ == '__main__':
    unittest.main()
