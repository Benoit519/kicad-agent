import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree


def input_file(document: Path, suffix: str) -> Path:
    document = document.resolve(strict=True)
    if not document.is_file() or document.suffix.lower() != suffix:
        raise ValueError(f'Expected a {suffix} file: {document}')
    return document


def run_cli(cli: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [cli, *arguments], capture_output=True, text=True, encoding='utf-8',
        errors='replace', timeout=60, check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f'kicad-cli exited with code {result.returncode}: {detail}')
    return result


def read_schematic(schematic: Path, cli: str) -> dict:
    schematic = input_file(schematic, '.kicad_sch')

    with TemporaryDirectory(prefix='kicad-inventory-') as temp_dir:
        netlist = Path(temp_dir) / 'netlist.xml'
        result = run_cli(
            cli, 'sch', 'export', 'netlist', '--format', 'kicadxml',
            '--output', str(netlist), str(schematic),
        )
        root = ElementTree.parse(netlist).getroot()

    if root.tag != 'export' or root.find('components') is None or root.find('nets') is None:
        raise ValueError('Unexpected KiCad XML netlist: expected components and nets')

    return {
        'source': 'disk',
        'includes_unsaved_changes': False,
        'schematic': str(schematic),
        'components': [
            {
                'reference': component.attrib['ref'],
                'value': component.findtext('value', ''),
                'footprint': component.findtext('footprint', ''),
            }
            for component in root.findall('components/comp')
        ],
        'nets': [
            {
                'name': net.attrib['name'],
                'connections': [
                    {'reference': node.attrib['ref'], 'pin': node.attrib['pin']}
                    for node in net.findall('node')
                ],
            }
            for net in root.findall('nets/net')
        ],
        'cli_messages': '\n'.join(
            message.strip() for message in (result.stdout, result.stderr) if message.strip()
        ),
    }


def check_document(document: Path, cli: str, check: str) -> dict:
    editor, suffix = {'erc': ('sch', '.kicad_sch'), 'drc': ('pcb', '.kicad_pcb')}[check]
    document = input_file(document, suffix)
    with TemporaryDirectory(prefix='kicad-check-') as temp_dir:
        report_path = Path(temp_dir) / 'report.json'
        run_cli(cli, editor, check, '--format', 'json', '--output', str(report_path), str(document))
        report = json.loads(report_path.read_text(encoding='utf-8-sig'))

    expected_field = 'sheets' if check == 'erc' else 'violations'
    if not isinstance(report, dict) or not isinstance(report.get(expected_field), list):
        raise ValueError(f'Unexpected KiCad {check.upper()} JSON report')
    return {
        'source': 'disk',
        'includes_unsaved_changes': False,
        'document': str(document),
        'check': check,
        'report': report,
    }


def editor_status(document: Path, socket_path: str | None = None) -> dict:
    try:
        from ipc_probe import IPC_ERRORS, open_projects
        from kipy.kicad import DocumentType
    except ImportError:
        return {'status': 'unknown', 'detail': 'kicad-python is not installed'}

    document_type = (DocumentType.DOCTYPE_PCB if document.suffix.lower() == '.kicad_pcb'
                     else DocumentType.DOCTYPE_SCHEMATIC)
    try:
        projects = open_projects(socket_path, document_type)
    except IPC_ERRORS as error:
        return {'status': 'unknown', 'detail': f'KiCad IPC unavailable: {error}'}

    folders = (document.parent, *document.parent.parents)
    if any(project.resolve() in folders for project in projects):
        return {
            'status': 'open',
            'detail': 'An editor has this project open; unsaved changes may exist and are not included.',
        }
    return {
        'status': 'not_open_in_reachable_editor',
        'detail': 'No reachable editor has this project open; editors without IPC cannot be seen.',
    }


def main() -> int:
    parser = argparse.ArgumentParser(description='Read a saved KiCad document.')
    parser.add_argument('document', type=Path, help='Root schematic or PCB file')
    parser.add_argument('--check', choices=('erc', 'drc'), help='Run a rules check instead of inventory')
    parser.add_argument('--cli', default='kicad-cli', help='Path or command name for kicad-cli')
    parser.add_argument('--check-editor', action='store_true',
                        help='Report via KiCad IPC whether an editor has the project open (needs kicad-python)')
    parser.add_argument('--socket', help='Override the KiCad IPC socket URI')
    args = parser.parse_args()
    try:
        result = (check_document(args.document, args.cli, args.check) if args.check
                  else read_schematic(args.document, args.cli))
        if args.check_editor:
            result['editor'] = editor_status(args.document.resolve(), args.socket)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired,
            ElementTree.ParseError, KeyError) as error:
        print(f'KiCad read failed: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())