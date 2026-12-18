import argparse
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from uuid import uuid4

from schematic_inventory import check_document, editor_status, input_file

IGNORED_COPY_PATTERNS = ('*-backups', '_autosave-*', '*.lck', 'fp-info-cache', '*.sqlite*', '*.agent-backup-*',
                         '*.agent-tmp')
ESSENTIAL_SUFFIXES = {'.kicad_sch', '.kicad_pcb', '.kicad_pro', '.kicad_prl', '.kicad_sym', '.kicad_mod'}
FLAG_ROTATION = 90
FLAG_LABEL_OFFSET = Decimal('2.54')
ROOT_UUID = re.compile(r'\n\t\(uuid "?([^")\s]+)"?\)')


def block_end(text: str, start: int) -> int:
    depth, in_string, index = 0, False, start
    while index < len(text):
        char = text[index]
        if in_string:
            if char == '\\':
                index += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise ValueError('Unbalanced S-expression')


def symbol_instances(text: str) -> list[dict]:
    instances = []
    for match in re.finditer(r'\(symbol\s+\(lib_id "([^"]+)"\)', text):
        block = text[match.start():block_end(text, match.start())]
        reference = re.search(r'\(property "Reference" "([^"]*)"', block)
        value = re.search(r'\(property "Value" "([^"]*)"', block)
        position = re.search(r'\(at (\S+) (\S+) \S+\)', block)
        if reference and value and position:
            instances.append({
                'lib_id': match.group(1), 'reference': reference.group(1),
                'value': value.group(1), 'x': position.group(1), 'y': position.group(2),
            })
    return instances


def propose_pwr_flags(text: str, violations: list[dict]) -> tuple[list[dict], list[dict]]:
    instances = {instance['reference']: instance for instance in symbol_instances(text)}
    proposals: dict[str, dict] = {}
    skipped = []
    for violation in violations:
        if violation['type'] != 'power_pin_not_driven':
            continue
        for item in violation.get('items', []):
            found = re.match(r'Symbol (\S+) Pin \S+', item['description'])
            instance = instances.get(found.group(1)) if found else None
            if instance is None or not instance['lib_id'].startswith('power:'):
                skipped.append({'item': item['description'],
                                'reason': 'not a power symbol in this file; needs a manual fix'})
            elif instance['value'] not in proposals:
                proposals[instance['value']] = {
                    'net': instance['value'], 'power_symbol': instance['reference'],
                    'x': instance['x'], 'y': instance['y'],
                }
    return list(proposals.values()), skipped


def power_library_symbol(library_text: str) -> str:
    start = library_text.index('(symbol "PWR_FLAG"')
    block = library_text[start:block_end(library_text, start)]
    return block.replace('(symbol "PWR_FLAG"', '(symbol "power:PWR_FLAG"', 1)


def _property(name: str, value: str, x: str, y: str, hide: bool, justify_left: bool = False) -> str:
    return (
        f'\t\t(property "{name}" "{value}"\n\t\t\t(at {x} {y} 0)\n'
        + ('\t\t\t(hide yes)\n' if hide else '')
        + '\t\t\t(show_name no)\n\t\t\t(do_not_autoplace no)\n\t\t\t(effects\n'
        '\t\t\t\t(font\n\t\t\t\t\t(size 1.27 1.27)\n\t\t\t\t)\n'
        + ('\t\t\t\t(justify left)\n' if justify_left else '')
        + '\t\t\t)\n\t\t)\n'
    )


def render_flag(reference: str, x: str, y: str, root_uuid: str, project: str) -> str:
    label_x = str(Decimal(x) + FLAG_LABEL_OFFSET)
    return (
        '\t(symbol\n\t\t(lib_id "power:PWR_FLAG")\n'
        f'\t\t(at {x} {y} {FLAG_ROTATION})\n\t\t(unit 1)\n\t\t(body_style 1)\n'
        '\t\t(exclude_from_sim no)\n\t\t(in_bom yes)\n\t\t(on_board yes)\n'
        f'\t\t(in_pos_files yes)\n\t\t(dnp no)\n\t\t(uuid "{uuid4()}")\n'
        + _property('Reference', reference, x, y, hide=True)
        + _property('Value', 'PWR_FLAG', label_x, y, hide=False, justify_left=True)
        + _property('Footprint', '', x, y, hide=True)
        + _property('Datasheet', '', x, y, hide=True)
        + _property('Description', 'Special symbol for telling ERC where power comes from',
                    x, y, hide=True)
        + f'\t\t(pin "1"\n\t\t\t(uuid "{uuid4()}")\n\t\t)\n'
        f'\t\t(instances\n\t\t\t(project "{project}"\n\t\t\t\t(path "/{root_uuid}"\n'
        f'\t\t\t\t\t(reference "{reference}")\n\t\t\t\t\t(unit 1)\n'
        '\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n'
    )


def apply_pwr_flags(text: str, proposals: list[dict], library_text: str, stem: str) -> str:
    root_uuid = ROOT_UUID.search(text)
    if not root_uuid:
        raise ValueError('schematic root uuid not found')
    root_uuid = root_uuid.group(1)
    project_match = re.search(r'\(project "([^"]*)"', text)
    project = project_match.group(1) if project_match else stem

    if '(symbol "power:PWR_FLAG"' not in text:
        lib_start = text.index('(lib_symbols')
        insert_at = block_end(text, lib_start) - 1
        text = (text[:insert_at].rstrip() + '\n\t\t' + power_library_symbol(library_text)
                + '\n\t' + text[insert_at:])

    numbers = [int(number) for number in re.findall(r'"#FLG(\d+)"', text)]
    flags = ''
    for number, proposal in enumerate(proposals, start=max(numbers, default=0) + 1):
        flags += render_flag(f'#FLG{number:02d}', proposal['x'], proposal['y'], root_uuid, project)
    end = text.rstrip().rfind(')')
    return text[:end] + flags + text[end:]


def read_text(path: Path) -> str:
    with path.open(encoding='utf-8', newline='') as handle:
        return handle.read()


def write_text(path: Path, text: str) -> None:
    with path.open('w', encoding='utf-8', newline='') as handle:
        handle.write(text)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_if_readable(source: str, destination: str) -> str:
    """Copy a project file; a locked unrelated file (a database, a log) is skipped, a KiCad file never is."""
    try:
        return shutil.copy2(source, destination)
    except OSError:
        if Path(source).suffix.lower() in ESSENTIAL_SUFFIXES:
            raise
        return destination


def copy_project(project_dir: Path, destination: Path) -> None:
    destination = destination.resolve()
    if destination.exists():
        raise FileExistsError(f'Destination already exists: {destination}')
    if project_dir == destination or project_dir in destination.parents:
        raise ValueError('The copy must be outside the original project folder')
    shutil.copytree(project_dir, destination, ignore=shutil.ignore_patterns(*IGNORED_COPY_PATTERNS),
                    copy_function=copy_if_readable)


def power_library(cli: str) -> Path:
    resolved = shutil.which(cli) or cli
    library = Path(resolved).resolve().parents[1] / 'share' / 'kicad' / 'symbols' / 'power.kicad_sym'
    if not library.is_file():
        raise FileNotFoundError(f'KiCad power symbol library not found: {library}')
    return library


def erc_summary(report: dict) -> dict:
    summary: dict[str, int] = {}
    for sheet in report['sheets']:
        for violation in sheet.get('violations', []):
            summary[violation['type']] = summary.get(violation['type'], 0) + 1
    return summary


def approval_token(file_digest: str, proposals: list[dict]) -> str:
    payload = file_digest + json.dumps(proposals, sort_keys=True)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def replace_atomically(path: Path, content: bytes) -> None:
    temporary = path.with_name(path.name + '.agent-tmp')
    temporary.write_bytes(content)
    os.replace(temporary, path)


def apply_in_place(schematic: Path, proposals: list[dict], library_text: str, cli: str,
                   violations_before: int) -> dict:
    original = schematic.read_bytes()
    backup = schematic.with_name(f'{schematic.name}.agent-backup-{datetime.now():%Y%m%d%H%M%S}')
    backup.write_bytes(original)
    try:
        new_text = apply_pwr_flags(original.decode('utf-8'), proposals, library_text, schematic.stem)
        replace_atomically(schematic, new_text.encode('utf-8'))
        after = check_document(schematic, cli, 'erc')['report']
        violations_after = sum(erc_summary(after).values())
        if violations_after > violations_before:
            raise ValueError(f'ERC got worse: {violations_before} -> {violations_after} violations')
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, KeyError) as error:
        replace_atomically(schematic, original)
        return {'applied': False, 'rolled_back': True, 'backup': str(backup), 'error': str(error)}
    return {
        'applied': True, 'rolled_back': False, 'backup': str(backup), 'erc_after': erc_summary(after),
        'remaining_violations': [
            {'type': v['type'], 'items': [i['description'] for i in v.get('items', [])]}
            for sheet in after['sheets'] for v in sheet.get('violations', [])
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Propose PWR_FLAG fixes for ERC power_pin_not_driven. Nothing is written without '
                    '--copy-to (a project copy) or --approve (the original, with the printed token).')
    parser.add_argument('schematic', type=Path, help='Root schematic file')
    parser.add_argument('--cli', default='kicad-cli', help='Path or command name for kicad-cli')
    parser.add_argument('--copy-to', type=Path,
                        help='Apply the proposal to a new copy of the project folder; the original is never written')
    parser.add_argument('--approve', metavar='TOKEN',
                        help='Apply the proposal to the original file; TOKEN comes from a proposal you reviewed')
    parser.add_argument('--allow-open-editor', action='store_true',
                        help='Apply even if KiCad IPC reports an editor with this project open')
    parser.add_argument('--socket', help='Override the KiCad IPC socket URI')
    args = parser.parse_args()
    if args.copy_to and args.approve:
        parser.error('--copy-to and --approve are mutually exclusive')

    try:
        schematic = input_file(args.schematic, '.kicad_sch')
        before_digest = digest(schematic)
        report = check_document(schematic, args.cli, 'erc')['report']
        violations = [v for sheet in report['sheets'] for v in sheet.get('violations', [])]
        proposals, skipped = propose_pwr_flags(read_text(schematic), violations)
        token = approval_token(before_digest, proposals) if proposals else None
        result = {
            'original': str(schematic),
            'erc_before': erc_summary(report),
            'proposal': {'add_pwr_flag': proposals, 'skipped': skipped},
            'editor': editor_status(schematic, args.socket),
            'applied': False,
        }
        if token and not args.approve:
            result['approval_token'] = token
            result['next_step'] = ('Review the proposal, then rerun with --approve TOKEN to edit the '
                                   'original (a backup is written first), or use --copy-to.')
        if args.approve:
            if token != args.approve:
                raise ValueError('Approval token does not match: the file or the proposal changed '
                                 'since you reviewed it. Run the proposal again.')
            if result['editor']['status'] != 'not_open_in_reachable_editor' and not args.allow_open_editor:
                raise ValueError(f"Editor status is {result['editor']['status']}: an editor may have this "
                                 'project open and saving from it would overwrite this edit. Close KiCad '
                                 'or pass --allow-open-editor.')
            result.update(apply_in_place(
                schematic, proposals, read_text(power_library(args.cli)), args.cli,
                sum(erc_summary(report).values())))
        elif args.copy_to and proposals:
            library = read_text(power_library(args.cli))
            copy_project(schematic.parent, args.copy_to)
            copied = args.copy_to.resolve() / schematic.name
            write_text(copied, apply_pwr_flags(read_text(copied), proposals, library, schematic.stem))
            after = check_document(copied, args.cli, 'erc')['report']
            result.update({
                'applied': True, 'copy': str(copied), 'erc_after': erc_summary(after),
                'remaining_violations': [
                    {'type': v['type'], 'items': [i['description'] for i in v.get('items', [])]}
                    for sheet in after['sheets'] for v in sheet.get('violations', [])
                ],
            })
        if not args.approve:
            result['original_unchanged'] = digest(schematic) == before_digest
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, KeyError) as error:
        print(f'Fix proposal failed: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
