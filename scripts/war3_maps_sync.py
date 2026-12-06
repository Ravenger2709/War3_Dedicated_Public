#!/usr/bin/env python3
"""Operator CLI for syncing Warcraft III maps, auto-registering presets, and triggering idle hot-reload.

Stdlib-only. Supports both local instances (--instance) and remote SSH hosts
(--ssh-host + --remote-dir) without requiring sudo or restarting Docker/Wine/Star.
"""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time

DEFAULT_PROFILE = Path.home() / ".config" / "war3-maps-sync" / "default.json"
MAX_MAP_BYTES = 128 * 1024 * 1024
MAP_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. ()+-]{0,119}\.(?:w3x|w3m)", re.I)
PRESET_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
COLOR_CODE_RE = re.compile(r"\|c[0-9A-Fa-f]{8}|\|r")
BAD_LOBBY_CHARS = set("#=[]|\\")


class SyncError(RuntimeError):
    """Expected operator-facing validation or transport failure."""


@dataclass(frozen=True)
class HM3WInfo:
    filename: str
    size: int
    sha256: str
    title: str
    flags: int
    max_players: int


@dataclass(frozen=True)
class SourceMap:
    slug: str
    path: Path
    info: HM3WInfo
    version: str
    title: str
    ai_hint: bool


def sanitize_lobby_name(raw, fallback="Custom Map"):
    text = COLOR_CODE_RE.sub("", str(raw or ""))
    text = "".join(ch if ch.isprintable() and ch not in BAD_LOBBY_CHARS else " " for ch in text)
    text = " ".join(text.split()).strip()
    if not text:
        text = fallback
    encoded = text.encode("utf-8")[:24]
    trimmed = encoded.decode("utf-8", errors="ignore").strip()
    return trimmed or fallback


def make_preset_id(seed):
    text = str(seed or "").lower()
    text = re.sub(r"\.(?:w3x|w3m)$", "", text)
    text = re.sub(r"[^a-z0-9_-]+", "-", text).strip("-_")
    if not text or not text[0].isalnum():
        text = "map-" + (text or secrets.token_hex(4))
    text = text[:32].rstrip("-_")
    if not PRESET_ID_RE.fullmatch(text):
        raise SyncError(f"Cannot derive valid preset ID from {seed!r}")
    return text


def parse_hm3w(path):
    """Validate and parse the classic HM3W header of a .w3x/.w3m file without StormLib."""
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise SyncError(f"Map file not found or symlinked: {path}")
    filename = path.name
    if ".." in filename or not MAP_NAME_RE.fullmatch(filename):
        raise SyncError(f"Unsupported map filename for hostbot: {filename!r}")
    size = path.stat().st_size
    if size < 512 or size > MAX_MAP_BYTES:
        raise SyncError(f"Map size out of bounds ({size} bytes): {filename}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        header = stream.read(512)
        digest.update(header)
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    if len(header) < 512 or header[:4] != b"HM3W":
        raise SyncError(f"Not a valid Warcraft III HM3W map file: {filename}")
    nul = header.find(b"\x00", 8)
    if nul == -1 or nul + 9 > len(header):
        raise SyncError(f"Malformed HM3W header in map: {filename}")
    raw_title = header[8:nul].decode("utf-8", errors="replace")
    flags, players = struct.unpack_from("<II", header, nul + 1)
    max_players = max(2, min(12, players if players else 12))
    title = sanitize_lobby_name(raw_title, fallback=sanitize_lobby_name(path.stem))
    return HM3WInfo(
        filename=filename,
        size=size,
        sha256=digest.hexdigest(),
        title=title,
        flags=flags,
        max_players=max_players,
    )


def discover_repo_maps(source_dir):
    """Discover built maps from a map workspace with maps/<slug>/map.json + dist/<output>."""
    root = Path(source_dir).expanduser().resolve()
    maps_root = root / "maps"
    if not maps_root.is_dir():
        raise SyncError(f"Map repository directory missing 'maps/': {root}")
    found = []
    for manifest_path in sorted(maps_root.glob("*/map.json")):
        slug = manifest_path.parent.name
        try:
            meta = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SyncError(f"Failed to read {manifest_path}: {exc}") from None
        output = meta.get("output")
        if not isinstance(output, str) or not output:
            dist_files = sorted((manifest_path.parent / "dist").glob("*.w3[xm]"))
            if len(dist_files) != 1:
                raise SyncError(f"Cannot determine unique dist map for {slug}")
            dist_path = dist_files[0]
        else:
            dist_path = manifest_path.parent / "dist" / output
        if not dist_path.is_file():
            raise SyncError(f"Built map missing for {slug}: {dist_path}")
        info = parse_hm3w(dist_path)
        release = meta.get("release") if isinstance(meta.get("release"), dict) else {}
        version = str(release.get("version") or "").strip()
        raw_title = (
            release.get("title")
            or (meta.get("header_title") or {}).get("to")
            or info.title
        )
        title = sanitize_lobby_name(raw_title, fallback=info.title)
        ai_hint = bool(
            re.search(r"\bai\b", f"{slug} {raw_title} {info.filename}", re.I)
            or any(k in meta for k in ("policy", "tactics", "avoidance", "surround"))
            or any(str(v).endswith(".ai") for v in (meta.get("overlay") or {}))
        )
        found.append(SourceMap(
            slug=slug,
            path=dist_path,
            info=info,
            version=version,
            title=title,
            ai_hint=ai_hint,
        ))
    return found


def build_default_preset(preset_id_val, filename, lobby_title, max_players, *,
                         ai_enabled=False, ai_target=None, ai_skill=1,
                         autostart_enabled=False, autostart_players=None,
                         vote_min_players=2):
    if not PRESET_ID_RE.fullmatch(preset_id_val):
        raise SyncError(f"Invalid preset ID: {preset_id_val!r}")
    clean_title = sanitize_lobby_name(lobby_title)
    cap = max(2, min(12, int(max_players)))
    auto_count = cap if autostart_players is None else max(2, min(cap, int(autostart_players)))
    auto_count = min(auto_count, cap)
    vote_min = max(1 if ai_enabled else 2, min(cap, int(vote_min_players)))
    entry = {
        "id": preset_id_val,
        "enabled": True,
        "map_filename": filename,
        "lobby_name": clean_title,
        "start": {
            "autostart_enabled": bool(autostart_enabled),
            "autostart_players": auto_count,
            "countdown_seconds": 5,
        },
        "vote": {
            "enabled": True,
            "min_players": vote_min,
            "required_percent": 60,
            "timeout": 60,
            "cooldown": 30,
        },
    }
    if ai_enabled:
        target = min(11, max(1, cap - 1)) if ai_target is None else max(1, min(cap, int(ai_target)))
        entry["ai"] = {
            "enabled": True,
            "target": target,
            "skill": max(0, min(2, int(ai_skill))),
        }
    else:
        entry["ai"] = {"enabled": False, "target": min(6, cap), "skill": 1}
    return entry


def _atomic_write_private(path, data_bytes):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class LocalTarget:
    """Direct local filesystem instance target (no SSH, no sudo)."""
    def __init__(self, instance_dir):
        self.root = Path(instance_dir).expanduser().resolve()
        if not (self.root / "data/config").is_dir() or not (self.root / "data/maps").is_dir():
            raise SyncError(f"Not a valid war3 instance directory: {self.root}")

    def read_state(self):
        def load_opt(rel):
            p = self.root / rel
            if not p.is_file():
                return None
            return json.loads(p.read_bytes().decode("utf-8"))

        maps = {}
        for p in sorted((self.root / "data/maps").iterdir()):
            if p.is_file() and not p.is_symlink() and p.suffix.lower() in (".w3x", ".w3m"):
                h = hashlib.sha256()
                with p.open("rb") as f:
                    while chunk := f.read(1024 * 1024):
                        h.update(chunk)
                maps[p.name] = {"size": p.stat().st_size, "sha256": h.hexdigest()}
        return {
            "presets": load_opt("data/config/presets.json"),
            "supervisor": load_opt("data/config/supervisor.json"),
            "amp_settings": load_opt("data/config/amp-settings.json"),
            "maps": maps,
            "status": load_opt("data/state/supervisor/status.json"),
            "reload_status": load_opt("data/state/supervisor/reload-status.json"),
        }

    def upload_map(self, local_path, filename, expected_sha256):
        dest = self.root / "data/maps" / filename
        data = Path(local_path).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise SyncError(f"Local map changed during upload: {filename}")
        _atomic_write_private(dest, data)

    def write_configs(self, presets, supervisor, amp_settings):
        backup = self.root / "control/map-sync-backup"
        backup.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name, doc in (
            ("presets.json", presets),
            ("supervisor.json", supervisor),
            ("amp-settings.json", amp_settings),
        ):
            if doc is None:
                continue
            target = self.root / "data/config" / name
            if target.is_file():
                shutil.copy2(target, backup / name)
            _atomic_write_private(target, (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))

    def rollback_configs(self):
        backup = self.root / "control/map-sync-backup"
        restored = []
        for name in ("presets.json", "supervisor.json", "amp-settings.json"):
            src = backup / name
            if src.is_file():
                _atomic_write_private(self.root / "data/config" / name, src.read_bytes())
                restored.append(name)
        return restored

    def write_reload_request(self, request_id, reason="map_sync", focus_preset=None):
        payload = {"version": 1, "request_id": request_id, "reason": reason}
        if focus_preset is not None:
            payload["focus_preset"] = focus_preset
        _atomic_write_private(
            self.root / "data/state/supervisor/reload-request.json",
            (json.dumps(payload, indent=2) + "\n").encode("utf-8"),
        )

    def read_reload_status(self):
        def load_opt(rel):
            p = self.root / rel
            return json.loads(p.read_bytes().decode("utf-8")) if p.is_file() else None
        return {
            "reload_status": load_opt("data/state/supervisor/reload-status.json"),
            "status": load_opt("data/state/supervisor/status.json"),
        }

    def prune_maps(self, filenames):
        removed = []
        for name in filenames:
            if "/" in name or "\\" in name or ".." in name:
                continue
            target = self.root / "data/maps" / name
            if target.is_file() and not target.is_symlink():
                target.unlink()
                removed.append(name)
        return removed


class SshTarget:
    """Remote instance target over non-interactive SSH (no sudo required)."""
    def __init__(self, ssh_host, remote_dir):
        if not ssh_host or any(c.isspace() for c in ssh_host):
            raise SyncError(f"Invalid SSH host: {ssh_host!r}")
        if not remote_dir or not remote_dir.startswith("/") or ".." in Path(remote_dir).parts:
            raise SyncError(f"Invalid remote instance directory: {remote_dir!r}")
        self.ssh_host = ssh_host
        self.remote_dir = remote_dir

    def _run_remote_py(self, script, *, stdin_bytes=b"", timeout=60):
        cmd = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            self.ssh_host, "python3", "-B", "-c", script, self.remote_dir,
        ]
        result = subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout)
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace").strip()
            raise SyncError(f"Remote SSH operation failed ({result.returncode}): {err[-400:]}")
        return result.stdout

    def read_state(self):
        script = r"""
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
def load_opt(rel):
    p = root / rel
    return json.loads(p.read_bytes().decode("utf-8")) if p.is_file() else None
maps = {}
for p in sorted((root / "data/maps").iterdir()):
    if p.is_file() and not p.is_symlink() and p.suffix.lower() in (".w3x", ".w3m"):
        h = hashlib.sha256()
        with p.open("rb") as f:
            while True:
                chunk = f.read(1048576)
                if not chunk:
                    break
                h.update(chunk)
        maps[p.name] = {"size": p.stat().st_size, "sha256": h.hexdigest()}
print(json.dumps({
    "presets": load_opt("data/config/presets.json"),
    "supervisor": load_opt("data/config/supervisor.json"),
    "amp_settings": load_opt("data/config/amp-settings.json"),
    "maps": maps,
    "status": load_opt("data/state/supervisor/status.json"),
    "reload_status": load_opt("data/state/supervisor/reload-status.json"),
}))
"""
        return json.loads(self._run_remote_py(script, timeout=60).decode("utf-8"))

    def upload_map(self, local_path, filename, expected_sha256):
        data = Path(local_path).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise SyncError(f"Local map changed during upload: {filename}")
        script = r"""
import hashlib, os, sys, tempfile
from pathlib import Path
root = Path(sys.argv[1])
filename = sys.argv[2]
expected = sys.argv[3]
dest = root / "data/maps" / filename
data = sys.stdin.buffer.read()
actual = hashlib.sha256(data).hexdigest()
if actual != expected:
    raise SystemExit("SHA256 mismatch on remote upload: " + actual)
fd, tmp = tempfile.mkstemp(prefix=".upload.", dir=dest.parent)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)
"""
        cmd = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            self.ssh_host, "python3", "-B", "-c", script, self.remote_dir, filename, expected_sha256,
        ]
        result = subprocess.run(cmd, input=data, capture_output=True, timeout=180)
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace").strip()
            raise SyncError(f"Map upload failed for {filename}: {err[-400:]}")

    def write_configs(self, presets, supervisor, amp_settings):
        payload = json.dumps({
            "presets.json": presets,
            "supervisor.json": supervisor,
            "amp-settings.json": amp_settings,
        }, ensure_ascii=False).encode("utf-8")
        script = r"""
import json, os, shutil, sys, tempfile
from pathlib import Path
root = Path(sys.argv[1])
docs = json.loads(sys.stdin.buffer.read().decode("utf-8"))
backup = root / "control/map-sync-backup"
backup.mkdir(parents=True, exist_ok=True, mode=0o700)
for name, doc in docs.items():
    if doc is None:
        continue
    target = root / "data/config" / name
    if target.is_file():
        shutil.copy2(target, backup / name)
    data = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix="." + name + ".", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
"""
        self._run_remote_py(script, stdin_bytes=payload, timeout=30)

    def rollback_configs(self):
        script = r"""
import json, os, sys, tempfile
from pathlib import Path
root = Path(sys.argv[1])
backup = root / "control/map-sync-backup"
restored = []
for name in ("presets.json", "supervisor.json", "amp-settings.json"):
    src = backup / name
    if src.is_file():
        target = root / "data/config" / name
        data = src.read_bytes()
        fd, tmp = tempfile.mkstemp(prefix="." + name + ".", dir=target.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        restored.append(name)
print(json.dumps(restored))
"""
        return json.loads(self._run_remote_py(script, timeout=30).decode("utf-8"))

    def write_reload_request(self, request_id, reason="map_sync", focus_preset=None):
        req = {"version": 1, "request_id": request_id, "reason": reason}
        if focus_preset is not None:
            req["focus_preset"] = focus_preset
        payload = (json.dumps(req, indent=2) + "\n").encode("utf-8")
        script = r"""
import os, sys, tempfile
from pathlib import Path
root = Path(sys.argv[1])
target = root / "data/state/supervisor/reload-request.json"
data = sys.stdin.buffer.read()
fd, tmp = tempfile.mkstemp(prefix=".reload-req.", dir=target.parent)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)
"""
        self._run_remote_py(script, stdin_bytes=payload, timeout=30)

    def read_reload_status(self):
        script = r"""
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
def load_opt(rel):
    p = root / rel
    return json.loads(p.read_bytes().decode("utf-8")) if p.is_file() else None
print(json.dumps({
    "reload_status": load_opt("data/state/supervisor/reload-status.json"),
    "status": load_opt("data/state/supervisor/status.json"),
}))
"""
        return json.loads(self._run_remote_py(script, timeout=20).decode("utf-8"))

    def prune_maps(self, filenames):
        payload = json.dumps(list(filenames)).encode("utf-8")
        script = r"""
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
names = json.loads(sys.stdin.buffer.read().decode("utf-8"))
removed = []
for name in names:
    if "/" in name or "\\" in name or ".." in name:
        continue
    p = root / "data/maps" / name
    if p.is_file() and not p.is_symlink():
        p.unlink()
        removed.append(name)
print(json.dumps(removed))
"""
        return json.loads(self._run_remote_py(script, stdin_bytes=payload, timeout=30).decode("utf-8"))


def _match_preset_for_source(source_map, presets_by_id, bindings):
    binding = bindings.get(source_map.slug)
    if isinstance(binding, dict) and binding.get("preset_id") in presets_by_id:
        return binding["preset_id"], binding
    candidate = make_preset_id(source_map.slug)
    if candidate in presets_by_id:
        return candidate, binding or {}
    # Match by normalized filename prefix (e.g. afterlife-4.32-ai.w3x -> afterlife-4.33-ai.w3x)
    stem_prefix = re.sub(r"[-_ ]?v?[0-9]+(?:\.[0-9]+)*.*$", "", source_map.info.filename, flags=re.I).lower()
    if len(stem_prefix) >= 4:
        matches = [
            pid for pid, entry in presets_by_id.items()
            if pid != "manual" and str(entry.get("map_filename", "")).lower().startswith(stem_prefix)
        ]
        if len(matches) == 1:
            return matches[0], binding or {}
    return None, binding or {}


def _format_lobby_name(source_map, binding):
    template = binding.get("lobby_name_template") if isinstance(binding, dict) else None
    if isinstance(template, str) and template:
        raw = template.format(version=source_map.version, title=source_map.title, slug=source_map.slug)
        return sanitize_lobby_name(raw, fallback=source_map.title)
    return sanitize_lobby_name(source_map.title, fallback=source_map.info.title)


def _wait_for_reload(target, request_id, timeout_seconds):
    deadline = time.monotonic() + max(5, timeout_seconds)
    last_state = None
    while time.monotonic() < deadline:
        snapshot = target.read_reload_status()
        rs = snapshot.get("reload_status") or {}
        if rs.get("request_id") == request_id:
            state = rs.get("state")
            if state != last_state:
                last_state = state
                if state == "waiting_idle":
                    print(
                        f"Bot busy (phase={rs.get('phase')}, players={rs.get('players')}, "
                        f"active_matches={rs.get('active_matches')}); reload armed and waiting for idle window...",
                        flush=True,
                    )
                elif state == "reloading":
                    print("Bot idle — reloading native catalog (Star/iCCup stays connected)...", flush=True)
            if state in ("applied", "rejected", "failed"):
                return rs
        time.sleep(1.5)
    return {"request_id": request_id, "state": last_state or "timeout"}


def _unreferenced_old_maps(old_filenames, presets_doc, current_maps):
    referenced = {
        entry.get("map_filename")
        for entry in (presets_doc.get("presets") or [])
        if isinstance(entry, dict) and entry.get("map_filename")
    }
    return sorted(
        name for name in old_filenames
        if name in current_maps and name not in referenced and name != "selected.w3x"
    )


def apply_and_reload(target, *, uploads, presets_doc, supervisor_doc, amp_doc,
                     replaced_files, focus_preset=None, reason="map_sync",
                     wait=True, timeout=60, prune=True, dry_run=False):
    if dry_run:
        return {"dry_run": True, "uploads": [f for _, f, _ in uploads], "replaced": sorted(replaced_files)}
    for local_path, filename, sha in uploads:
        print(f"Uploading {filename} ({Path(local_path).stat().st_size / 1024:.0f} KiB)...", flush=True)
        target.upload_map(local_path, filename, sha)
    target.write_configs(presets_doc, supervisor_doc, amp_doc)
    request_id = secrets.token_hex(16)
    target.write_reload_request(request_id, reason=reason, focus_preset=focus_preset)
    print(f"Triggered idle catalog hot-reload (request_id={request_id[:12]})...", flush=True)
    if not wait:
        return {"request_id": request_id, "state": "queued"}
    result = _wait_for_reload(target, request_id, timeout)
    state = result.get("state")
    if state == "rejected":
        restored = target.rollback_configs()
        raise SyncError(
            f"Bot preflight REJECTED reload ({result.get('error_type')}: {result.get('reason')}). "
            f"Configs automatically rolled back: {', '.join(restored)}."
        )
    if state == "failed":
        raise SyncError(f"Reload failed inside supervisor: {result.get('reason')}")
    pruned = []
    if state == "applied" and prune and replaced_files:
        fresh = target.read_state()
        to_remove = _unreferenced_old_maps(replaced_files, presets_doc, fresh["maps"])
        if to_remove:
            pruned = target.prune_maps(to_remove)
    return {**result, "pruned": pruned}


def cmd_sync(args, profile, target):
    source_dir = args.source or profile.get("source")
    if not source_dir:
        raise SyncError("Specify --source /path/to/War3_Maps (or set 'source' in profile JSON).")
    source_maps = discover_repo_maps(source_dir)
    if args.only:
        wanted = set(args.only)
        source_maps = [m for m in source_maps if m.slug in wanted]
        if not source_maps:
            raise SyncError(f"No maps matched --only: {sorted(wanted)}")

    state = target.read_state()
    presets_doc = state["presets"]
    supervisor_doc = state["supervisor"]
    amp_doc = state["amp_settings"]
    remote_maps = state["maps"]
    if not isinstance(presets_doc, dict) or not isinstance(supervisor_doc, dict):
        raise SyncError("Target instance is missing data/config/presets.json or supervisor.json.")

    presets_list = list(presets_doc.get("presets") or [])
    presets_by_id = {entry["id"]: entry for entry in presets_list if isinstance(entry, dict) and "id" in entry}
    map_cycle = list((supervisor_doc.get("gameplay") or {}).get("map_cycle") or [])
    bindings = profile.get("bindings") or {}
    auto_register = profile.get("auto_register_new", True) if args.auto_register is None else args.auto_register
    prune = profile.get("prune_old_maps", True) if args.prune is None else args.prune

    uploads = []
    replaced_files = set()
    changes = []
    cycle_changed = False

    for sm in source_maps:
        pid, binding = _match_preset_for_source(sm, presets_by_id, bindings)
        desired_lobby = _format_lobby_name(sm, binding)
        remote_file = remote_maps.get(sm.info.filename)
        needs_upload = remote_file is None or remote_file.get("sha256") != sm.info.sha256

        if pid is not None:
            entry = dict(presets_by_id[pid])
            old_filename = entry.get("map_filename")
            old_lobby = entry.get("lobby_name")
            entry_changed = (old_filename != sm.info.filename) or (old_lobby != desired_lobby)
            if not needs_upload and not entry_changed:
                continue
            if old_filename and old_filename != sm.info.filename:
                replaced_files.add(old_filename)
            entry["map_filename"] = sm.info.filename
            entry["lobby_name"] = desired_lobby
            presets_by_id[pid] = entry
            for idx, item in enumerate(presets_list):
                if item.get("id") == pid:
                    presets_list[idx] = entry
                    break
            if needs_upload:
                uploads.append((sm.path, sm.info.filename, sm.info.sha256))
            changes.append(f"UPDATE {pid}: {old_filename} ({old_lobby}) -> {sm.info.filename} ({desired_lobby})")
        elif auto_register:
            new_pid = make_preset_id(binding.get("preset_id") or sm.slug)
            suffix = 2
            base_pid = new_pid
            while new_pid in presets_by_id:
                new_pid = f"{base_pid[:28]}-{suffix}"
                suffix += 1
            entry = build_default_preset(
                new_pid, sm.info.filename, desired_lobby, sm.info.max_players,
                ai_enabled=sm.ai_hint, autostart_enabled=False, vote_min_players=2,
            )
            presets_list.append(entry)
            presets_by_id[new_pid] = entry
            if new_pid not in map_cycle:
                map_cycle.append(new_pid)
                cycle_changed = True
            if needs_upload:
                uploads.append((sm.path, sm.info.filename, sm.info.sha256))
            changes.append(f"ADD {new_pid}: {sm.info.filename} ({desired_lobby}, ai={sm.ai_hint}) + append to map_cycle")

    if not changes:
        print("All maps and presets are already up to date.")
        return 0

    for line in changes:
        print(" -", line)

    new_presets = {**presets_doc, "presets": presets_list}
    new_supervisor = None
    new_amp = None
    if cycle_changed:
        new_supervisor = json.loads(json.dumps(supervisor_doc))
        new_supervisor["gameplay"]["map_cycle"] = map_cycle
        if isinstance(amp_doc, dict):
            new_amp = {**amp_doc, "map_cycle": map_cycle}

    res = apply_and_reload(
        target,
        uploads=uploads,
        presets_doc=new_presets,
        supervisor_doc=new_supervisor,
        amp_doc=new_amp,
        replaced_files=replaced_files,
        focus_preset=args.open_now,
        reason="map_sync",
        wait=not args.no_wait,
        timeout=args.timeout,
        prune=prune,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_add(args, profile, target):
    map_path = Path(args.map_file).expanduser().resolve()
    info = parse_hm3w(map_path)
    state = target.read_state()
    presets_doc = state["presets"]
    supervisor_doc = state["supervisor"]
    amp_doc = state["amp_settings"]
    remote_maps = state["maps"]
    if not isinstance(presets_doc, dict) or not isinstance(supervisor_doc, dict):
        raise SyncError("Target instance is missing data/config/presets.json or supervisor.json.")

    presets_list = list(presets_doc.get("presets") or [])
    presets_by_id = {entry["id"]: entry for entry in presets_list if isinstance(entry, dict) and "id" in entry}
    map_cycle = list((supervisor_doc.get("gameplay") or {}).get("map_cycle") or [])

    pid = args.preset_id or make_preset_id(map_path.stem)
    if pid == "manual":
        raise SyncError("Preset ID 'manual' is reserved.")
    lobby_title = sanitize_lobby_name(args.lobby_name or info.title)
    replaced_files = set()

    if pid in presets_by_id:
        entry = dict(presets_by_id[pid])
        old_fn = entry.get("map_filename")
        if old_fn and old_fn != info.filename:
            replaced_files.add(old_fn)
        entry["map_filename"] = info.filename
        if args.lobby_name:
            entry["lobby_name"] = lobby_title
        if args.ai is not None:
            ai_cfg = dict(entry.get("ai") or {})
            ai_cfg["enabled"] = args.ai
            if args.ai:
                ai_cfg["target"] = args.ai_target or min(11, max(1, info.max_players - 1))
                ai_cfg["skill"] = args.ai_skill
            entry["ai"] = ai_cfg
        for idx, item in enumerate(presets_list):
            if item.get("id") == pid:
                presets_list[idx] = entry
                break
        action = f"UPDATE {pid}: {old_fn} -> {info.filename} ({entry.get('lobby_name')})"
    else:
        auto_ai = args.ai is None and bool(re.search(r"\bai\b", f"{info.filename} {info.title}", re.I))
        ai_enabled = bool(args.ai) if args.ai is not None else auto_ai
        entry = build_default_preset(
            pid, info.filename, lobby_title, info.max_players,
            ai_enabled=ai_enabled,
            ai_target=args.ai_target,
            ai_skill=args.ai_skill,
            autostart_enabled=bool(args.autostart),
            autostart_players=args.autostart_players,
            vote_min_players=args.vote_min,
        )
        presets_list.append(entry)
        action = f"ADD {pid}: {info.filename} ({lobby_title}, ai={ai_enabled})"

    cycle_changed = False
    if not args.no_cycle and pid not in map_cycle:
        map_cycle.append(pid)
        cycle_changed = True
        action += " + append to map_cycle"

    print(" -", action)
    remote_file = remote_maps.get(info.filename)
    uploads = [] if (remote_file and remote_file.get("sha256") == info.sha256) else [(map_path, info.filename, info.sha256)]
    new_presets = {**presets_doc, "presets": presets_list}
    new_supervisor = None
    new_amp = None
    if cycle_changed:
        new_supervisor = json.loads(json.dumps(supervisor_doc))
        new_supervisor["gameplay"]["map_cycle"] = map_cycle
        if isinstance(amp_doc, dict):
            new_amp = {**amp_doc, "map_cycle": map_cycle}

    focus = pid if args.open_now else None
    try:
        res = apply_and_reload(
            target,
            uploads=uploads,
            presets_doc=new_presets,
            supervisor_doc=new_supervisor,
            amp_doc=new_amp,
            replaced_files=replaced_files,
            focus_preset=focus,
            reason="map_add",
            wait=not args.no_wait,
            timeout=args.timeout,
            prune=profile.get("prune_old_maps", True),
            dry_run=args.dry_run,
        )
    except SyncError as exc:
        if pid not in presets_by_id and auto_ai and "PRESET_AI_EVIDENCE_REJECTED" in str(exc):
            print("Map has no verified JASS AI evidence; retrying preset with ai.enabled=false...", flush=True)
            entry["ai"] = {"enabled": False, "target": min(6, info.max_players), "skill": 1}
            res = apply_and_reload(
                target,
                uploads=[],
                presets_doc=new_presets,
                supervisor_doc=new_supervisor,
                amp_doc=new_amp,
                replaced_files=replaced_files,
                focus_preset=focus,
                reason="map_add",
                wait=not args.no_wait,
                timeout=args.timeout,
                prune=profile.get("prune_old_maps", True),
                dry_run=args.dry_run,
            )
        else:
            raise
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_remove(args, profile, target):
    pid = args.preset_id
    if pid == "manual":
        raise SyncError("Cannot remove built-in 'manual' preset.")
    state = target.read_state()
    presets_doc = state["presets"]
    supervisor_doc = state["supervisor"]
    amp_doc = state["amp_settings"]
    presets_list = list(presets_doc.get("presets") or [])
    map_cycle = list((supervisor_doc.get("gameplay") or {}).get("map_cycle") or [])
    new_cycle = [x for x in map_cycle if x != pid]
    if not new_cycle:
        raise SyncError("Refusing to leave map_cycle empty.")
    removed_entry = next((p for p in presets_list if p.get("id") == pid), None)
    if removed_entry is None and pid not in map_cycle:
        raise SyncError(f"Preset not found: {pid}")
    new_presets_list = [p for p in presets_list if p.get("id") != pid]
    replaced = {removed_entry["map_filename"]} if (removed_entry and removed_entry.get("map_filename")) else set()
    new_presets = {**presets_doc, "presets": new_presets_list}
    new_supervisor = json.loads(json.dumps(supervisor_doc))
    new_supervisor["gameplay"]["map_cycle"] = new_cycle
    new_amp = {**amp_doc, "map_cycle": new_cycle} if isinstance(amp_doc, dict) else None
    print(f" - REMOVE {pid} from presets.json and map_cycle (remaining: {len(new_cycle)})")
    res = apply_and_reload(
        target,
        uploads=[],
        presets_doc=new_presets,
        supervisor_doc=new_supervisor,
        amp_doc=new_amp,
        replaced_files=replaced,
        reason="map_remove",
        wait=not args.no_wait,
        timeout=args.timeout,
        prune=bool(args.delete_map),
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


def cmd_list(args, profile, target):
    state = target.read_state()
    presets = {p["id"]: p for p in (state["presets"] or {}).get("presets", []) if "id" in p}
    cycle = ((state["supervisor"] or {}).get("gameplay") or {}).get("map_cycle") or []
    remote_maps = state["maps"]
    source_dir = args.source or profile.get("source")
    source_by_pid = {}
    if source_dir and Path(source_dir).expanduser().is_dir():
        bindings = profile.get("bindings") or {}
        for sm in discover_repo_maps(source_dir):
            pid, binding = _match_preset_for_source(sm, presets, bindings)
            if pid:
                source_by_pid[pid] = (sm, _format_lobby_name(sm, binding))
    print(f"Rotation ({len(cycle)} maps):")
    for idx, pid in enumerate(cycle, 1):
        p = presets.get(pid, {})
        fn = p.get("map_filename", "-")
        title = p.get("lobby_name", "-")
        ai = "AI" if (p.get("ai") or {}).get("enabled") else "no-AI"
        note = ""
        if pid in source_by_pid:
            sm, desired = source_by_pid[pid]
            rm = remote_maps.get(sm.info.filename)
            if fn != sm.info.filename or title != desired or not rm or rm.get("sha256") != sm.info.sha256:
                note = f"  [UPDATE AVAILABLE -> {sm.info.filename} / {desired}]"
            else:
                note = "  [up to date]"
        print(f"  {idx}. {pid:32s} | {title:24s} | {fn:34s} | {ai}{note}")
    return 0


def cmd_status(args, profile, target):
    snap = target.read_reload_status()
    s = snap.get("status") or {}
    g = s.get("game") or {}
    c = s.get("cycle") or {}
    out = {
        "state": s.get("state"),
        "ready": s.get("ready"),
        "uptime_seconds": s.get("uptime_seconds"),
        "restarts": s.get("restarts"),
        "lobby": {
            "game_name": g.get("game_name"),
            "map_name": g.get("map_name"),
            "players": g.get("players"),
            "active_games": g.get("active_games"),
        },
        "cycle": {
            "index": c.get("index"),
            "current_preset": c.get("current_preset"),
            "next_preset": c.get("next_preset"),
            "active_matches": c.get("active_matches"),
            "finished_matches": c.get("finished_matches"),
            "rotation_errors": c.get("rotation_errors"),
        },
        "last_reload": snap.get("reload_status"),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def cmd_reload(args, profile, target):
    request_id = secrets.token_hex(16)
    target.write_reload_request(request_id, reason="manual_reload", focus_preset=args.open_now)
    print(f"Triggered idle catalog hot-reload (request_id={request_id[:12]})...", flush=True)
    if args.no_wait:
        print(json.dumps({"request_id": request_id, "state": "queued"}, indent=2))
        return 0
    res = _wait_for_reload(target, request_id, args.timeout)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("state") in ("applied", "waiting_idle") else 1


def load_profile(path_arg):
    env_path = os.environ.get("WAR3_MAPS_PROFILE")
    path = Path(path_arg or env_path or DEFAULT_PROFILE).expanduser()
    if path_arg or env_path:
        if not path.is_file():
            raise SyncError(f"Profile file not found: {path}")
        return json.loads(path.read_text(encoding="utf-8"))
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def make_target(args, profile):
    instance = args.instance or profile.get("instance_dir")
    ssh_host = args.ssh_host or profile.get("ssh_host")
    remote_dir = args.remote_dir or profile.get("remote_dir")
    if instance:
        return LocalTarget(instance)
    if ssh_host and remote_dir:
        return SshTarget(ssh_host, remote_dir)
    raise SyncError(
        "Specify target via --instance <dir>, or --ssh-host <alias> --remote-dir <dir>, "
        "or configure ~/.config/war3-maps-sync/default.json."
    )


def build_parser():
    parser = argparse.ArgumentParser(
        description="Sync Warcraft III maps, auto-manage presets/rotation, and trigger idle hot-reload."
    )
    parser.add_argument("--profile", help="Path to local profile JSON (default: ~/.config/war3-maps-sync/default.json)")
    parser.add_argument("--instance", help="Local war3-dedicated instance directory")
    parser.add_argument("--ssh-host", help="SSH host alias for remote war3-dedicated instance")
    parser.add_argument("--remote-dir", help="Remote war3-dedicated instance directory on --ssh-host")

    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Sync all built maps from a map repo (maps/*/map.json + dist/*.w3x)")
    p_sync.add_argument("--source", help="Path to map repository containing maps/*/map.json")
    p_sync.add_argument("--only", action="append", help="Sync only specified map slug(s)")
    p_sync.add_argument("--open-now", metavar="PRESET_ID", help="Open this preset first after reload")
    p_sync.add_argument("--no-auto-register", dest="auto_register", action="store_false", default=None)
    p_sync.add_argument("--no-prune", dest="prune", action="store_false", default=None)
    p_sync.add_argument("--no-wait", action="store_true", help="Return immediately after writing reload request")
    p_sync.add_argument("--timeout", type=int, default=60, help="Seconds to wait for reload confirmation (default: 60)")
    p_sync.add_argument("--dry-run", action="store_true", help="Show planned changes without uploading")

    p_add = sub.add_parser("add", help="Upload a standalone .w3x/.w3m map, auto-create preset, add to rotation, and reload")
    p_add.add_argument("map_file", help="Path to .w3x or .w3m file")
    p_add.add_argument("--id", dest="preset_id", help="Explicit preset ID (default: derived from filename)")
    p_add.add_argument("--name", dest="lobby_name", help="Explicit lobby name (<=24 bytes; default: HM3W map title)")
    ai_grp = p_add.add_mutually_exclusive_group()
    ai_grp.add_argument("--ai", dest="ai", action="store_true", default=None, help="Enable AI lobby bots")
    ai_grp.add_argument("--no-ai", dest="ai", action="store_false", help="Disable AI lobby bots")
    p_add.add_argument("--ai-target", type=int, help="Target AI player count")
    p_add.add_argument("--ai-skill", type=int, default=1, choices=(0, 1, 2), help="AI difficulty (0=easy,1=normal,2=insane)")
    p_add.add_argument("--autostart", action="store_true", help="Enable autostart on new preset")
    p_add.add_argument("--autostart-players", type=int, help="Autostart player count")
    p_add.add_argument("--vote-min", type=int, default=2, help="Minimum human players for !vote (default: 2)")
    p_add.add_argument("--no-cycle", action="store_true", help="Register preset without adding to map_cycle")
    p_add.add_argument("--open-now", action="store_true", help="Open this map immediately as the next lobby")
    p_add.add_argument("--no-wait", action="store_true")
    p_add.add_argument("--timeout", type=int, default=60)
    p_add.add_argument("--dry-run", action="store_true")

    p_rm = sub.add_parser("remove", help="Remove a preset from rotation and presets.json, then reload")
    p_rm.add_argument("preset_id", help="Preset ID to remove")
    p_rm.add_argument("--delete-map", action="store_true", help="Also delete unreferenced .w3x file after reload")
    p_rm.add_argument("--no-wait", action="store_true")
    p_rm.add_argument("--timeout", type=int, default=60)
    p_rm.add_argument("--dry-run", action="store_true")

    p_list = sub.add_parser("list", help="List maps in rotation and check for updates vs --source")
    p_list.add_argument("--source", help="Path to map repository to compare versions against")

    sub.add_parser("status", help="Show live bot status and last hot-reload result")

    p_rel = sub.add_parser("reload", help="Trigger an explicit idle catalog hot-reload")
    p_rel.add_argument("--open-now", metavar="PRESET_ID", help="Focus this preset after reload")
    p_rel.add_argument("--no-wait", action="store_true")
    p_rel.add_argument("--timeout", type=int, default=60)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.profile)
        target = make_target(args, profile)
        handlers = {
            "sync": cmd_sync,
            "add": cmd_add,
            "remove": cmd_remove,
            "list": cmd_list,
            "status": cmd_status,
            "reload": cmd_reload,
        }
        return handlers[args.command](args, profile, target)
    except SyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
