"""Read-only, per-domain aggregate delivery settlement diagnostics."""
import sqlite3
from pathlib import Path


def host_discard_status(agent, gateway_root):
    """Read published aggregate facts only; a scoped owner's CLI never opens the shared spool."""
    from ..agent.adapter.delivery import read_shared_host_discard_summary
    from ..agent.adapter.host_delivery_settlement import _summary
    from ..agent.user_space.owner_maintenance import _maintenance_marker

    home = getattr(agent, 'home_paths', None)
    owner = getattr(home, 'owner_home_dir', None)
    if not isinstance(owner, Path):
        return {}
    try:
        marker = _maintenance_marker(owner / 'data' / 'maintenance.json', context='host_delivery.discard_status')
        cursor = marker.get('storage_maintenance', {}).get('cursors', {}).get('outbox_delivery')
        result = {'owner': _summary(cursor)}
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, AttributeError):
        result = {'owner': {'state': 'unavailable'}}
    root = getattr(home, 'root', None)
    if not isinstance(root, Path) or owner != root / 'owners' / 'local' / 'main':
        return result
    index = Path(gateway_root) / 'channel-delivery' / 'pending.sqlite3'
    try:
        result['shared'] = read_shared_host_discard_summary(index)
    except FileNotFoundError:
        result['shared'] = {'state': 'not_measured'}
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError):
        result['shared'] = {'state': 'unavailable'}
    return result


def format_host_discard_status(summary):
    lines = []
    for domain, report in summary.items():
        if not isinstance(report, dict) or not isinstance(report.get('by_reason'), dict):
            continue
        counts = ', '.join(f'{reason}={count}' for reason, count in report['by_reason'].items())
        lines.append(f"host_delivery/{domain} [{report['state']} @ {report['as_of']}]: {counts}")
    return lines
