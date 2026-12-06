"""Stopped-only operational inspection, cursor amendment, and journal recovery.

This module provides a clean public CLI and library API for stopped map-cycle
administration (``doctor``, ``set-next``, ``amend``, ``reconcile``) so operators
and AMP helpers never need to hand-edit SQLite cursors, ``.phase4-journals.json``,
or private ``CycleState`` internals.

Every mutating operation acquires ``SessionLease`` (non-blocking exclusive
``flock``), failing closed whenever a live supervisor owns the cycle directory.
"""
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import sys

from .cycle_state import CycleState
from .files import atomic_json, private_json
from .fs_primitives import sync_dir
from .lifecycle import scan
from .session_lease import SessionLease, SessionLeaseError


class CycleAdminError(ValueError):
    """Fixed-code operational cycle administration error."""


def _catalog_file_for_generation(root, generation):
    if not isinstance(generation, str) or not re.fullmatch(r'[0-9a-f]{32}', generation):
        return None
    path = Path(root) / ('catalog-' + generation + '.json')
    if path.exists() or path.is_symlink():
        return path
    return None


def _reconcile_catalog_close(cursor, root, event):
    """Reconcile a v2/v3 catalog close on a stopped session using catalog-<gen>.json."""
    catalog_path = _catalog_file_for_generation(root, event['session_generation'])
    if catalog_path is None:
        raise CycleAdminError('CATALOG_STATE_MISSING')
    data = private_json(catalog_path)
    if (not isinstance(data, dict)
            or data.get('generation') != event['session_generation']
            or data.get('digest') != event['manifest_sha256']):
        raise CycleAdminError('CATALOG_IDENTITY_MISMATCH')
    record = data.get('pending')
    completed = data.get('completed')
    request_id = event['request_id']
    active = isinstance(record, dict) and record.get('request_id') == request_id
    previous = isinstance(completed, dict) and completed.get('request_id') == request_id
    candidate = record if active else completed if previous else None
    if candidate is not None:
        if (candidate.get('index') != event['catalog_index']
                or candidate.get('counter') not in (None, event['host_counter'])):
            raise CycleAdminError('CATALOG_CLOSE_IDENTITY_MISMATCH')
    pending = cursor.state['pending']
    matches_pair = (
        pending is not None
        and (pending.get('session_generation'), pending.get('host_counter'))
        == (event['session_generation'], event['host_counter'])
    )
    if matches_pair and not active:
        raise CycleAdminError('CATALOG_CLOSE_RESERVATION_CONFLICT')
    if active and pending is not None and not matches_pair:
        raise CycleAdminError('CATALOG_CLOSE_RESERVATION_CONFLICT')
    allow_unbound_idle = bool(
        active and pending is None and candidate is not None
        and candidate.get('status') == 'staged'
    )
    cursor.consume_close(event, allow_unbound_idle=allow_unbound_idle)
    if active:
        updated = {
            **data,
            'version': 2,
            'pending': None,
            'completed': {
                **record,
                'counter': event['host_counter'],
                'status': 'closed',
                'outcome': 'closed',
            },
        }
        atomic_json(catalog_path, updated, sync_parent=True)


def inspect_cycle(root):
    """Return a read-only diagnostic snapshot of a cycle directory and spawn blockers."""
    root = Path(os.path.abspath(os.fspath(root)))
    report = {
        'root': str(root),
        'exists': root.is_dir(),
        'lease_available': False,
        'active_journal': None,
        'retained_journals': 0,
        'journal_limit': 1024,
        'journal_entries': [],
        'launch_claim_present': False,
        'ipc_dir_present': False,
        'cursor': None,
        'blockers': [],
    }
    if not root.is_dir():
        report['blockers'].append('cycle_dir_missing')
        return report
    try:
        with SessionLease(root, enabled=True) as lease:
            report['lease_available'] = True
            report['active_journal'] = lease.journal.name
            report['retained_journals'] = lease.journal_count
            entries = sorted(os.listdir(lease.journal_fd))
            report['journal_entries'] = entries
            claim = root / ('native-launch-' + lease.journal.name + '.json')
            ipc_dir = root / ('ipc-' + lease.journal.name)
            report['launch_claim_present'] = claim.exists() or claim.is_symlink()
            report['ipc_dir_present'] = ipc_dir.exists() or ipc_dir.is_symlink()
            if entries:
                report['blockers'].append('journal_not_empty')
            if report['launch_claim_present']:
                report['blockers'].append('launch_claim_present')
            if report['ipc_dir_present']:
                report['blockers'].append('ipc_dir_present')
            if lease.cursor.exists() or lease.cursor.with_name(lease.cursor.name + '.sqlite3').exists():
                cursor = CycleState.open_for_amendment(lease.cursor, lease)
                report['cursor'] = {
                    'version': cursor.state['version'],
                    'cycle': list(cursor.cycle),
                    'index': cursor.state['index'],
                    'current': cursor.current,
                    'next': cursor.next,
                    'pending': cursor.state['pending'],
                    'last_started': cursor.state['last_started'],
                }
                if cursor.state['pending'] is not None:
                    report['blockers'].append('pending_reservation')
    except BlockingIOError:
        report['blockers'].append('lease_held')
    except SessionLeaseError as exc:
        report['blockers'].append('lease_error:' + str(exc))
    except (OSError, ValueError) as exc:
        report['blockers'].append('cursor_error:' + str(exc))
    return report


def amend_cycle(root, new_cycle):
    """Safely amend a stopped cycle list (finishing any pending SQLite migration first)."""
    with SessionLease(root, enabled=True) as lease:
        cursor = CycleState.open_for_amendment(lease.cursor, lease)
        changed = cursor.change_cycle(list(new_cycle))
        return {
            'changed': changed,
            'cycle': list(cursor.cycle),
            'index': cursor.state['index'],
            'current': cursor.current,
        }


def set_next(root, *, preset=None, index=None):
    """Safely point a stopped, idle cycle cursor at a chosen preset or index."""
    if (preset is None) == (index is None):
        raise CycleAdminError('SPECIFY_PRESET_OR_INDEX')
    with SessionLease(root, enabled=True) as lease:
        cursor = CycleState.open_for_amendment(lease.cursor, lease)
        if cursor.state['pending'] is not None:
            raise CycleAdminError('CYCLE_PENDING_RESERVATION')
        if preset is not None:
            matches = [i for i, item in enumerate(cursor.cycle) if item == preset]
            if not matches:
                raise CycleAdminError('PRESET_NOT_IN_CYCLE')
            target_index = matches[0]
        else:
            target_index = int(index)
        changed = cursor.set_index(target_index)
        return {
            'changed': changed,
            'cycle': list(cursor.cycle),
            'index': cursor.state['index'],
            'current': cursor.current,
        }


def reconcile_stopped(root, *, clear_unbound_catalog=True):
    """Drain valid unacked events on a verified stopped cycle and advance to a clean journal.

    Refuses to run if a live supervisor holds the lease or if an unaccounted
    ``cursor.state['pending']`` reservation remains after draining all journal events.
    """
    root = Path(os.path.abspath(os.fspath(root)))
    with SessionLease(root, enabled=True) as lease:
        cursor = CycleState.open_for_amendment(lease.cursor, lease)

        def persist(event):
            payload = asdict(event)
            if event.event == 'lobby_closed':
                if event.version in (2, 3):
                    _reconcile_catalog_close(cursor, root, payload)
                else:
                    cursor.consume_close(payload)
            else:
                cursor.consume_external(payload)
            return True

        scan_result = scan(lease.journal, persist, lease=lease)
        if cursor.state['pending'] is not None:
            raise CycleAdminError('CYCLE_PENDING_UNRESOLVED')

        # If a prior run left an unbound catalog intent (counter=None), clear it cleanly
        # only when requested and verified against the active journal's session record.
        cleared_catalogs = []
        if clear_unbound_catalog:
            for name in sorted(os.listdir(lease.journal_fd)):
                match = re.fullmatch(r'session-([0-9a-f]{32})\.json', name)
                if match is None:
                    continue
                cat_path = _catalog_file_for_generation(root, match.group(1))
                if cat_path is None:
                    continue
                data = private_json(cat_path)
                pending = data.get('pending')
                if isinstance(pending, dict) and pending.get('counter') is None:
                    atomic_json(cat_path, {**data, 'pending': None}, sync_parent=True)
                    cleared_catalogs.append(cat_path.name)
                elif pending is not None:
                    raise CycleAdminError('CYCLE_CATALOG_BOUND_PENDING_UNRESOLVED')

        entries = os.listdir(lease.journal_fd)
        claim = root / ('native-launch-' + lease.journal.name + '.json')
        ipc_dir = root / ('ipc-' + lease.journal.name)
        needs_advance = bool(
            entries or claim.exists() or claim.is_symlink()
            or ipc_dir.exists() or ipc_dir.is_symlink()
        )
        new_journal = lease.advance_journal() if needs_advance else lease.journal
        sync_dir(root)
        return {
            'processed': scan_result.processed,
            'recovered_acks': scan_result.recovered_acks,
            'cleared_catalogs': cleared_catalogs,
            'journal_advanced': needs_advance,
            'active_journal': new_journal.name,
            'retained_journals': lease.journal_count,
            'index': cursor.state['index'],
            'current': cursor.current,
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description='Stopped-only map cycle administration.')
    parser.add_argument('--cycle-dir', required=True, type=Path)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('doctor', help='Inspect cycle cursor, journals, and spawn blockers.')
    p_set = sub.add_parser('set-next', help='Point a stopped idle cursor to a preset or index.')
    p_set.add_argument('--preset', default=None)
    p_set.add_argument('--index', type=int, default=None)
    p_amend = sub.add_parser('amend', help='Amend a stopped cycle list safely.')
    p_amend.add_argument('--cycle', required=True, help='Comma-separated preset IDs.')
    p_rec = sub.add_parser('reconcile', help='Drain unacked journal events and rotate to a clean journal.')
    p_rec.add_argument('--keep-unbound-catalog', action='store_true')

    args = parser.parse_args(argv)
    try:
        if args.action == 'doctor':
            result = inspect_cycle(args.cycle_dir)
        elif args.action == 'set-next':
            result = set_next(args.cycle_dir, preset=args.preset, index=args.index)
        elif args.action == 'amend':
            items = [item.strip() for item in args.cycle.split(',') if item.strip()]
            result = amend_cycle(args.cycle_dir, items)
        else:
            result = reconcile_stopped(
                args.cycle_dir,
                clear_unbound_catalog=not args.keep_unbound_catalog,
            )
    except (CycleAdminError, SessionLeaseError, OSError, ValueError) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps({'ok': True, **result}, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
