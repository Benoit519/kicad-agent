"""Applying board edits for real: backup, write, let KiCad judge the result, roll back when it is wrong."""
from datetime import datetime
import hashlib
from pathlib import Path
import shutil
import subprocess
from xml.etree import ElementTree

from pcb_actions import PcbAction, PcbBuilt, Rules, build_pcb, read_rules
from pcb_checks import SEVERE, Netlist, drc_keys, drc_summary, export_positions, read_netlist, run_drc
from pcb_model import read_board
from schematic_fix import read_text, replace_atomically
from schematic_revert import undo_problems

KNOWN_ERRORS = (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, KeyError, IndexError,
                ElementTree.ParseError)
NEEDS_NETLIST = ('sync_from_schematic', 'add_footprint', 'change_footprint')
POSITION_TOLERANCE = 0.002
ANGLE_TOLERANCE = 0.01
CONNECTION_TOLERANCE = 0.02


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def backup_path(board: Path) -> Path:
    """A backup name that no earlier backup of this board already uses, even within the same second."""
    stamp = f'{datetime.now():%Y%m%d%H%M%S}'
    candidate = board.with_name(f'{board.name}.agent-backup-{stamp}')
    number = 1
    while candidate.exists():
        number += 1
        candidate = board.with_name(f'{board.name}.agent-backup-{stamp}-{number}')
    return candidate


def footprints_dir(cli: str) -> Path:
    return Path(shutil.which(cli) or cli).resolve().parents[1] / 'share' / 'kicad' / 'footprints'


def schematic_for(board: Path) -> Path | None:
    candidate = board.with_suffix('.kicad_sch')
    return candidate if candidate.is_file() else None


def project_rules(board: Path) -> Rules:
    return read_rules(board.with_suffix('.kicad_pro'))


def read_board_netlist(board: Path, cli: str) -> Netlist | None:
    schematic = schematic_for(board)
    return read_netlist(cli, schematic) if schematic else None


def check_board(board: Path, cli: str, text: str) -> dict:
    """DRC of the saved board; zones are refilled in memory so connectivity through copper pours is real."""
    return run_drc(cli, board, parity=schematic_for(board) is not None, refill='(zone' in text)


def build_for(board: Path, text: str, actions: list[PcbAction], cli: str) -> PcbBuilt:
    needs = any(action.kind in NEEDS_NETLIST for action in actions)
    schematic = schematic_for(board)
    return build_pcb(actions, text, footprints_dir(cli), board.parent, project_rules(board),
                     read_netlist(cli, schematic) if needs and schematic else None, schematic.name if schematic else '')


def verify_pcb(built: PcbBuilt, board: Path, cli: str, report_before: dict, report_after: dict) -> list[str]:
    problems: list[str] = []
    after = read_board(read_text(board))
    if built.expected or built.deleted:
        placed = export_positions(cli, board)
        for reference, want in built.expected.items():
            got = placed.get(reference)
            if got is None:
                continue
            turn = abs((got['rotation'] - want['rotation'] + 180) % 360 - 180)
            if (abs(got['x'] - want['x']) > POSITION_TOLERANCE or abs(got['y'] - want['y']) > POSITION_TOLERANCE
                    or turn > ANGLE_TOLERANCE or got['side'] != want['side']):
                problems.append(f'KiCad reads {reference} at ({got["x"]:.3f}, {got["y"]:.3f}) turned {got["rotation"]:.1f} '
                                f'on the {got["side"]}, not as requested')
        for reference in built.deleted:
            if reference in placed:
                problems.append(f'{reference} is still on the board')
    keys_before, keys_after = drc_keys(report_before), drc_keys(report_after)
    for key in sorted(keys_after.keys() - keys_before.keys()):
        if key[0] in SEVERE:
            problems.append(f'this plan creates a {key[0]} ({"; ".join(key[1])})')
    for first, second, net in built.connections:
        spots = [pad_position(after, token) for token in (first, second)]
        if None in spots:
            continue
        for entry in report_after['unconnected']:
            ends = [(item['x'], item['y']) for item in entry['items']]
            if len(ends) == 2 and all(any(abs(e[0] - s[0]) < CONNECTION_TOLERANCE and abs(e[1] - s[1]) < CONNECTION_TOLERANCE
                                          for e in ends) for s in spots):
                problems.append(f'{first} and {second} are still not connected on {net}')
                break
    return problems


def pad_position(board, token: str) -> tuple[float, float] | None:
    reference, _, number = token.partition('.')
    fp = board.footprint(reference)
    pad = fp.pad(number) if fp else None
    return (pad.x, pad.y) if pad else None


def new_findings(report_before: dict, report_after: dict) -> list[dict]:
    keys_before, keys_after = drc_keys(report_before), drc_keys(report_after)
    return [keys_after[key] for key in sorted(keys_after.keys() - keys_before.keys()) if key[0] != 'unconnected_items']


def execute_pcb(board: Path, actions: list[PcbAction], cli: str, *, make_backup: bool) -> dict:
    original = board.read_bytes()
    text = original.decode('utf-8')
    report_before = check_board(board, cli, text)
    built = build_for(board, text, actions, cli)
    if built.errors:
        return {'applied': False, 'rolled_back': False, 'errors': built.errors}
    data = built.text.encode('utf-8')
    if data == original and not built.fill:
        return {'applied': False, 'rolled_back': False, 'errors': ['The commands would not change the board']}
    folder = board.parent
    backup = None
    if make_backup:
        backup = backup_path(board)
        backup.write_bytes(original)
    replace_atomically(board, data)
    try:
        if built.fill:
            run_drc(cli, board, refill=True, save=True)
        final = read_text(board)
        report_after = check_board(board, cli, final)
        problems = verify_pcb(built, board, cli, report_before, report_after)
        if problems:
            raise ValueError('; '.join(problems))
    except KNOWN_ERRORS as error:
        replace_atomically(board, original)
        if backup is not None:
            backup.unlink(missing_ok=True)
        return {'applied': False, 'rolled_back': True, 'error': str(error), 'backup': None}
    final_bytes = board.read_bytes()
    if final_bytes == original:
        if backup is not None:
            backup.unlink(missing_ok=True)
        return {'applied': False, 'rolled_back': False, 'errors': ['The commands would not change the board']}
    return {
        'applied': True, 'rolled_back': False, 'backup': str(backup) if backup else None,
        'before_sha256': sha256_hex(original), 'after_sha256': sha256_hex(final_bytes),
        'files': [{'file': board.name, 'created': False, 'backup': str(backup) if backup else None,
                   'before_sha256': sha256_hex(original), 'after_sha256': sha256_hex(final_bytes)}],
        'changes': built.changes, 'drc_before': drc_summary(report_before), 'drc_after': drc_summary(report_after),
        'new_violations': new_findings(report_before, report_after),
    }


def restore_pcb(board: Path, target: dict, cli: str, *, make_backup: bool) -> dict:
    """Put the board back as it was before a recorded modification, after checking nothing changed since."""
    problems = undo_problems(board, target)
    if problems:
        return {'applied': False, 'rolled_back': False, 'errors': problems}
    entry = target['files'][0] if target.get('files') else {'backup': target['backup']}
    current = board.read_bytes()
    restored = Path(entry['backup']).read_bytes()
    report_before = check_board(board, cli, current.decode('utf-8'))
    safety = None
    if make_backup:
        safety = backup_path(board)
        safety.write_bytes(current)
    replace_atomically(board, restored)
    try:
        report_after = check_board(board, cli, restored.decode('utf-8'))
    except KNOWN_ERRORS as error:
        replace_atomically(board, current)
        if safety is not None:
            safety.unlink(missing_ok=True)
        return {'applied': False, 'rolled_back': True, 'error': f'KiCad cannot read the restored board: {error}',
                'backup': None}
    return {
        'applied': True, 'rolled_back': False, 'backup': str(safety) if safety else None,
        'before_sha256': sha256_hex(current), 'after_sha256': sha256_hex(restored),
        'files': [{'file': board.name, 'backup': str(safety) if safety else None, 'removed': False}],
        'changes': [f'Restore {board.name} as it was before: ' + '; '.join(target.get('changes') or ['a change'])],
        'drc_before': drc_summary(report_before), 'drc_after': drc_summary(report_after),
        'new_violations': new_findings(report_before, report_after), 'undone_run_id': target['run_id'],
    }
