"""What the real kicad-cli says about a board: design rules check, placement readback, netlist, preview."""
import csv
from dataclasses import dataclass, field
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from pcb_sexp import Node, parse_node, unquote

CLI_TIMEOUT = 240
SEVERE = ('shorting_items', 'tracks_crossing')


def run_kicad(cli: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run([cli, *arguments], capture_output=True, text=True, encoding='utf-8', errors='replace',
                            timeout=CLI_TIMEOUT, check=False)
    if result.returncode:
        raise RuntimeError(f'kicad-cli exited with code {result.returncode}: {(result.stderr or result.stdout).strip()}')
    return result


def run_drc(cli: str, board: Path, *, parity: bool = False, refill: bool = False, save: bool = False) -> dict:
    """Violations, unconnected items and schematic parity problems, each with type, severity and item positions."""
    with TemporaryDirectory(prefix='kicad-drc-') as temp:
        out = Path(temp) / 'report.json'
        arguments = ['pcb', 'drc', '--format', 'json', '--severity-all', '--output', str(out)]
        if parity:
            arguments.append('--schematic-parity')
        if refill:
            arguments.append('--refill-zones')
        if save:
            arguments.append('--save-board')
        run_kicad(cli, *arguments, str(board))
        report = json.loads(out.read_text(encoding='utf-8-sig'))
    if not isinstance(report.get('violations'), list):
        raise ValueError('Unexpected KiCad DRC JSON report')
    return {
        'violations': [normalize(entry) for entry in report['violations']],
        'unconnected': [normalize(entry) for entry in report.get('unconnected_items', [])],
        'parity': [normalize(entry) for entry in report.get('schematic_parity', [])],
    }


def normalize(entry: dict) -> dict:
    return {'type': entry.get('type', ''), 'severity': entry.get('severity', ''),
            'description': entry.get('description', ''),
            'items': [{'description': item.get('description', ''), 'x': item.get('pos', {}).get('x', 0.0),
                       'y': item.get('pos', {}).get('y', 0.0)} for item in entry.get('items', [])]}


def drc_summary(report: dict) -> dict[str, int]:
    """Counts per violation type; ignored rules do not count."""
    counts: dict[str, int] = {}
    for kind in ('violations', 'unconnected', 'parity'):
        for entry in report[kind]:
            if entry['severity'] == 'ignore':
                continue
            counts[entry['type']] = counts.get(entry['type'], 0) + 1
    return counts


def drc_keys(report: dict) -> dict[tuple, dict]:
    keys = {}
    for kind in ('violations', 'unconnected', 'parity'):
        for entry in report[kind]:
            if entry['severity'] == 'ignore':
                continue
            items = tuple(sorted(item['description'] for item in entry['items'])) or (entry['description'],)
            keys[(entry['type'], items)] = {'type': entry['type'], 'items': list(items), 'severity': entry['severity']}
    return keys


def export_positions(cli: str, board: Path) -> dict[str, dict]:
    """Reference to x, y (board coordinates, y down), orientation and side as KiCad itself computes them."""
    with TemporaryDirectory(prefix='kicad-pos-') as temp:
        out = Path(temp) / 'pos.csv'
        run_kicad(cli, 'pcb', 'export', 'pos', '--format', 'csv', '--units', 'mm', '--side', 'both',
                  '--output', str(out), str(board))
        rows = list(csv.DictReader(out.read_text(encoding='utf-8-sig').splitlines()))
    return {row['Ref']: {'x': float(row['PosX']), 'y': -float(row['PosY']), 'rotation': float(row['Rot']) % 360,
                         'side': 'back' if row['Side'] == 'bottom' else 'front'} for row in rows}


def export_preview(cli: str, board: Path, layers: str, destination: Path) -> None:
    run_kicad(cli, 'pcb', 'export', 'svg', '--mode-single', '--layers', layers, '--page-size-mode', '2',
              '--exclude-drawing-sheet', '--drill-shape-opt', '0', '--output', str(destination), str(board))


@dataclass
class NetlistComponent:
    reference: str
    value: str
    footprint: str
    description: str
    path: str
    sheetname: str
    sheetfile: str


@dataclass
class Netlist:
    components: dict[str, NetlistComponent] = field(default_factory=dict)
    nets: dict[str, list[dict]] = field(default_factory=dict)


def read_netlist(cli: str, schematic: Path) -> Netlist:
    """The schematic's parts and nets. The S-expression export is used because, unlike the XML one, it writes
    net names the way boards store them (a slash inside a label becomes {slash})."""
    with TemporaryDirectory(prefix='kicad-netlist-') as temp:
        out = Path(temp) / 'netlist.net'
        run_kicad(cli, 'sch', 'export', 'netlist', '--format', 'kicadsexpr', '--output', str(out), str(schematic))
        root = parse_node(out.read_text(encoding='utf-8'))

    def text(node: Node | None, head: str) -> str:
        child = node.first(head) if node is not None else None
        return unquote(child.atom()) if child is not None else ''

    netlist = Netlist()
    components = root.first('components')
    for comp in components.nodes('comp') if components is not None else []:
        properties = {text(prop, 'name'): text(prop, 'value') for prop in comp.nodes('property')}
        prefix = text(comp.first('sheetpath'), 'tstamps') or '/'
        stamp = text(comp, 'tstamps').split(' ')[0]
        reference = text(comp, 'ref')
        netlist.components[reference] = NetlistComponent(
            reference, text(comp, 'value'), text(comp, 'footprint').strip(), text(comp, 'description'),
            f'{prefix}{stamp}' if stamp else '', properties.get('Sheetname', ''), properties.get('Sheetfile', ''))
    nets = root.first('nets')
    for net in nets.nodes('net') if nets is not None else []:
        netlist.nets[text(net, 'name')] = [
            {'reference': text(node, 'ref'), 'pin': text(node, 'pin'), 'function': text(node, 'pinfunction'),
             'type': text(node, 'pintype')} for node in net.nodes('node')]
    return netlist
