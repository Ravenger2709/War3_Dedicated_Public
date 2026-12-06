"""Safe, idle-only catalog reload request/status protocol for ICCupSupervisor.

Operators or host-side map sync tools write ``reload-request.json`` into the
private runtime directory (0600, owned by the runtime UID, never symlinked).
The supervisor never applies a reload while any human player is in a lobby or
any match is active; it preflights all maps and presets before stopping the
running native process, and writes durable status to ``reload-status.json``.
"""
from datetime import datetime, timezone
from pathlib import Path
import re

from .files import atomic_json, private_json

RELOAD_REQUEST_FILE = 'reload-request.json'
RELOAD_STATUS_FILE = 'reload-status.json'
_HEX32 = re.compile(r'[0-9a-f]{32}')
_REASON = re.compile(r'[a-z0-9][a-z0-9_-]{0,31}')
_PRESET_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,31}')
_TERMINAL_STATES = frozenset({'applied', 'rejected', 'failed'})


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def parse_reload_request(obj):
    if not isinstance(obj, dict):
        raise ValueError('RELOAD_REQUEST_SCHEMA')
    allowed = {'version', 'request_id', 'reason', 'focus_preset'}
    if set(obj) - allowed or not {'version', 'request_id'}.issubset(obj):
        raise ValueError('RELOAD_REQUEST_SCHEMA')
    if type(obj['version']) is not int or obj['version'] != 1:
        raise ValueError('RELOAD_REQUEST_VERSION')
    req_id = obj['request_id']
    if not isinstance(req_id, str) or _HEX32.fullmatch(req_id) is None:
        raise ValueError('RELOAD_REQUEST_ID')
    reason = obj.get('reason', 'map_sync')
    if not isinstance(reason, str) or _REASON.fullmatch(reason) is None:
        raise ValueError('RELOAD_REQUEST_REASON')
    focus = obj.get('focus_preset')
    if focus is not None and (not isinstance(focus, str) or _PRESET_ID.fullmatch(focus) is None):
        raise ValueError('RELOAD_REQUEST_FOCUS')
    return {
        'version': 1,
        'request_id': req_id,
        'reason': reason,
        'focus_preset': focus,
    }


def read_reload_request(runtime_dir):
    """Read and validate reload-request.json if present; return None if absent."""
    path = Path(runtime_dir) / RELOAD_REQUEST_FILE
    if not path.exists() and not path.is_symlink():
        return None
    obj = private_json(path, limit=4096)
    return parse_reload_request(obj)


def read_last_handled_id(runtime_dir):
    """Return the last terminal request_id recorded in reload-status.json, if any."""
    path = Path(runtime_dir) / RELOAD_STATUS_FILE
    if not path.exists() or path.is_symlink():
        return None
    try:
        obj = private_json(path, limit=32768)
    except (OSError, ValueError):
        return None
    if (isinstance(obj, dict) and obj.get('version') == 1
            and obj.get('state') in _TERMINAL_STATES
            and isinstance(obj.get('request_id'), str)
            and _HEX32.fullmatch(obj['request_id']) is not None):
        return obj['request_id']
    return None


def write_reload_status(runtime_dir, payload):
    doc = {'version': 1, 'updated_at': now_iso(), **payload}
    atomic_json(Path(runtime_dir) / RELOAD_STATUS_FILE, doc, sync_parent=True)
    return doc


def reload_gameplay_config(config_path, current_config):
    """Re-read only validated gameplay settings from the supervisor's own config file.

    Structural runtime fields (mode, runtime_dir, hostbot, http, iccup) must
    remain unchanged during a hot catalog reload.
    """
    from src.supervisor.config import load_config
    reloaded = load_config(config_path)
    for key in ('mode', 'runtime_dir', 'hostbot', 'http', 'iccup'):
        if reloaded.get(key) != current_config.get(key):
            raise ValueError('RELOAD_STRUCTURAL_CONFIG_CHANGED')
    if 'gameplay' not in reloaded:
        raise ValueError('RELOAD_GAMEPLAY_MISSING')
    return dict(reloaded['gameplay'])
