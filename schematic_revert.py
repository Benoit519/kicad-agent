from datetime import datetime
import hashlib
from pathlib import Path
import subprocess
from xml.etree import ElementTree

from schematic_actions import erc_summary, violation_keys
from schematic_fix import replace_atomically
from schematic_inventory import check_document, read_schematic

KNOWN_ERRORS = (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, KeyError, ElementTree.ParseError)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def undo_target(history: list[dict], run_id: str = '') -> tuple[dict | None, str]:
    """The exchange to undo: the most recent applied one that was not undone yet, in this schematic's history."""
    undone = {item['undone_run_id'] for item in history if item.get('outcome_status') == 'undone'}
    for item in reversed(history):
        if item.get('outcome_status') == 'applied' and item.get('run_id') not in undone:
            if run_id and item['run_id'] != run_id:
                return None, 'Only the most recent applied modification can be undone; undo the newer ones first.'
            return item, ''
    return None, 'There is no applied modification left to undo.'


def target_files(schematic: Path, target: dict) -> list[dict]:
    """Every file a modification wrote: the root alone for older records, all sheets for hierarchical ones."""
    if target.get('files'):
        return target['files']
    return [{'file': schematic.name, 'created': False, 'backup': target.get('backup'),
             'before_sha256': target.get('before_sha256'), 'after_sha256': target.get('after_sha256')}]


def undo_problems(schematic: Path, target: dict) -> list[str]:
    """Reasons why restoring the backups would be unsafe; empty when it can be done."""
    entries = target_files(schematic, target)
    if not entries or any(not entry.get('after_sha256') for entry in entries) or any(
            not entry.get('created') and not (entry.get('backup') and entry.get('before_sha256'))
            for entry in entries):
        return ['That modification was not recorded with enough information to be undone.']
    problems = []
    for entry in entries:
        path = schematic.parent / entry['file']
        if not path.is_file():
            problems.append(f'{entry["file"]} does not exist anymore')
            continue
        if sha256_file(path) != entry['after_sha256']:
            problems.append(f'{entry["file"]} changed after that modification (in KiCad or by hand); undoing would '
                            'lose those changes. Save a copy first or edit manually.')
        if entry.get('created'):
            continue
        backup = Path(entry['backup'])
        if not backup.is_file():
            problems.append(f'The backup {backup.name} is missing.')
        elif sha256_file(backup) != entry['before_sha256']:
            problems.append(f'The backup {backup.name} was modified and cannot be trusted.')
    return problems


def restore_backup(schematic: Path, target: dict, cli: str, *, make_backup: bool) -> dict:
    """Put the pre-modification files back, check KiCad still reads them and undo the writes if it does not."""
    problems = undo_problems(schematic, target)
    if problems:
        return {'applied': False, 'rolled_back': False, 'errors': problems}
    entries = target_files(schematic, target)
    folder = schematic.parent
    current = {entry['file']: (folder / entry['file']).read_bytes() for entry in entries}
    restored = {entry['file']: None if entry.get('created') else Path(entry['backup']).read_bytes()
                for entry in entries}
    report_before = check_document(schematic, cli, 'erc')['report']
    stamp = f'{datetime.now():%Y%m%d%H%M%S}'
    safeties: dict[str, Path] = {}
    if make_backup:
        for file, data in current.items():
            safeties[file] = (folder / file).with_name(f'{Path(file).name}.agent-backup-{stamp}')
            safeties[file].write_bytes(data)

    def put_back() -> None:
        for file, data in current.items():
            replace_atomically(folder / file, data)
        for safety in safeties.values():
            safety.unlink(missing_ok=True)

    for file, data in restored.items():
        if data is None:
            (folder / file).unlink()
        else:
            replace_atomically(folder / file, data)
    try:
        read_schematic(schematic, cli)
        report_after = check_document(schematic, cli, 'erc')['report']
    except KNOWN_ERRORS as error:
        put_back()
        return {'applied': False, 'rolled_back': True, 'error': f'KiCad cannot read the restored file: {error}',
                'backup': None}
    new = violation_keys(report_after).keys() - violation_keys(report_before).keys()
    root = schematic.name
    names = ', '.join(entry['file'] for entry in entries)
    return {
        'applied': True, 'rolled_back': False, 'backup': str(safeties[root]) if root in safeties else None,
        'before_sha256': sha256_bytes(current[root]) if root in current else None,
        'after_sha256': sha256_bytes(restored[root]) if restored.get(root) is not None else None,
        'files': [{'file': file, 'backup': str(safeties[file]) if file in safeties else None,
                   'removed': restored[file] is None} for file in current],
        'changes': [f'Restore {names} as {"it was" if len(entries) == 1 else "they were"} before: '
                    + '; '.join(target.get('changes') or ['a change'])],
        'erc_before': erc_summary(report_before), 'erc_after': erc_summary(report_after),
        'new_violations': [violation_keys(report_after)[key] for key in sorted(new)],
        'undone_run_id': target['run_id'],
    }
