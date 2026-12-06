"""Unit and integration tests for idle catalog hot-reload and scripts/war3_maps_sync.py."""
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import war3_maps_sync as sync
from src.runtime.config import gameplay_config, iccup_config
from src.runtime.controller import Child, ICCupSupervisor
from src.runtime.cycle_state import CycleState
from src.runtime.reload_control import (
    RELOAD_REQUEST_FILE,
    RELOAD_STATUS_FILE,
    parse_reload_request,
    read_last_handled_id,
    read_reload_request,
    reload_gameplay_config,
    write_reload_status,
)
from src.runtime.session_lease import SessionLease


def make_synthetic_hm3w(path, title="Synthetic Arena v1.0", players=12, extra=b"PAYLOAD"):
    raw_title = title.encode("utf-8") + b"\x00"
    header = b"HM3W" + b"\x00\x00\x00\x00" + raw_title + struct.pack("<II", 0, players)
    header = header.ljust(512, b"\x00")
    data = header + extra * 64
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    return hashlib.sha256(data).hexdigest()


class ReloadControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = Path(self.tmp.name) / "supervisor"
        self.runtime.mkdir(mode=0o700)

    def test_parse_reload_request_strict_schema(self):
        req_id = "a" * 32
        parsed = parse_reload_request({"version": 1, "request_id": req_id})
        self.assertEqual(parsed, {"version": 1, "request_id": req_id, "reason": "map_sync", "focus_preset": None})
        parsed2 = parse_reload_request({
            "version": 1, "request_id": req_id, "reason": "map_add", "focus_preset": "my-map-1"
        })
        self.assertEqual(parsed2["focus_preset"], "my-map-1")
        for bad in (
            {"version": 2, "request_id": req_id},
            {"version": 1, "request_id": "short"},
            {"version": 1, "request_id": req_id, "extra": 1},
            {"version": 1, "request_id": req_id, "focus_preset": "../bad"},
            {"version": 1, "request_id": req_id, "reason": "bad reason!"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_reload_request(bad)

    def test_read_reload_request_rejects_symlink_and_world_readable(self):
        self.assertIsNone(read_reload_request(self.runtime))
        p = self.runtime / RELOAD_REQUEST_FILE
        p.write_text(json.dumps({"version": 1, "request_id": "b" * 32}))
        p.chmod(0o644)
        with self.assertRaises(ValueError):
            read_reload_request(self.runtime)
        p.chmod(0o600)
        self.assertEqual(read_reload_request(self.runtime)["request_id"], "b" * 32)
        p.unlink()
        target = Path(self.tmp.name) / "real.json"
        target.write_text(json.dumps({"version": 1, "request_id": "c" * 32}))
        target.chmod(0o600)
        p.symlink_to(target)
        with self.assertRaises(ValueError):
            read_reload_request(self.runtime)

    def test_last_handled_id_only_remembers_terminal_states(self):
        self.assertIsNone(read_last_handled_id(self.runtime))
        write_reload_status(self.runtime, {"request_id": "1" * 32, "state": "waiting_idle"})
        self.assertIsNone(read_last_handled_id(self.runtime))
        write_reload_status(self.runtime, {"request_id": "2" * 32, "state": "applied"})
        self.assertEqual(read_last_handled_id(self.runtime), "2" * 32)

    def test_cycle_state_change_cycle_with_custom_index_and_set_index(self):
        root = Path(self.tmp.name) / "cycle"
        with SessionLease.create(root, enabled=True) as lease:
            state = CycleState(lease.cursor, ["alpha", "beta"], lease=lease)
            self.assertEqual(state.current, "alpha")
            self.assertTrue(state.set_index(1))
            self.assertEqual(state.current, "beta")
            self.assertTrue(state.change_cycle(["alpha", "beta", "gamma"], index=2))
            self.assertEqual(state.current, "gamma")
            # Pending reservation must block both set_index and change_cycle
            state.reserve(1)
            with self.assertRaises(ValueError):
                state.set_index(0)
            with self.assertRaises(ValueError):
                state.change_cycle(["alpha", "gamma"], index=0)

    def test_reload_gameplay_config_allows_map_cycle_but_rejects_structural_changes(self):
        cfg_path = Path(self.tmp.name) / "supervisor.json"
        base_cfg = {
            "mode": "iccup",
            "runtime_dir": str(self.runtime),
            "http": {"host": "127.0.0.1", "port": 8080},
            "hostbot": {"command": ["/opt/war3/bin/ghost++", "/data/state/native/ghost.cfg"], "cwd": "/data", "startup_timeout": 60, "stop_timeout": 30, "lobby_timeout": 600},
            "recovery": {"max_restarts": 5, "backoff_initial": 5, "backoff_max": 120, "stable_seconds": 300},
            "iccup": iccup_config({}),
            "gameplay": gameplay_config({"map_cycle": ["alpha", "beta"]}),
        }
        cfg_path.write_text(json.dumps(base_cfg))
        cfg_path.chmod(0o600)
        from src.supervisor.config import load_config
        loaded = load_config(cfg_path)
        updated = json.loads(json.dumps(base_cfg))
        updated["gameplay"]["map_cycle"] = ["alpha", "beta", "gamma"]
        cfg_path.write_text(json.dumps(updated))
        reloaded = reload_gameplay_config(cfg_path, loaded)
        self.assertEqual(reloaded["map_cycle"], ["alpha", "beta", "gamma"])
        tampered = json.loads(json.dumps(updated))
        tampered["http"]["port"] = 9999
        cfg_path.write_text(json.dumps(tampered))
        with self.assertRaisesRegex(ValueError, "RELOAD_STRUCTURAL_CONFIG_CHANGED"):
            reload_gameplay_config(cfg_path, loaded)


class SupervisorIdleHotReloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runtime = self.root / "state/supervisor"
        self.runtime.parent.mkdir(parents=True, mode=0o700)
        self.cycle_root = self.root / "state/cycle"
        self.cycle_root.mkdir(mode=0o700)
        self.cycle_root.rmdir()
        with SessionLease.create(self.cycle_root, enabled=True):
            pass
        (self.root / "state/.cycle.provisioned").write_bytes(b"phase4-cycle-root-v1\n")
        (self.root / "state/.cycle.provisioned").chmod(0o600)
        self.cfg_path = self.root / "supervisor.json"
        self.base_cfg = {
            "mode": "iccup",
            "runtime_dir": str(self.runtime),
            "http": {"host": "127.0.0.1", "port": 8080},
            "hostbot": {"command": ["/opt/war3/bin/ghost++", "/data/state/native/ghost.cfg"], "cwd": str(self.root), "startup_timeout": 30, "stop_timeout": 5, "lobby_timeout": 60},
            "recovery": {"max_restarts": 5, "backoff_initial": 1, "backoff_max": 10, "stable_seconds": 30},
            "iccup": {**iccup_config({}), "bridge_dir": str(self.root / "state/bridge")},
            "gameplay": gameplay_config({"map_cycle": ["alpha", "beta"]}),
        }
        self.cfg_path.write_text(json.dumps(self.base_cfg))
        self.cfg_path.chmod(0o600)

    def _make_supervisor(self, *, preflight_error=None):
        events = []

        class FakeBackend:
            def prepare(self):
                pass

            def close(self):
                pass

            def preflight_reload(self, cycle, gameplay):
                events.append(("preflight", list(cycle)))
                if preflight_error is not None:
                    raise preflight_error
                return [{"id": p, "sha256": "0" * 64} for p in cycle]

            def apply_reload(self, cycle, gameplay):
                events.append(("apply_reload", list(cycle)))

        from src.supervisor.config import load_config
        cfg = load_config(self.cfg_path)
        sup = ICCupSupervisor(
            cfg,
            output=io.StringIO(),
            backend=FakeBackend(),
            cycle_session={"root": str(self.cycle_root), "cycle": ["alpha", "beta"]},
            config_path=self.cfg_path,
        )
        self.addCleanup(lambda: (sup.cycle_control.close() if sup.cycle_control else None, sup.lockfile.close()))
        sup._cycle_initialize()
        # Attach synthetic running native/relay/star children
        class FakeProc:
            pid = 4242
            returncode = None
            def poll(self):
                return None

        class FakeCatalog:
            digest = "f" * 64

        sup.children["native"] = Child(FakeProc(), 1, time.monotonic())
        sup.children["relay"] = Child(FakeProc(), 1, time.monotonic())
        sup.children["star"] = Child(FakeProc(), 1, time.monotonic())
        sup.native_initialized = True
        sup.cycle_control.catalog = FakeCatalog()
        sup.cycle_status = {"state": "blocked_pending", "active_matches": 0}
        sup.native_observation = {"phase": "LOBBY", "loading": False, "players": 0, "active_games": 0, "matches_v1": {"active_count": 0}}
        return sup, events

    def test_waits_while_players_or_active_matches_present(self):
        sup, events = self._make_supervisor()
        req_id = "a1" * 16
        (self.runtime / RELOAD_REQUEST_FILE).write_text(json.dumps({"version": 1, "request_id": req_id}))
        (self.runtime / RELOAD_REQUEST_FILE).chmod(0o600)
        # Active match present -> must wait, never preflight or stop
        sup.cycle_status = {"state": "blocked_pending", "active_matches": 1}
        sup._last_reload_check = 0.0
        sup._check_catalog_reload()
        st = json.loads((self.runtime / RELOAD_STATUS_FILE).read_text())
        self.assertEqual(st["state"], "waiting_idle")
        self.assertEqual(st["active_matches"], 1)
        self.assertEqual(events, [])
        # Player in lobby -> still must wait
        sup.cycle_status = {"state": "blocked_pending", "active_matches": 0}
        sup.native_observation["players"] = 2
        sup._last_reload_check = 0.0
        sup._check_catalog_reload()
        st = json.loads((self.runtime / RELOAD_STATUS_FILE).read_text())
        self.assertEqual(st["state"], "waiting_idle")
        self.assertEqual(st["players"], 2)
        self.assertEqual(events, [])

    def test_preflight_rejection_leaves_live_native_untouched(self):
        sup, events = self._make_supervisor(preflight_error=ValueError("PRESET_AI_EVIDENCE_REJECTED"))
        req_id = "b2" * 16
        (self.runtime / RELOAD_REQUEST_FILE).write_text(json.dumps({"version": 1, "request_id": req_id}))
        (self.runtime / RELOAD_REQUEST_FILE).chmod(0o600)
        with patch.object(sup, "_stop_component") as stop_mock:
            sup._last_reload_check = 0.0
            sup._check_catalog_reload()
            stop_mock.assert_not_called()
        st = json.loads((self.runtime / RELOAD_STATUS_FILE).read_text())
        self.assertEqual(st["state"], "rejected")
        self.assertIn("PRESET_AI_EVIDENCE_REJECTED", st["reason"])
        self.assertEqual(sup._last_reload_id, req_id)
        self.assertIn("native", sup.children)

    def test_idle_reload_updates_cycle_focus_and_keeps_star_and_relay(self):
        sup, events = self._make_supervisor()
        updated = json.loads(self.cfg_path.read_text())
        updated["gameplay"]["map_cycle"] = ["alpha", "beta", "gamma"]
        self.cfg_path.write_text(json.dumps(updated))
        req_id = "c3" * 16
        (self.runtime / RELOAD_REQUEST_FILE).write_text(json.dumps({
            "version": 1, "request_id": req_id, "reason": "map_add", "focus_preset": "gamma"
        }))
        (self.runtime / RELOAD_REQUEST_FILE).chmod(0o600)

        def fake_stop(name, *, controlled_cycle=False):
            events.append(("stop", name, controlled_cycle))
            sup.children.pop(name, None)
            sup.cycle_control.catalog = None

        with patch.object(sup, "_stop_component", side_effect=fake_stop):
            sup._last_reload_check = 0.0
            sup._check_catalog_reload()
        self.assertEqual(events[0], ("preflight", ["alpha", "beta", "gamma"]))
        self.assertEqual(events[1], ("stop", "native", True))
        self.assertEqual(events[2], ("apply_reload", ["alpha", "beta", "gamma"]))
        self.assertIn("relay", sup.children)
        self.assertIn("star", sup.children)
        self.assertEqual(sup.cycle_control.state.cycle, ["alpha", "beta", "gamma"])
        self.assertEqual(sup.cycle_control.state.current, "gamma")
        self.assertEqual(sup.cycle_session["cycle"], ["alpha", "beta", "gamma"])
        # Simulate new native initialized & catalog attached -> confirmation writes applied
        sup.children["native"] = Child(sup.children["relay"].process, 2, time.monotonic())
        sup.native_initialized = True
        sup.cycle_control.catalog = type("Cat", (), {"digest": "e" * 64})()
        sup._check_reload_confirmation()
        st = json.loads((self.runtime / RELOAD_STATUS_FILE).read_text())
        self.assertEqual(st["state"], "applied")
        self.assertEqual(st["current_preset"], "gamma")
        self.assertEqual(st["map_cycle"], ["alpha", "beta", "gamma"])


class MapSyncCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.instance = self.root / "instance"
        for rel in ("data/config", "data/maps", "data/state/supervisor", "control"):
            (self.instance / rel).mkdir(parents=True, mode=0o700)
        make_synthetic_hm3w(self.instance / "data/maps/afterlife-4.32-ai.w3x", "Afterlife v4.32 AI", 12)
        make_synthetic_hm3w(self.instance / "data/maps/x-hero-siege-633b.w3x", "X Hero Siege 6.33b", 9)
        self.presets = {
            "version": 1,
            "presets": [
                {"id": "manual", "enabled": True},
                {
                    "id": "afterlife-4-1-1a725afc",
                    "enabled": True,
                    "map_filename": "afterlife-4.32-ai.w3x",
                    "lobby_name": "Afterlife v4.32 AI",
                    "start": {"autostart_enabled": False, "autostart_players": 8, "countdown_seconds": 5},
                    "vote": {"enabled": True, "min_players": 2, "required_percent": 60, "timeout": 60, "cooldown": 30},
                    "ai": {"enabled": True, "target": 11, "skill": 1},
                },
                {
                    "id": "x-hero-siege-633b",
                    "enabled": True,
                    "map_filename": "x-hero-siege-633b.w3x",
                    "lobby_name": "X Hero Siege 6.33b",
                    "max_players": 9,
                },
            ],
        }
        self.supervisor = {
            "mode": "iccup",
            "gameplay": {"map_cycle": ["x-hero-siege-633b", "afterlife-4-1-1a725afc"]},
        }
        self.amp_settings = {"map_cycle": ["x-hero-siege-633b", "afterlife-4-1-1a725afc"]}
        for name, doc in (
            ("presets.json", self.presets),
            ("supervisor.json", self.supervisor),
            ("amp-settings.json", self.amp_settings),
        ):
            p = self.instance / "data/config" / name
            p.write_text(json.dumps(doc, indent=2))
            p.chmod(0o600)

        # Synthetic War3_Maps repo with 1 updated map + 1 brand-new map
        self.repo = self.root / "war3-maps"
        make_synthetic_hm3w(self.repo / "maps/afterlife-4.0/dist/afterlife-4.33-ai.w3x", "|cffff0000Afterlife v4.33 AI|r", 12, b"NEW433")
        (self.repo / "maps/afterlife-4.0/map.json").write_text(json.dumps({
            "output": "afterlife-4.33-ai.w3x",
            "release": {"version": "4.33", "title": "Afterlife v4.33 AI"},
        }))
        make_synthetic_hm3w(self.repo / "maps/castle-defense-ai/dist/castle-defense-1.0.w3x", "Castle Defense AI v1.0", 8, b"NEWCASTLE")
        (self.repo / "maps/castle-defense-ai/map.json").write_text(json.dumps({
            "output": "castle-defense-1.0.w3x",
            "release": {"version": "1.0", "title": "Castle Defense AI v1.0"},
        }))

        self.profile = self.root / "profile.json"
        self.profile.write_text(json.dumps({
            "version": 1,
            "source": str(self.repo),
            "instance_dir": str(self.instance),
            "bindings": {"afterlife-4.0": {"preset_id": "afterlife-4-1-1a725afc"}},
            "auto_register_new": True,
            "prune_old_maps": True,
        }))

    def _start_fake_reloader(self, responses):
        """Background thread simulating ICCupSupervisor responding to reload-request.json."""
        stop = threading.Event()
        req_file = self.instance / "data/state/supervisor/reload-request.json"
        status_file = self.instance / "data/state/supervisor/reload-status.json"
        seen = set()

        def worker():
            idx = 0
            while not stop.is_set():
                if req_file.is_file():
                    req = json.loads(req_file.read_text())
                    rid = req["request_id"]
                    if rid not in seen:
                        seen.add(rid)
                        reply = dict(responses[min(idx, len(responses) - 1)])
                        idx += 1
                        reply["request_id"] = rid
                        status_file.write_text(json.dumps(reply))
                        status_file.chmod(0o600)
                time.sleep(0.05)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        self.addCleanup(lambda: (stop.set(), t.join(timeout=2)))

    def test_hm3w_parser_sanitizes_color_codes_and_rejects_invalid(self):
        p = self.repo / "maps/afterlife-4.0/dist/afterlife-4.33-ai.w3x"
        info = sync.parse_hm3w(p)
        self.assertEqual(info.title, "Afterlife v4.33 AI")
        self.assertEqual(info.max_players, 12)
        bad = self.root / "notamap.w3x"
        bad.write_bytes(b"NOPE" * 200)
        with self.assertRaises(sync.SyncError):
            sync.parse_hm3w(bad)

    def test_sync_updates_bound_preset_auto_registers_new_and_prunes_old(self):
        self._start_fake_reloader([{"version": 1, "state": "applied"}])
        rc = sync.main(["--profile", str(self.profile), "sync", "--timeout", "10"])
        self.assertEqual(rc, 0)
        presets = {p["id"]: p for p in json.loads((self.instance / "data/config/presets.json").read_text())["presets"]}
        # Bound preset updated, preserving existing start/vote/ai settings
        self.assertEqual(presets["afterlife-4-1-1a725afc"]["map_filename"], "afterlife-4.33-ai.w3x")
        self.assertEqual(presets["afterlife-4-1-1a725afc"]["lobby_name"], "Afterlife v4.33 AI")
        self.assertEqual(presets["afterlife-4-1-1a725afc"]["start"]["autostart_players"], 8)
        # Brand-new map auto-registered and appended to map_cycle
        self.assertIn("castle-defense-ai", presets)
        self.assertEqual(presets["castle-defense-ai"]["ai"], {"enabled": True, "target": 7, "skill": 1})
        cycle = json.loads((self.instance / "data/config/supervisor.json").read_text())["gameplay"]["map_cycle"]
        self.assertEqual(cycle, ["x-hero-siege-633b", "afterlife-4-1-1a725afc", "castle-defense-ai"])
        # Old superseded map automatically pruned after applied confirmation
        self.assertFalse((self.instance / "data/maps/afterlife-4.32-ai.w3x").exists())
        self.assertTrue((self.instance / "data/maps/afterlife-4.33-ai.w3x").exists())
        self.assertTrue((self.instance / "data/maps/castle-defense-1.0.w3x").exists())

    def test_add_standalone_map_with_auto_ai_fallback_and_remove(self):
        standalone = self.root / "Legion TD AI v3.w3x"
        make_synthetic_hm3w(standalone, "|cff00ff00Legion TD AI v3|r", 8, b"LEGION")
        # First reload rejects AI evidence -> CLI retries automatically with ai.enabled=false -> succeeds!
        self._start_fake_reloader([
            {"version": 1, "state": "rejected", "error_type": "AIEvidenceError", "reason": "PRESET_AI_EVIDENCE_REJECTED"},
            {"version": 1, "state": "applied"},
            {"version": 1, "state": "applied"},
        ])
        rc = sync.main(["--profile", str(self.profile), "add", str(standalone), "--open-now", "--timeout", "10"])
        self.assertEqual(rc, 0)
        presets = {p["id"]: p for p in json.loads((self.instance / "data/config/presets.json").read_text())["presets"]}
        self.assertIn("legion-td-ai-v3", presets)
        self.assertFalse(presets["legion-td-ai-v3"]["ai"]["enabled"])
        cycle = json.loads((self.instance / "data/config/supervisor.json").read_text())["gameplay"]["map_cycle"]
        self.assertIn("legion-td-ai-v3", cycle)
        # Now remove it with --delete-map
        rc = sync.main(["--profile", str(self.profile), "remove", "legion-td-ai-v3", "--delete-map", "--timeout", "10"])
        self.assertEqual(rc, 0)
        cycle2 = json.loads((self.instance / "data/config/supervisor.json").read_text())["gameplay"]["map_cycle"]
        self.assertNotIn("legion-td-ai-v3", cycle2)
        self.assertFalse((self.instance / "data/maps/Legion TD AI v3.w3x").exists())

    def test_rejected_reload_rolls_back_configs_automatically(self):
        before_presets = (self.instance / "data/config/presets.json").read_bytes()
        before_sup = (self.instance / "data/config/supervisor.json").read_bytes()
        self._start_fake_reloader([{"version": 1, "state": "rejected", "error_type": "ValueError", "reason": "MAP_REQUIRES_NEWER_WARCRAFT"}])
        rc = sync.main(["--profile", str(self.profile), "sync", "--timeout", "10"])
        self.assertEqual(rc, 2)
        self.assertEqual((self.instance / "data/config/presets.json").read_bytes(), before_presets)
        self.assertEqual((self.instance / "data/config/supervisor.json").read_bytes(), before_sup)


if __name__ == "__main__":
    unittest.main()
