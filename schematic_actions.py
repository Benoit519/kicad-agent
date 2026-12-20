import copy
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from functools import lru_cache
import hashlib
from pathlib import Path
import re
import subprocess
from typing import Literal
from uuid import uuid4
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict

from part_libraries import (FOOTPRINT_FOLDER, FOOTPRINT_LIBRARY, FOOTPRINT_TABLE, MODELS_FOLDER, PART_NAME, SYMBOL_FILE,
                            SYMBOL_LIBRARY, SYMBOL_TABLE, footprint_uri, model_uri, project_library_path,
                            symbol_uri, with_library)
from part_parse import (drop_models, footprint_loads, rename_footprint, set_model, symbol_block, symbol_info,
                        symbol_library_text, symbol_loads)
from part_store import PartError, PartStore
from pcb_library import LibraryError, footprint_file
from schematic_fix import (ROOT_UUID, _property, block_end, erc_summary, power_library, render_flag,
                           replace_atomically)
from schematic_hierarchy import (SHEET_FILE, SHEET_NAME, SHEET_PIN_NAME, SHEET_PIN_REFERENCE, SHEET_SHAPES, Sheet,
                                 load_hierarchy, parse_sheet_symbols)
from schematic_inventory import check_document, read_schematic
from sheet_render import new_sheet_text, render_hierarchical_label, render_sheet, render_sheet_pin

MAX_ACTIONS = 40
GRID_ROWS = 6
REFERENCE = re.compile(r'[A-Z]{1,3}[0-9]{1,4}')
PIN_REFERENCE = re.compile(r'([A-Z]{1,3}[0-9]{1,4})\.([A-Za-z0-9]{1,4})')
LIB_ID = re.compile(r'([A-Za-z0-9_\-]+):([A-Za-z0-9_\-.+]+)')
NET_NAME = re.compile(r'[A-Za-z0-9_+\-./]{1,48}')
FREE_TEXT = re.compile(r'[^"\\\x00-\x1f]{1,64}')
NOTE_TEXT = re.compile(r'[^"\\\x00-\x1f]{1,200}')
PROPERTY_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_ ]{0,31}')
RESERVED_PROPERTIES = {'Reference', 'Value', 'Footprint'}
AUTO_NET_PREFIXES = ('Net-(', 'unconnected-(')
LABEL_AT = (r'\((?:label|global_label|hierarchical_label) "(?:[^"\\]|\\.)*"(?:\s*\(shape \w+\))?'
            r'\s*\(at (\S+) (\S+) \S+\)')
LABEL_TEXT_AT = (r'\((?:label|global_label|hierarchical_label) "((?:[^"\\]|\\.)*)"(?:\s*\(shape \w+\))?'
                 r'\s*\(at (\S+) (\S+) \S+\)')
SUPPORTED_ROTATIONS = (0, 90, 180, 270)
FLAGS = ('dnp', 'in_bom', 'on_board', 'exclude_from_sim')


class ActionError(ValueError):
    pass


class Action(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: Literal['add_component', 'set_field', 'connect_pins', 'add_pwr_flag', 'delete_component',
                  'rename_component', 'disconnect_pin', 'no_connect', 'set_property', 'undo_last',
                  'move_component', 'shift_component', 'rotate_component', 'mirror_component', 'add_note',
                  'rename_net', 'add_sheet', 'add_sheet_pin', 'select_sheet', 'set_flag',
                  'import_footprint', 'attach_3d', 'import_symbol']
    reference: str = ''
    lib_id: str = ''
    value: str = ''
    footprint: str = ''
    field_name: str = ''
    pin_a: str = ''
    pin_b: str = ''
    net: str = ''
    x: str = ''
    y: str = ''


@dataclass(frozen=True)
class Libraries:
    symbols: Path
    footprints: Path
    project: Path | None = None


@dataclass
class Built:
    text: str
    errors: list[str]
    lines: list[str]
    files: dict[str, str | bytes] = field(default_factory=dict)
    created: list[str] = field(default_factory=list)
    imports: list[dict] = field(default_factory=list)


def libraries(cli: str) -> Libraries:
    symbols = power_library(cli).parent
    return Libraries(symbols, symbols.parent / 'footprints')


def is_auto_net(name: str) -> bool:
    return name.startswith(AUTO_NET_PREFIXES)


def mm(value: Decimal) -> str:
    text = format(value.quantize(Decimal('0.0001')), 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return '0' if text in {'', '-0'} else text


@lru_cache(maxsize=8)
def read_library(path: str) -> str:
    return Path(path).read_text(encoding='utf-8')


def library_symbol(lib_id: str, symbols_dir: Path, project: Path | None = None) -> str:
    library, name = lib_id.split(':', 1)
    path = symbols_dir / f'{library}.kicad_sym'
    own = project_library_path(project, SYMBOL_TABLE, library) if project else None
    if own is not None and own.is_file():
        text = own.read_text(encoding='utf-8')
    elif path.is_file():
        text = read_library(str(path))
    else:
        raise ActionError(f'symbol library {library} not found')
    found = re.search(r'\(symbol "' + re.escape(name) + r'"\s', text)
    if not found:
        raise ActionError(f'symbol {lib_id} not found')
    block = text[found.start():block_end(text, found.start())]
    return block.replace(f'(symbol "{name}"', f'(symbol "{lib_id}"', 1)


def lib_symbol_block(text: str, lib_id: str) -> str | None:
    start = text.find(f'(symbol "{lib_id}"')
    return None if start < 0 else text[start:block_end(text, start)]


def lib_pins(block: str, unit: int) -> dict[str, tuple[Decimal, Decimal]]:
    pins = {}
    for unit_block in re.finditer(r'\(symbol "[^"]+_(\d+)_(\d+)"', block):
        if int(unit_block.group(1)) not in (0, unit) or int(unit_block.group(2)) not in (0, 1):
            continue
        sub = block[unit_block.start():block_end(block, unit_block.start())]
        for pin_start in re.finditer(r'\(pin \w+ \w+', sub):
            pin = sub[pin_start.start():block_end(sub, pin_start.start())]
            at = re.search(r'\(at (\S+) (\S+)', pin)
            number = re.search(r'\(number "([^"]*)"', pin)
            if at and number:
                pins[number.group(1)] = (Decimal(at.group(1)), Decimal(at.group(2)))
    return pins


def lib_pin_names(block: str, unit: int) -> dict[str, str]:
    names = {}
    for unit_block in re.finditer(r'\(symbol "[^"]+_(\d+)_(\d+)"', block):
        if int(unit_block.group(1)) not in (0, unit) or int(unit_block.group(2)) not in (0, 1):
            continue
        sub = block[unit_block.start():block_end(block, unit_block.start())]
        for pin_start in re.finditer(r'\(pin \w+ \w+', sub):
            pin = sub[pin_start.start():block_end(sub, pin_start.start())]
            number = re.search(r'\(number "([^"]*)"', pin)
            name = re.search(r'\(name "([^"]*)"', pin)
            if number:
                names[number.group(1)] = name.group(1) if name else ''
    return names


def describe_pins(block: str, unit: int = 1) -> str:
    names = lib_pin_names(block, unit)
    ordered = sorted(names, key=lambda number: (len(number), number))
    return ', '.join(f'{number} ({names[number]})' if names[number] not in ('', '~') else number
                     for number in ordered)


def symbol_pin_summary(lib_id: str, symbols_dir: Path) -> str:
    """One line with the pin numbers and names of a library symbol, or '' when it does not exist."""
    try:
        return f'{lib_id}: {describe_pins(library_symbol(lib_id, symbols_dir))}'
    except (ActionError, OSError):
        return ''


def point_on_segment(point: tuple[Decimal, Decimal], a: tuple[Decimal, Decimal], b: tuple[Decimal, Decimal]) -> bool:
    """Whether a point lies on an axis-aligned segment, ends included."""
    return (min(a[0], b[0]) <= point[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= point[1] <= max(a[1], b[1])
            and (a[0] == b[0] == point[0] or a[1] == b[1] == point[1]))


def point_on_wire(point: tuple[str, str], wire: dict) -> bool:
    return point_on_segment((Decimal(point[0]), Decimal(point[1])), (Decimal(wire['a'][0]), Decimal(wire['a'][1])),
                            (Decimal(wire['b'][0]), Decimal(wire['b'][1])))


def supported_orientation(instance: dict) -> bool:
    return instance['rotation'] % 360 in ROTATIONS and instance['mirror'] in MIRRORS


def paper_dimensions(text: str) -> tuple[str, Decimal, Decimal]:
    found = re.search(r'\(paper "([^"]+)"(?: (\S+) (\S+))?', text)
    if found and found.group(2):
        return found.group(1), Decimal(found.group(2)), Decimal(found.group(3))
    name = found.group(1) if found and found.group(1) in PAPERS else 'A4'
    return name, Decimal(str(PAPERS[name][0])), Decimal(str(PAPERS[name][1]))


def parse_instances(text: str) -> list[dict]:
    found = []
    for match in re.finditer(r'\(symbol\s+\(lib_id "([^"]+)"\)', text):
        end = block_end(text, match.start())
        block = text[match.start():end]
        reference = re.search(r'\(property "Reference" "([^"]*)"', block)
        value = re.search(r'\(property "Value" "([^"]*)"', block)
        at = re.search(r'\(at (\S+) (\S+)(?: (\S+))?\)', block)
        if not (reference and value and at):
            continue
        unit = re.search(r'\(unit (\d+)\)', block)
        mirror = re.search(r'\(mirror (\w+)\)', block)
        found.append({
            'lib_id': match.group(1), 'reference': reference.group(1), 'value': value.group(1),
            'x': Decimal(at.group(1)), 'y': Decimal(at.group(2)),
            'rotation': int(Decimal(at.group(3) or '0')),
            'unit': int(unit.group(1)) if unit else 1,
            'mirror': mirror.group(1) if mirror else '',
            'start': match.start(), 'end': end,
        })
    return found


ROTATIONS = {0: (1, 0, 0, 1), 90: (0, -1, 1, 0), 180: (-1, 0, 0, -1), 270: (0, 1, -1, 0)}
MIRRORS = {'': (1, 0, 0, 1), 'x': (1, 0, 0, -1), 'y': (-1, 0, 0, 1)}
GRID = Decimal('1.27')
PAPERS = {'A5': (210, 148), 'A4': (297, 210), 'A3': (420, 297), 'A2': (594, 420), 'A1': (841, 594),
          'A0': (1189, 841), 'A': (279.4, 215.9), 'B': (431.8, 279.4), 'C': (558.8, 431.8), 'D': (863.6, 558.8),
          'E': (1117.6, 863.6)}


def matmul(first: tuple, second: tuple) -> tuple:
    a, b, c, d = first
    e, f, g, h = second
    return a * e + b * g, a * f + b * h, c * e + d * g, c * f + d * h


def orientation(rotation: int, mirror: str) -> tuple:
    """KiCad turns the symbol first and mirrors the result; vectors are in the library's y-up frame."""
    return matmul(MIRRORS[mirror], ROTATIONS[rotation % 360])


def canonical_orientation(matrix: tuple) -> tuple[int, str]:
    for rotation in ROTATIONS:
        for mirror in MIRRORS:
            if orientation(rotation, mirror) == matrix:
                return rotation, mirror
    raise ActionError('that orientation cannot be written')


def transform(matrix: tuple, x: Decimal, y: Decimal) -> tuple[Decimal, Decimal]:
    return matrix[0] * x + matrix[1] * y, matrix[2] * x + matrix[3] * y


def pin_point(instance: dict, local: tuple[Decimal, Decimal]) -> tuple[Decimal, Decimal]:
    rx, ry = transform(orientation(instance['rotation'], instance.get('mirror', '')), *local)
    return instance['x'] + rx, instance['y'] - ry


def render_label(name: str, x: str, y: str) -> str:
    return (
        f'\t(label "{name}"\n\t\t(at {x} {y} 0)\n\t\t(effects\n\t\t\t(font\n\t\t\t\t(size 1.27 1.27)\n'
        f'\t\t\t)\n\t\t\t(justify left bottom)\n\t\t)\n\t\t(uuid "{uuid4()}")\n\t)\n'
    )


def render_global_label(name: str, x: str, y: str) -> str:
    return (
        f'\t(global_label "{name}"\n\t\t(shape bidirectional)\n\t\t(at {x} {y} 0)\n\t\t(fields_autoplaced yes)\n'
        '\t\t(effects\n\t\t\t(font\n\t\t\t\t(size 1.27 1.27)\n\t\t\t)\n\t\t\t(justify left)\n\t\t)\n'
        f'\t\t(uuid "{uuid4()}")\n'
        f'\t\t(property "Intersheetrefs" "${{INTERSHEET_REFS}}"\n\t\t\t(at {x} {y} 0)\n'
        '\t\t\t(effects\n\t\t\t\t(font\n\t\t\t\t\t(size 1.27 1.27)\n\t\t\t\t)\n\t\t\t\t(justify left)\n'
        '\t\t\t\t(hide yes)\n\t\t\t)\n\t\t)\n\t)\n'
    )


def render_wire(x1: str, y1: str, x2: str, y2: str) -> str:
    return (
        f'\t(wire\n\t\t(pts\n\t\t\t(xy {x1} {y1}) (xy {x2} {y2})\n\t\t)\n'
        f'\t\t(stroke\n\t\t\t(width 0)\n\t\t\t(type default)\n\t\t)\n\t\t(uuid "{uuid4()}")\n\t)\n'
    )


def render_note(text: str, x: str, y: str) -> str:
    return (
        f'\t(text "{text}"\n\t\t(exclude_from_sim no)\n\t\t(at {x} {y} 0)\n\t\t(effects\n\t\t\t(font\n'
        f'\t\t\t\t(size 1.27 1.27)\n\t\t\t)\n\t\t\t(justify left bottom)\n\t\t)\n\t\t(uuid "{uuid4()}")\n\t)\n'
    )


def render_power_symbol(net: str, reference: str, x: str, y: str, root_uuid: str, project: str) -> str:
    return (
        f'\t(symbol\n\t\t(lib_id "power:{net}")\n\t\t(at {x} {y} 0)\n\t\t(unit 1)\n\t\t(body_style 1)\n'
        '\t\t(exclude_from_sim no)\n\t\t(in_bom yes)\n\t\t(on_board yes)\n\t\t(in_pos_files yes)\n'
        f'\t\t(dnp no)\n\t\t(uuid "{uuid4()}")\n'
        + _property('Reference', reference, x, y, hide=True)
        + _property('Value', net, x, str(Decimal(y) + Decimal('3.81')), hide=False)
        + _property('Footprint', '', x, y, hide=True)
        + _property('Datasheet', '', x, y, hide=True)
        + f'\t\t(pin "1"\n\t\t\t(uuid "{uuid4()}")\n\t\t)\n'
        f'\t\t(instances\n\t\t\t(project "{project}"\n\t\t\t\t(path "/{root_uuid}"\n'
        f'\t\t\t\t\t(reference "{reference}")\n\t\t\t\t\t(unit 1)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n'
    )


def render_component(lib_id: str, reference: str, value: str, footprint: str, x: str, y: str,
                     pin_numbers: list[str], datasheet: str, description: str,
                     root_uuid: str, project: str) -> str:
    label_x = str(Decimal(x) + Decimal('2.54'))
    pins = ''.join(f'\t\t(pin "{number}"\n\t\t\t(uuid "{uuid4()}")\n\t\t)\n' for number in pin_numbers)
    return (
        f'\t(symbol\n\t\t(lib_id "{lib_id}")\n\t\t(at {x} {y} 0)\n\t\t(unit 1)\n\t\t(body_style 1)\n'
        '\t\t(exclude_from_sim no)\n\t\t(in_bom yes)\n\t\t(on_board yes)\n\t\t(in_pos_files yes)\n'
        f'\t\t(dnp no)\n\t\t(uuid "{uuid4()}")\n'
        + _property('Reference', reference, label_x, str(Decimal(y) - Decimal('1.27')), hide=False,
                    justify_left=True)
        + _property('Value', value, label_x, str(Decimal(y) + Decimal('1.27')), hide=False,
                    justify_left=True)
        + _property('Footprint', footprint, x, y, hide=True)
        + _property('Datasheet', datasheet, x, y, hide=True)
        + _property('Description', description, x, y, hide=True)
        + pins
        + f'\t\t(instances\n\t\t\t(project "{project}"\n\t\t\t\t(path "/{root_uuid}"\n'
        f'\t\t\t\t\t(reference "{reference}")\n\t\t\t\t\t(unit 1)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n'
    )


class NetModel:
    """Tracks which net every pin is on while actions are applied in order."""

    def __init__(self, inventory: dict, power_nets: set[str]):
        self.pin_net: dict[str, str] = {}
        self.members: dict[str, set[str]] = {}
        self.power_nets = power_nets
        self.prefix = ''
        self.globals: set[str] = set()
        self.aliases: dict[str, str] = {}
        self.wired = 0
        for net in inventory['nets']:
            for node in net['connections']:
                pin = f"{node['reference']}.{node['pin']}"
                self.pin_net[pin] = net['name']
                self.members.setdefault(net['name'], set()).add(pin)

    def add_unconnected(self, reference: str, number: str) -> None:
        name = f'unconnected-({reference}-Pad{number})'
        self.pin_net[f'{reference}.{number}'] = name
        self.members[name] = {f'{reference}.{number}'}

    def add_unconnected_named(self, pin: str) -> None:
        name = f'unconnected-({pin})'
        self.pin_net[pin] = name
        self.members[name] = {pin}

    def exists(self, name: str) -> bool:
        return name in self.members or name in self.power_nets

    def netlist_name(self, label: str) -> str:
        return label if label in self.power_nets or label in self.globals else f'{self.prefix}/{label}'

    def merge_wired(self, pin_a: str, pin_b: str) -> None:
        for pin in (pin_a, pin_b):
            if pin not in self.pin_net:
                raise ActionError(f'pin {pin} does not exist in the schematic')
        net_a, net_b = self.pin_net[pin_a], self.pin_net[pin_b]
        if net_a == net_b and (not is_auto_net(net_a) or len(self.members[net_a]) > 1):
            raise ActionError(f'{pin_a} and {pin_b} are already connected')
        if not is_auto_net(net_a) and not is_auto_net(net_b):
            raise ActionError(f'{pin_a} is on net {net_a} and {pin_b} on net {net_b}; '
                              'merging two named nets is not supported')
        if is_auto_net(net_a) and is_auto_net(net_b):
            self.wired += 1
            name = f'Net-(wire-{self.wired})'
        else:
            name = net_a if not is_auto_net(net_a) else net_b
        self.assign(self.members[net_a] | self.members[net_b], name)

    def rename_net(self, old: str, new: str) -> None:
        self.members[new] = self.members.pop(old)
        for pin in self.members[new]:
            self.pin_net[pin] = new

    def label_text(self, netlist_name: str) -> str:
        if netlist_name in self.aliases:
            return self.aliases[netlist_name]
        if netlist_name in self.globals:
            return netlist_name
        stem = f'{self.prefix}/'
        label = netlist_name[len(stem):] if netlist_name.startswith(stem) else netlist_name.lstrip('/')
        if '/' in label or (self.prefix and not netlist_name.startswith(stem) and netlist_name not in self.power_nets):
            raise ActionError(f'net {netlist_name} belongs to another sheet, which is not supported')
        return label

    def assign(self, pins: set[str], name: str) -> None:
        for pin in pins:
            old = self.pin_net.get(pin)
            if old is not None and old in self.members:
                self.members[old].discard(pin)
                if not self.members[old]:
                    del self.members[old]
            self.pin_net[pin] = name
            self.members.setdefault(name, set()).add(pin)

    def resolve(self, pin_a: str, pin_b: str, requested: str) -> tuple[str, list[str]]:
        if pin_a == pin_b:
            raise ActionError('pin_a and pin_b must be different pins')
        for pin in filter(None, (pin_a, pin_b)):
            if pin not in self.pin_net:
                raise ActionError(f'pin {pin} does not exist in the schematic')
        net_a = self.pin_net[pin_a]
        if pin_b:
            net_b = self.pin_net[pin_b]
            if net_a == net_b and (not is_auto_net(net_a) or len(self.members[net_a]) > 1):
                raise ActionError(f'{pin_a} and {pin_b} are already connected')
            if not is_auto_net(net_a) and not is_auto_net(net_b):
                raise ActionError(f'{pin_a} is on net {net_a} and {pin_b} on net {net_b}; '
                                  'merging two named nets is not supported')
            if not is_auto_net(net_a) or not is_auto_net(net_b):
                name = net_a if not is_auto_net(net_a) else net_b
                label = self.label_text(name)
                if requested and requested != label:
                    raise ActionError(f'one of the pins is already on net {label}')
                target = pin_b if name == net_a else pin_a
                group = set(self.members[self.pin_net[target]])
                self.assign(group, name)
                return label, [target]
            name = requested or f"{pin_a}-{pin_b}".replace('.', '_').replace('/', '_')
            if self.exists(self.netlist_name(name)):
                raise ActionError(f'net name {name} is already used; choose another name')
            self.assign(self.members[net_a] | self.members[net_b], self.netlist_name(name))
            return name, [pin_a, pin_b]
        if not requested:
            raise ActionError('pin_b or net is required')
        wanted = self.netlist_name(requested)
        if not is_auto_net(net_a) and net_a != wanted:
            raise ActionError(f'{pin_a} is already on net {net_a}; merging named nets is not supported')
        if net_a == wanted:
            raise ActionError(f'{pin_a} is already on net {requested}')
        self.assign(set(self.members[net_a]), wanted)
        return requested, [pin_a]

    def remove_pins(self, reference: str) -> set[str]:
        removed = {pin for pin in self.pin_net if pin.startswith(f'{reference}.')}
        for pin in removed:
            self.members[self.pin_net[pin]].discard(pin)
            del self.pin_net[pin]
        self.members = {name: pins for name, pins in self.members.items() if pins}
        return removed

    def rename_reference(self, old: str, new: str) -> None:
        for pin in [pin for pin in self.pin_net if pin.startswith(f'{old}.')]:
            renamed = f'{new}.{pin.split(".", 1)[1]}'
            net = self.pin_net.pop(pin)
            self.pin_net[renamed] = net
            self.members[net].discard(pin)
            self.members[net].add(renamed)

    def disconnect(self, pin: str) -> None:
        if pin not in self.pin_net:
            raise ActionError(f'pin {pin} does not exist in the schematic')
        reference, number = pin.split('.', 1)
        self.assign({pin}, f'unconnected-({reference}-Pad{number})')


@dataclass
class SheetState:
    path: str
    file: str
    text: str
    newline: str
    uuid_path: str
    origin_x: Decimal
    original: str = ''
    placed: int = 0
    sheets_placed: int = 0
    created: bool = False
    shared: bool = False


def drawing_origin(text: str) -> Decimal:
    """Where new parts start: one step to the right of the existing drawing, on the 2.54 grid."""
    xs = [item['x'] for item in parse_instances(text)]
    xs += [Decimal(value) for value in re.findall(r'\(xy (\S+) \S+\)', text)]
    step = Decimal('2.54')
    return ((max(xs, default=Decimal('50.8')) + Decimal('25.4')) / step).to_integral_value(ROUND_CEILING) * step


class Editor:
    def __init__(self, text: str, inventory: dict, libs: Libraries, project: str = '',
                 sheets: dict[str, Sheet] | None = None, existing_files: set[str] | None = None,
                 parts: PartStore | None = None):
        # Edit with "\n" only and restore each file's own line ending at the end.
        self.project = project
        self.libs = libs
        self.parts = parts
        self.assets: dict[str, str | bytes] = {}
        self.imports: list[dict] = []
        self.last_footprint = ''
        self.added: list[str] = []
        self.gone: set[str] = set()
        self.existing_files = set(existing_files or ())
        self.states: dict[str, SheetState] = {}
        if sheets is None:
            root_uuid = ROOT_UUID.search(text)
            sheets = {'/': Sheet('/', '', text, root_uuid.group(1) if root_uuid else '')}
        for path, sheet in sheets.items():
            raw = text if path == '/' else sheet.text
            flat = raw.replace('\r\n', '\n')
            self.states[path] = SheetState(path, sheet.file, flat, '\r\n' if '\r\n' in raw else '\n',
                                           sheet.uuid_path, drawing_origin(flat), original=raw, shared=sheet.shared)
        self.current = '/'
        power_nets = {item['value'] for state in self.states.values() for item in parse_instances(state.text)
                      if item['lib_id'].startswith('power:') and item['reference'].startswith('#PWR')}
        self.model = NetModel(inventory, power_nets)

    @property
    def state(self) -> 'SheetState':
        return self.states[self.current]

    @property
    def text(self) -> str:
        return self.states[self.current].text

    @text.setter
    def text(self, value: str) -> None:
        self.states[self.current].text = value

    def all_text(self) -> str:
        return '\n'.join(state.text for state in self.states.values())

    def references(self) -> set[str]:
        found = {item['reference'] for state in self.states.values() for item in parse_instances(state.text)}
        return (found - self.gone) | set(self.added)

    def instance(self, reference: str) -> dict:
        for item in parse_instances(self.text):
            if item['reference'] == reference:
                return item
        for path, state in self.states.items():
            if path != self.current and any(item['reference'] == reference for item in parse_instances(state.text)):
                raise ActionError(f'{reference} is on sheet {path}; use "in {path.lstrip("/") or "/"}" first')
        raise ActionError(f'{reference} is not a component in this schematic file')

    def root(self) -> tuple[str, str]:
        if not self.state.uuid_path:
            raise ActionError('schematic root uuid not found')
        project = re.search(r'\(project "([^"]*)"', self.states['/'].text)
        return self.state.uuid_path, project.group(1) if project else self.project

    def ensure_lib_symbol(self, lib_id: str, block: str | None = None) -> str:
        existing = lib_symbol_block(self.text, lib_id)
        if existing is not None:
            return existing
        block = block or self.find_symbol(lib_id)
        lib_start = self.text.index('(lib_symbols')
        insert_at = block_end(self.text, lib_start) - 1
        self.text = (self.text[:insert_at].rstrip() + '\n\t\t' + block + '\n\t' + self.text[insert_at:])
        return block

    def append(self, items: str) -> None:
        end = self.text.rstrip().rfind(')')
        self.text = self.text[:end] + items + self.text[end:]

    def next_origin(self) -> tuple[Decimal, Decimal]:
        # New parts fill columns of GRID_ROWS to the right of the existing drawing, so large plans stay on the sheet.
        column, row = divmod(self.state.placed, GRID_ROWS)
        return self.state.origin_x + Decimal('25.4') * column, Decimal('50.8') + Decimal('25.4') * row

    def check_text(self, label: str, text: str) -> str:
        if not FREE_TEXT.fullmatch(text):
            raise ActionError(f'{label} must be 1-64 characters without quotes or backslashes')
        return text

    def check_footprint(self, footprint: str) -> str:
        found = LIB_ID.fullmatch(footprint)
        if found and (self.libs.footprints / f'{found.group(1)}.pretty' / f'{found.group(2)}.kicad_mod').is_file():
            return footprint
        if found and found.group(1) == FOOTPRINT_LIBRARY and f'{FOOTPRINT_FOLDER}/{found.group(2)}.kicad_mod' in self.assets:
            return footprint
        if found and self.libs.project is not None:
            try:
                footprint_file(footprint, self.libs.footprints, self.libs.project)
                return footprint
            except LibraryError:
                pass
        raise ActionError(f'footprint {footprint} not found in the KiCad footprint libraries')

    def find_symbol(self, lib_id: str) -> str:
        library, name = lib_id.split(':', 1)
        pending = self.assets.get(SYMBOL_FILE) if library == SYMBOL_LIBRARY else None
        if isinstance(pending, str):
            block = symbol_block(pending, name)
            if block:
                return block.replace(f'(symbol "{name}"', f'(symbol "{lib_id}"', 1)
        return library_symbol(lib_id, self.libs.symbols, self.libs.project)

    # Imported footprints, 3D models and symbols live in project-local libraries ------------------------------
    def project_file(self, relative: str) -> str | bytes | None:
        if relative in self.assets:
            return self.assets[relative]
        path = self.libs.project / relative if self.libs.project else None
        if path is not None and path.is_file():
            return path.read_bytes() if relative.startswith(MODELS_FOLDER) else path.read_text(encoding='utf-8')
        return None

    def register_library(self, table: str, name: str, uri: str) -> None:
        self.assets[table] = with_library(self.project_file(table) or '', table, name, uri)

    def part(self, part_id: str, kind: str) -> tuple[bytes, dict]:
        if self.libs.project is None:
            raise ActionError('importing parts needs the project folder')
        if self.parts is None:
            raise ActionError('no staged part is available')
        try:
            data, meta = self.parts.load(part_id)
        except PartError as error:
            raise ActionError(str(error))
        if meta.get('kind') != kind:
            raise ActionError(f'that part is a {meta.get("kind")}, not a {kind}')
        return data, meta

    def part_name(self, requested: str, fallback: str) -> str:
        name = requested or fallback
        if not PART_NAME.fullmatch(name):
            raise ActionError('the name must use letters, digits, _ . + - only (at most 100 characters)')
        return name

    def import_footprint(self, action: Action) -> str:
        data, meta = self.part(action.value, 'footprint')
        name = self.part_name(action.reference, meta['name'])
        relative = f'{FOOTPRINT_FOLDER}/{name}.kicad_mod'
        if self.project_file(relative) is not None:
            raise ActionError(f'{FOOTPRINT_LIBRARY}:{name} already exists; pick another name with "as NAME"')
        self.assets[relative] = drop_models(rename_footprint(data.decode('utf-8'), name))
        self.register_library(FOOTPRINT_TABLE, FOOTPRINT_LIBRARY, footprint_uri())
        self.last_footprint = f'{FOOTPRINT_LIBRARY}:{name}'
        self.imports.append({'kind': 'footprint', 'lib_id': self.last_footprint, 'part_id': action.value,
                             'source': meta.get('source', 'upload'), 'attribution': meta.get('attribution', '')})
        lines = [f'Import footprint {self.last_footprint} ({meta.get("source", "upload")}, {meta.get("summary", "")})']
        linked = meta.get('model_part')
        if linked and self.parts is not None and self.parts.exists(linked):
            lines.append(self.attach_model(linked, self.last_footprint))
        return '; '.join(lines)

    def attach_3d(self, action: Action) -> str:
        target = action.footprint or self.last_footprint
        if not target:
            raise ActionError('attach_3d needs a footprint of the Agent_Footprints library (import one first)')
        return self.attach_model(action.value, target)

    def attach_model(self, part_id: str, target: str) -> str:
        data, meta = self.part(part_id, 'model')
        found = LIB_ID.fullmatch(target)
        if not found or found.group(1) != FOOTPRINT_LIBRARY:
            raise ActionError(f'a 3D model can only be attached to a footprint of {FOOTPRINT_LIBRARY}')
        name = found.group(2)
        relative = f'{FOOTPRINT_FOLDER}/{name}.kicad_mod'
        text = self.project_file(relative)
        if not isinstance(text, str):
            raise ActionError(f'footprint {target} does not exist; import it first')
        extension = 'wrl' if meta.get('extension') == 'wrl' else 'step'
        self.assets[f'{MODELS_FOLDER}/{name}.{extension}'] = data
        self.assets[relative] = set_model(text, model_uri(name, extension), meta.get('offset'), meta.get('rotate'))
        self.imports.append({'kind': 'model', 'lib_id': target, 'part_id': part_id,
                             'source': meta.get('source', 'upload'), 'attribution': meta.get('attribution', '')})
        return f'Attach the 3D model {name}.{extension} to {target}'

    def import_symbol(self, action: Action) -> str:
        data, meta = self.part(action.value, 'symbol')
        original = meta.get('original_name') or meta['name']
        block = symbol_block(data.decode('utf-8'), original)
        if block is None:
            raise ActionError('that symbol file is damaged')
        if '(extends' in block:
            raise ActionError('a symbol that derives from another one cannot be imported')
        name = self.part_name(action.reference, meta['name'])
        existing = self.project_file(SYMBOL_FILE)
        if isinstance(existing, str) and symbol_block(existing, name) is not None:
            raise ActionError(f'{SYMBOL_LIBRARY}:{name} already exists; pick another name with "as NAME"')
        block = block.replace(f'(symbol "{original}"', f'(symbol "{name}"', 1)
        block = block.replace(f'(property "Value" "{original}"', f'(property "Value" "{name}"', 1)
        block = re.sub(r'\(symbol "' + re.escape(original) + r'_(\d+_\d+)"',
                       lambda found: f'(symbol "{name}_{found.group(1)}"', block)
        if isinstance(existing, str):
            end = existing.rstrip().rfind(')')
            self.assets[SYMBOL_FILE] = existing[:end].rstrip('\n') + '\n\t' + block + '\n' + existing[end:]
        else:
            self.assets[SYMBOL_FILE] = symbol_library_text(block, '20241209')
        self.register_library(SYMBOL_TABLE, SYMBOL_LIBRARY, symbol_uri())
        self.imports.append({'kind': 'symbol', 'lib_id': f'{SYMBOL_LIBRARY}:{name}', 'part_id': action.value,
                             'source': meta.get('source', 'upload'), 'attribution': meta.get('attribution', '')})
        return (f'Import symbol {SYMBOL_LIBRARY}:{name} ({symbol_info(block)["summary"]}); use it with add_component')

    def add_component(self, action: Action) -> str:
        reference = action.reference
        if not REFERENCE.fullmatch(reference):
            raise ActionError('reference must look like R2 or C10')
        if reference in self.references():
            raise ActionError(f'{reference} already exists')
        found = LIB_ID.fullmatch(action.lib_id)
        if not found or found.group(1) == 'power':
            raise ActionError('lib_id must be Library:Symbol and not a power symbol')
        block = self.ensure_lib_symbol(action.lib_id)
        if '(extends' in block:
            raise ActionError(f'{action.lib_id} derives from another symbol, which is not supported')
        units = {int(unit) for unit in re.findall(r'\(symbol "[^"]+_(\d+)_\d+"', block)} - {0}
        if len(units) > 1:
            raise ActionError(f'{action.lib_id} has several units, which is not supported')
        pins = lib_pins(block, 1)
        if not pins:
            raise ActionError(f'{action.lib_id} has no pins')
        default_value = re.search(r'\(property "Value" "([^"]*)"', block)
        value = self.check_text('value', action.value or (default_value.group(1) if default_value else ''))
        footprint = self.check_footprint(action.footprint) if action.footprint else ''
        datasheet = re.search(r'\(property "Datasheet" "((?:[^"\\]|\\.)*)"', block)
        description = re.search(r'\(property "Description" "((?:[^"\\]|\\.)*)"', block)
        x, y = self.next_origin()
        root_uuid, project = self.root()
        self.append(render_component(
            action.lib_id, reference, value, footprint, mm(x), mm(y), list(pins),
            datasheet.group(1) if datasheet else '', description.group(1) if description else '',
            root_uuid, project))
        for number in pins:
            self.model.add_unconnected(reference, number)
        self.added.append(reference)
        self.state.placed += 1
        return f'Add {reference} ({action.lib_id}, value {value}) at {mm(x)}, {mm(y)}'

    def write_property(self, reference: str, name: str, value: str) -> None:
        instance = self.instance(reference)
        block = self.text[instance['start']:instance['end']]
        pattern = re.compile(r'(\(property "' + re.escape(name) + r'" ")((?:[^"\\]|\\.)*)(")')
        if pattern.search(block):
            block = pattern.sub(lambda match: match.group(1) + value + match.group(3), block, count=1)
        else:
            anchor = re.search(r'\n[ \t]*\((?:pin "|instances)', block)
            if not anchor:
                raise ActionError(f'cannot add a {name} field to {reference}')
            field = _property(name, value, mm(instance['x']), mm(instance['y']), hide=True)
            block = block[:anchor.start() + 1] + field + block[anchor.start() + 1:]
        self.text = self.text[:instance['start']] + block + self.text[instance['end']:]

    def set_field(self, action: Action) -> str:
        if action.field_name not in ('Value', 'Footprint'):
            raise ActionError('field_name must be Value or Footprint')
        if action.reference.startswith('#'):
            raise ActionError('power symbols cannot be edited')
        self.instance(action.reference)
        value = self.check_footprint(action.value) if action.field_name == 'Footprint' \
            else self.check_text('value', action.value)
        self.write_property(action.reference, action.field_name, value)
        return f'Set {action.reference} {action.field_name} to {value}'

    def set_property(self, action: Action) -> str:
        if (not PROPERTY_NAME.fullmatch(action.field_name) or action.field_name in RESERVED_PROPERTIES
                or action.field_name.startswith('ki_')):
            raise ActionError('property name must start with a letter, use letters, digits, _ or spaces, '
                              'and not be Reference, Value, Footprint or a ki_ field')
        if action.reference.startswith('#'):
            raise ActionError('power symbols cannot be edited')
        self.instance(action.reference)
        value = self.check_text('value', action.value)
        self.write_property(action.reference, action.field_name, value)
        return f'Set {action.reference} property {action.field_name} to {value}'

    def other_pin_points(self, ignore: str = '') -> set[tuple[str, str]]:
        points = set()
        for item in parse_instances(self.text):
            if item['reference'].startswith('#') or item['reference'] == ignore or not supported_orientation(item):
                continue
            block = lib_symbol_block(self.text, item['lib_id'])
            for local in (lib_pins(block, item['unit']).values() if block else []):
                points.add(tuple(mm(value) for value in pin_point(item, local)))
        return points

    def occupied_points(self, ignore: str = '') -> set[tuple[str, str]]:
        points = {(x, y) for x, y in re.findall(r'\(xy (\S+) (\S+)\)', self.text)}
        return points | self.other_pin_points(ignore)

    def wires(self) -> list[dict]:
        found = []
        for match in re.finditer(r'\(wire\s*\(pts\s*\(xy (\S+) (\S+)\)\s*\(xy (\S+) (\S+)\)\s*\)', self.text):
            found.append({'a': (mm(Decimal(match.group(1))), mm(Decimal(match.group(2)))),
                          'b': (mm(Decimal(match.group(3))), mm(Decimal(match.group(4)))),
                          'start': match.start(), 'end': block_end(self.text, match.start())})
        return found

    def drag_options(self, wire: dict, mapping: dict) -> list[list[tuple]]:
        """Ways to redraw a wire whose end(s) moved with a pin, the one that keeps its first leg first.

        Each way is a list of segments; an empty list means the wire shrank to nothing."""
        first, second = wire['a'], wire['b']
        n0, n1 = mapping.get(first, first), mapping.get(second, second)
        if n0 == n1:
            return [[]]
        if n0[0] == n1[0] or n0[1] == n1[1]:
            return [[(n0, n1)]]
        horizontal = first[1] == second[1]
        if first in mapping and second in mapping:
            start, end = n0, n1
            corners = [(n1[0], n0[1]), (n0[0], n1[1])]
        else:
            start, end = (n0, n1) if first in mapping else (n1, n0)
            corners = [(end[0], start[1]), (start[0], end[1])]
        if not horizontal:
            corners.reverse()
        return [[(start, corner), (corner, end)] for corner in corners]

    def wire_text(self, wire: dict, segments: list[tuple]) -> str:
        piece = self.text[wire['start']:wire['end']]
        blocks = []
        for index, (p, q) in enumerate(segments):
            block = piece if index == 0 else re.sub(r'\(uuid "[^"]*"\)', f'(uuid "{uuid4()}")', piece)
            blocks.append(re.sub(r'\(pts\s*\(xy \S+ \S+\)\s*\(xy \S+ \S+\)\s*\)',
                                 f'(pts\n\t\t\t(xy {p[0]} {p[1]}) (xy {q[0]} {q[1]})\n\t\t)', block, count=1))
        return '\n\t'.join(blocks)

    @staticmethod
    def segment_clean(segment: tuple, shared: set, hard: set, others: list[tuple]) -> bool:
        """A new wire leg must touch nothing but its own ends: no other pin, label, wire end or wire."""
        a, b = (Decimal(segment[0][0]), Decimal(segment[0][1])), (Decimal(segment[1][0]), Decimal(segment[1][1]))
        for point in hard - shared:
            if point_on_segment((Decimal(point[0]), Decimal(point[1])), a, b):
                return False
        for other in others:
            p, q = (Decimal(other[0][0]), Decimal(other[0][1])), (Decimal(other[1][0]), Decimal(other[1][1]))
            for end in (other[0], other[1]):
                if end not in shared and point_on_segment((Decimal(end[0]), Decimal(end[1])), a, b):
                    return False
            for end, value in ((segment[0], a), (segment[1], b)):
                if end not in shared and point_on_segment(value, p, q):
                    return False
        return True

    def remove_attachments(self, points: set[tuple[str, str]], blocked: set[tuple[str, str]],
                           include_no_connect: bool) -> int:
        ranges = []
        for match in re.finditer(r'\(label "[^"]*"\s*\(at (\S+) (\S+) \S+\)', self.text):
            if (match.group(1), match.group(2)) in points - blocked:
                ranges.append((match.start(), block_end(self.text, match.start())))
        if include_no_connect:
            for match in re.finditer(r'\(no_connect\s*\(at (\S+) (\S+)\)', self.text):
                if (match.group(1), match.group(2)) in points - blocked:
                    ranges.append((match.start(), block_end(self.text, match.start())))
        for item in parse_instances(self.text):
            if item['reference'].startswith('#') and (mm(item['x']), mm(item['y'])) in points - blocked:
                ranges.append((item['start'], item['end']))
        self.cut(ranges)
        return len(set(ranges))

    def cut(self, ranges: list[tuple[int, int]]) -> None:
        for start, end in sorted(set(ranges), reverse=True):
            while start > 0 and self.text[start - 1] in '\t ':
                start -= 1
            if self.text[end:end + 1] == '\n':
                end += 1
            self.text = self.text[:start] + self.text[end:]

    def delete_component(self, action: Action) -> str:
        if action.reference.startswith('#'):
            raise ActionError('power symbols cannot be deleted')
        instance = self.instance(action.reference)
        points = set()
        block = lib_symbol_block(self.text, instance['lib_id'])
        if block and supported_orientation(instance):
            points = {tuple(mm(value) for value in pin_point(instance, local))
                      for local in lib_pins(block, instance['unit']).values()}
        blocked = self.occupied_points(ignore=action.reference)
        self.cut([(instance['start'], instance['end'])])
        removed = self.remove_attachments(points, blocked, include_no_connect=True)
        self.model.remove_pins(action.reference)
        if action.reference in self.added:
            self.added.remove(action.reference)
        self.gone.add(action.reference)
        return f'Delete {action.reference} and {removed} label/power symbol/no-connect marker(s) on its pins'

    def rename_component(self, action: Action) -> str:
        new = action.value
        if action.reference.startswith('#') or not REFERENCE.fullmatch(new):
            raise ActionError('the new reference must look like R2 or C10')
        instance = self.instance(action.reference)
        if new in self.references():
            raise ActionError(f'{new} already exists')
        block = self.text[instance['start']:instance['end']]
        block = block.replace(f'(property "Reference" "{action.reference}"', f'(property "Reference" "{new}"')
        block = block.replace(f'(reference "{action.reference}")', f'(reference "{new}")')
        self.text = self.text[:instance['start']] + block + self.text[instance['end']:]
        self.model.rename_reference(action.reference, new)
        self.added = [new if reference == action.reference else reference for reference in self.added]
        self.gone.add(action.reference)
        return f'Rename {action.reference} to {new}'

    def disconnect_pin(self, action: Action) -> str:
        point = self.pin_position(action.pin_a)
        if point in {(x, y) for x, y in re.findall(r'\(xy (\S+) (\S+)\)', self.text)}:
            raise ActionError(f'{action.pin_a} is connected by a wire, which is not supported')
        removed = self.remove_attachments({point}, set(), include_no_connect=False)
        if not removed:
            raise ActionError(f'{action.pin_a} has no label or power symbol to remove')
        self.model.disconnect(action.pin_a)
        return f'Disconnect {action.pin_a} by removing {removed} label/power symbol(s)'

    def no_connect(self, action: Action) -> str:
        point = self.pin_position(action.pin_a)
        net = self.model.pin_net.get(action.pin_a)
        if net is None or not is_auto_net(net) or len(self.model.members[net]) > 1:
            raise ActionError(f'{action.pin_a} is connected to something; disconnect it first')
        if re.search(r'\(no_connect\s*\(at ' + re.escape(point[0]) + ' ' + re.escape(point[1]) + r'\)', self.text):
            raise ActionError(f'{action.pin_a} already has a no-connect marker')
        self.append(f'\t(no_connect\n\t\t(at {point[0]} {point[1]})\n\t\t(uuid "{uuid4()}")\n\t)\n')
        return f'Mark {action.pin_a} as intentionally unconnected'

    def pin_position(self, pin: str) -> tuple[str, str]:
        if SHEET_PIN_REFERENCE.fullmatch(pin):
            return self.sheet_pin_position(pin)
        found = PIN_REFERENCE.fullmatch(pin)
        if not found:
            raise ActionError(f'{pin} must look like R2.1')
        instance = self.instance(found.group(1))
        if not supported_orientation(instance):
            raise ActionError(f'{found.group(1)} has an unsupported rotation or mirror')
        block = lib_symbol_block(self.text, instance['lib_id'])
        pins = lib_pins(block, instance['unit']) if block else {}
        if found.group(2) not in pins:
            raise ActionError(f'{found.group(1)} has no pin {found.group(2)}; its pins are '
                              f'{describe_pins(block, instance["unit"]) if block else "unknown"}')
        x, y = pin_point(instance, pins[found.group(2)])
        return mm(x), mm(y)

    def connect_pins(self, action: Action) -> str:
        for pin in filter(None, (action.pin_a, action.pin_b)):
            if not (PIN_REFERENCE.fullmatch(pin) or SHEET_PIN_REFERENCE.fullmatch(pin)):
                raise ActionError(f'{pin} must look like R2.1 or SHEET/PIN')
        if not action.pin_a:
            raise ActionError('pin_a is required')
        if action.net and not NET_NAME.fullmatch(action.net):
            raise ActionError('net may only contain letters, digits and _+-./')
        if action.field_name not in ('', 'global', 'wire'):
            raise ActionError('connect takes no option other than global or wire')
        pin_points = {pin: self.pin_position(pin) for pin in filter(None, (action.pin_a, action.pin_b))}
        if action.field_name == 'wire':
            return self.connect_with_wire(action, pin_points)
        if action.field_name == 'global':
            if action.pin_b or not action.net:
                raise ActionError('global applies to "connect REF.PIN net NAME global"')
            if action.net in self.model.power_nets:
                raise ActionError(f'{action.net} is a power net; connect it without global')
            if action.net not in self.model.globals:
                if self.model.netlist_name(action.net) in self.model.members:
                    raise ActionError(f'net {action.net} already exists as a local net; choose another name')
                self.model.globals.add(action.net)
        for pin in filter(None, (action.pin_a, action.pin_b)):
            self.alias_foreign_net(pin, pin_points[pin])
        name, label_pins = self.model.resolve(action.pin_a, action.pin_b, action.net)
        if name in self.model.power_nets:
            self.ensure_lib_symbol(f'power:{name}')
            root_uuid, project = self.root()
            numbers = [int(number) for number in re.findall(r'"#PWR(\d+)"', self.all_text())]
            for offset, pin in enumerate(label_pins, start=1):
                self.append(render_power_symbol(
                    name, f'#PWR{max(numbers, default=0) + offset:02d}', *pin_points[pin], root_uuid, project))
            marker = f'power symbol {name} on {", ".join(label_pins)}'
        elif name in self.model.globals:
            self.append(''.join(render_global_label(name, *pin_points[pin]) for pin in label_pins))
            marker = f'global label {name} on {", ".join(label_pins)}'
        else:
            self.append(''.join(
                '' if self.attach_hierarchical_label(name, pin_points[pin]) else render_label(name, *pin_points[pin])
                for pin in label_pins))
            marker = f'net label {name} on {", ".join(label_pins)}'
        target = action.pin_b or f'net {action.net}'
        return f'Connect {action.pin_a} to {target} using {marker}'

    def route_wire(self, start: tuple[Decimal, Decimal], end: tuple[Decimal, Decimal]) -> list:
        """A straight wire or an L-shaped one whose corner and legs touch no other pin, label or wire end."""
        if start[0] == end[0] or start[1] == end[1]:
            options = [[start, end]]
        else:
            options = [[start, (end[0], start[1]), end], [start, (start[0], end[1]), end]]
        obstacles = {(Decimal(x), Decimal(y)) for x, y in self.occupied_points() | self.attachment_points()}
        obstacles -= {start, end}
        for route in options:
            if not any(point_on_segment(point, route[i], route[i + 1]) for i in range(len(route) - 1)
                       for point in obstacles):
                return route
        raise ActionError('no clean wire route between these pins; connect them with a net label instead')

    def connect_with_wire(self, action: Action, pin_points: dict) -> str:
        if not action.pin_b or action.net:
            raise ActionError('wire joins two pins: "connect REF.PIN REF.PIN wire"')
        start = tuple(Decimal(value) for value in pin_points[action.pin_a])
        end = tuple(Decimal(value) for value in pin_points[action.pin_b])
        route = self.route_wire(start, end)
        self.model.merge_wired(action.pin_a, action.pin_b)
        self.append(''.join(render_wire(mm(route[i][0]), mm(route[i][1]), mm(route[i + 1][0]), mm(route[i + 1][1]))
                            for i in range(len(route) - 1)))
        return f'Connect {action.pin_a} to {action.pin_b} with a wire of {len(route) - 1} segment(s)'

    def set_flag(self, action: Action) -> str:
        if action.field_name not in FLAGS or action.value not in ('yes', 'no'):
            raise ActionError(f'use set_flag REF {"|".join(FLAGS)} yes|no')
        if action.reference.startswith('#'):
            raise ActionError('power symbols cannot be edited')
        instance = self.instance(action.reference)
        block = self.text[instance['start']:instance['end']]
        pattern = re.compile(r'\(' + action.field_name + r' (?:yes|no)\)')
        if not pattern.search(block):
            raise ActionError(f'{action.reference} has no {action.field_name} setting in the file')
        block = pattern.sub(f'({action.field_name} {action.value})', block, count=1)
        self.text = self.text[:instance['start']] + block + self.text[instance['end']:]
        return f'Set {action.reference} {action.field_name} to {action.value}'

    def alias_foreign_net(self, pin: str, point: tuple[str, str]) -> None:
        """A net that KiCad names after another sheet is joined here through the label that is on the pin."""
        net = self.model.pin_net.get(pin)
        if not net or is_auto_net(net):
            return
        try:
            self.model.label_text(net)
            return
        except ActionError:
            pass
        for match in re.finditer(LABEL_TEXT_AT, self.text):
            if (match.group(2), match.group(3)) == point:
                self.model.aliases[net] = match.group(1)
                return

    def attach_hierarchical_label(self, name: str, point: tuple[str, str]) -> bool:
        """Inside a sheet, the pin's hierarchical label is moved onto the first pin given its name."""
        if self.current == '/':
            return False
        taken = self.occupied_points()
        for match in re.finditer(r'\(hierarchical_label "' + re.escape(name) + r'"\s*\(shape \w+\)\s*'
                                 r'\(at (\S+) (\S+) \S+\)', self.text):
            if (match.group(1), match.group(2)) not in taken:
                text = self.text[match.start():match.end()]
                moved = re.sub(r'\(at \S+ \S+ \S+\)', f'(at {point[0]} {point[1]} 0)', text)
                self.text = self.text[:match.start()] + moved + self.text[match.end():]
                return True
        return False

    def add_pwr_flag(self, action: Action) -> str:
        instances = parse_instances(self.text)
        power = [item for item in instances if item['lib_id'].startswith('power:')
                 and item['reference'].startswith('#PWR') and item['value'] == action.net]
        if not power:
            raise ActionError(f'no power symbol with net {action.net} in this file')
        x, y = power[0]['x'], power[0]['y']
        if any(item['lib_id'] == 'power:PWR_FLAG' and (item['x'], item['y']) == (x, y) for item in instances):
            raise ActionError(f'net {action.net} already has a PWR_FLAG at that position')
        self.ensure_lib_symbol('power:PWR_FLAG')
        numbers = [int(number) for number in re.findall(r'"#FLG(\d+)"', self.all_text())]
        root_uuid, project = self.root()
        self.append(render_flag(f'#FLG{max(numbers, default=0) + 1:02d}', mm(x), mm(y), root_uuid, project))
        return f'Add PWR_FLAG on net {action.net}'

    def paper_size(self) -> tuple[Decimal, Decimal]:
        return paper_dimensions(self.text)[1:]

    def snap(self, value: str, label: str) -> Decimal:
        try:
            number = Decimal(value)
        except InvalidOperation:
            raise ActionError(f'{label} must be a number in millimetres')
        if not number.is_finite() or abs(number) > 5000:
            raise ActionError(f'{label} is out of range')
        return (number / GRID).to_integral_value() * GRID

    def attachments_at(self, points: set[tuple[str, str]]) -> list[tuple[int, int]]:
        """Labels, no-connect markers and power symbols sitting exactly on the given points."""
        found = []
        for match in re.finditer(LABEL_AT, self.text):
            if (match.group(1), match.group(2)) in points:
                found.append((match.start(), block_end(self.text, match.start())))
        for match in re.finditer(r'\((?:no_connect|junction)\s*\(at (\S+) (\S+)\)', self.text):
            if (match.group(1), match.group(2)) in points:
                found.append((match.start(), block_end(self.text, match.start())))
        for item in parse_instances(self.text):
            if item['reference'].startswith('#') and (mm(item['x']), mm(item['y'])) in points:
                found.append((item['start'], item['end']))
        return found

    def attachment_points(self) -> set[tuple[str, str]]:
        points = {(match.group(1), match.group(2)) for match in re.finditer(LABEL_AT, self.text)}
        points |= set(re.findall(r'\((?:no_connect|junction)\s*\(at (\S+) (\S+)\b', self.text))
        points |= {(mm(item['x']), mm(item['y'])) for item in parse_instances(self.text)
                   if item['reference'].startswith('#')}
        return points

    def reposition(self, reference: str, x: Decimal, y: Decimal, matrix: tuple, verb: str) -> str:
        """Move and/or reorient a symbol, carrying along the labels, power symbols and markers on its pins."""
        if reference.startswith('#'):
            raise ActionError('power symbols cannot be moved')
        instance = self.instance(reference)
        if not supported_orientation(instance):
            raise ActionError(f'{reference} has an unsupported rotation or mirror')
        block = lib_symbol_block(self.text, instance['lib_id'])
        pins = lib_pins(block, instance['unit']) if block else {}
        old_matrix = orientation(instance['rotation'], instance['mirror'])
        rotation, mirror = canonical_orientation(matrix)
        moved = {**instance, 'x': x, 'y': y, 'rotation': rotation, 'mirror': mirror}
        if (x, y, rotation, mirror) == (instance['x'], instance['y'], instance['rotation'] % 360, instance['mirror']):
            raise ActionError(f'{reference} is already there')
        width, height = self.paper_size()
        if not (0 <= x <= width and 0 <= y <= height):
            raise ActionError(f'{reference} would leave the sheet, which is {width} x {height} mm')
        old = {number: tuple(mm(value) for value in pin_point(instance, local)) for number, local in pins.items()}
        new = {number: tuple(mm(value) for value in pin_point(moved, local)) for number, local in pins.items()}
        pins_elsewhere = self.other_pin_points(reference)
        wires = self.wires()
        old_points = set(old.values())
        for number, point in old.items():
            if point in pins_elsewhere:
                raise ActionError(f'{reference}.{number} touches another pin; moving it would break that '
                                  'connection, so edit it in KiCad')
            if any(point not in (wire['a'], wire['b']) and point_on_wire(point, wire) for wire in wires):
                raise ActionError(f'a wire passes through {reference}.{number}; edit it in KiCad')
        keepers = self.attachment_points() - old_points
        followed = [wire for wire in wires if wire['a'] in old_points or wire['b'] in old_points]
        for number, point in new.items():
            if point in pins_elsewhere or point in keepers:
                raise ActionError(f'{reference}.{number} would land on something else at {point[0]}, {point[1]}')
            if any(point_on_wire(point, wire) for wire in wires if wire not in followed):
                raise ActionError(f'{reference}.{number} would land on a wire at {point[0]}, {point[1]}')
        edits, carried = [], 0
        mapping = {old[number]: new[number] for number in old}
        hard = pins_elsewhere | set(new.values()) | keepers
        others = [(wire['a'], wire['b']) for wire in wires if wire not in followed]
        for wire in followed:
            ends = {mapping.get(wire['a'], wire['a']), mapping.get(wire['b'], wire['b'])}
            for segments in self.drag_options(wire, mapping):
                if all(self.segment_clean(segment, ends, hard, others) for segment in segments):
                    break
            else:
                raise ActionError(f'moving {reference} would make a wire touch another pin or wire; '
                                  'edit it in KiCad')
            others.extend(segments)
            replacement = self.wire_text(wire, segments)
            start, end = wire['start'], wire['end']
            if not replacement:
                while start > 0 and self.text[start - 1] in '\t ':
                    start -= 1
                end += 1 if self.text[end:end + 1] == '\n' else 0
            edits.append((start, end, replacement))
        for number, point in old.items():
            for start, end in self.attachments_at({point}):
                edits.append((start, end, re.sub(r'\(at [^\s)]+ [^\s)]+', f'(at {new[number][0]} {new[number][1]}',
                                                 self.text[start:end], count=1)))
                carried += 1
        relative = matmul(matrix, (old_matrix[0], old_matrix[2], old_matrix[1], old_matrix[3]))

        def move_property(match: re.Match) -> str:
            rx, ry = transform(relative, Decimal(match.group(2)) - instance['x'], instance['y'] - Decimal(match.group(3)))
            return f'{match.group(1)}{mm(x + rx)} {mm(y - ry)}'

        text = self.text[instance['start']:instance['end']]
        text = re.sub(r'\n[ \t]*\(mirror \w+\)', '', text, count=1)
        text = re.sub(r'\(at \S+ \S+(?: \S+)?\)', f'(at {mm(x)} {mm(y)} {rotation})', text, count=1)
        if mirror:
            text = re.sub(r'(\(at [^\n]*\))', lambda found: f'{found.group(1)}\n\t\t(mirror {mirror})', text, count=1)
        text = re.sub(r'(\(property "[^"]*" "(?:[^"\\]|\\.)*"\s*\(at )([^\s)]+) ([^\s)]+)', move_property, text)
        edits.append((instance['start'], instance['end'], text))
        for start, end, replacement in sorted(edits, reverse=True):
            self.text = self.text[:start] + replacement + self.text[end:]
        suffix = f', carrying {carried} label/power symbol/marker(s)' if carried else ''
        if followed:
            suffix += f', dragging {len(followed)} wire(s)'
        return f'{verb} {reference}{suffix}'

    def move_component(self, action: Action) -> str:
        instance = self.instance(action.reference)
        x, y = self.snap(action.x, 'x'), self.snap(action.y, 'y')
        matrix = orientation(instance['rotation'], instance['mirror'])
        return self.reposition(action.reference, x, y, matrix, f'Move to ({mm(x)}, {mm(y)})')

    def shift_component(self, action: Action) -> str:
        instance = self.instance(action.reference)
        dx, dy = self.snap(action.x, 'dx'), self.snap(action.y, 'dy')
        matrix = orientation(instance['rotation'], instance['mirror'])
        return self.reposition(action.reference, instance['x'] + dx, instance['y'] + dy, matrix,
                               f'Shift by ({mm(dx)}, {mm(dy)})')

    def rotate_component(self, action: Action) -> str:
        instance = self.instance(action.reference)
        try:
            angle = int(Decimal(action.value))
        except (InvalidOperation, ValueError):
            angle = 0
        if angle % 90 or angle % 360 == 0:
            raise ActionError('the angle must be 90, 180 or 270 degrees counter-clockwise (-90 turns clockwise)')
        matrix = matmul(ROTATIONS[angle % 360], orientation(instance['rotation'], instance['mirror']))
        return self.reposition(action.reference, instance['x'], instance['y'], matrix,
                               f'Rotate by {angle % 360} degrees counter-clockwise')

    def mirror_component(self, action: Action) -> str:
        instance = self.instance(action.reference)
        if action.value not in ('x', 'y'):
            raise ActionError('mirror takes x (flip top to bottom) or y (flip left to right)')
        matrix = matmul(MIRRORS[action.value], orientation(instance['rotation'], instance['mirror']))
        return self.reposition(action.reference, instance['x'], instance['y'], matrix,
                               f'Mirror ({"top to bottom" if action.value == "x" else "left to right"})')

    def add_note(self, action: Action) -> str:
        if not NOTE_TEXT.fullmatch(action.value):
            raise ActionError('the note must be 1-200 characters without quotes or backslashes')
        count = len(re.findall(r'\n\t\(text "', self.text))
        if action.x or action.y:
            x, y = self.snap(action.x, 'x'), self.snap(action.y, 'y')
        else:
            x = Decimal('25.4')
            y = self.snap(str(self.paper_size()[1] - Decimal('12.7')), 'y') - Decimal('7.62') * count
        width, height = self.paper_size()
        if not (0 <= x <= width and 0 <= y <= height):
            raise ActionError(f'the note would leave the sheet, which is {width} x {height} mm')
        self.append(render_note(action.value, mm(x), mm(y)))
        return f'Add note "{action.value}" at ({mm(x)}, {mm(y)})'

    def rename_net(self, action: Action) -> str:
        old, new = action.net, action.value
        if not (NET_NAME.fullmatch(old) and NET_NAME.fullmatch(new)) or old == new:
            raise ActionError('give two different net names made of letters, digits and _+-./')
        if old in self.model.power_nets or new in self.model.power_nets:
            raise ActionError('nets that come from power symbols cannot be renamed')
        old_name, new_name = self.model.netlist_name(old), self.model.netlist_name(new)
        if old_name not in self.model.members:
            raise ActionError(f'there is no net named {old} in this sheet')
        if self.model.exists(new_name):
            raise ActionError(f'net name {new} is already used; renaming would merge two nets')
        pattern = re.compile(r'\(label "' + re.escape(old) + '"')
        count = len(pattern.findall(self.text))
        if not count:
            raise ActionError(f'net {old} has no net label in this sheet to rename')
        self.text = pattern.sub(f'(label "{new}"', self.text)
        self.model.rename_net(old_name, new_name)
        return f'Rename net {old} to {new} ({count} label(s))'

    def find_sheet(self, name: str) -> dict:
        for symbol in parse_sheet_symbols(self.text):
            if symbol['name'] == name:
                return symbol
        names = ', '.join(symbol['name'] for symbol in parse_sheet_symbols(self.text)) or 'none'
        raise ActionError(f'there is no sheet named {name} on this page; its sheets are: {names}')

    def child_path(self, name: str) -> str:
        return f"{'' if self.current == '/' else self.current}/{name}"

    def child_state(self, name: str) -> 'SheetState':
        state = self.states.get(self.child_path(name))
        if state is None:
            raise ActionError(f'the file of sheet {name} could not be read')
        if state.shared:
            raise ActionError(f'sheet {name} shares its file with other sheets, which is not supported')
        return state

    def select_sheet(self, action: Action) -> str:
        target = action.value
        if target == '/':
            path = '/'
        elif target == '..':
            if self.current == '/':
                raise ActionError('already on the top sheet')
            path = self.current.rsplit('/', 1)[0] or '/'
        else:
            self.find_sheet(target)
            self.child_state(target)
            path = self.child_path(target)
        self.current = path
        self.model.prefix = '' if path == '/' else path
        return f'Work on sheet {path}'

    def add_sheet(self, action: Action) -> str:
        name, file = action.reference, action.value
        if not SHEET_NAME.fullmatch(name):
            raise ActionError('the sheet name may only contain letters, digits, _ and -')
        if not SHEET_FILE.fullmatch(file):
            raise ActionError('the sheet file must look like power.kicad_sch (letters, digits, _ and -)')
        if any(symbol['name'] == name for symbol in parse_sheet_symbols(self.text)):
            raise ActionError(f'a sheet named {name} already exists on this page')
        if file in self.existing_files or any(state.file == file for state in self.states.values()):
            raise ActionError(f'{file} already exists; choose a new file name')
        width, height = self.paper_size()
        if action.x or action.y:
            x, y = self.snap(action.x, 'x'), self.snap(action.y, 'y')
        else:
            x, y = Decimal('25.4') + Decimal('63.5') * self.state.sheets_placed, Decimal('12.7')
        box_w, box_h = Decimal('30.48'), Decimal('25.4')
        if not (0 <= x and x + box_w <= width and 0 <= y and y + box_h <= height):
            raise ActionError(f'the sheet would leave the page, which is {width} x {height} mm')
        project = self.root()[1]
        sheet_uuid = str(uuid4())
        self.append(render_sheet(name, file, mm(x), mm(y), mm(box_w), mm(box_h), sheet_uuid, project,
                                 self.state.uuid_path, str(len(self.states) + 1),
                                 mm(y - Decimal('0.7116')), mm(y + box_h + Decimal('0.5846'))))
        child_text = new_sheet_text(self.states['/'].text)
        uuid_path = f'{self.state.uuid_path}/{sheet_uuid}'
        self.states[self.child_path(name)] = SheetState(
            self.child_path(name), file, child_text, self.state.newline, uuid_path, drawing_origin(child_text),
            original='', created=True)
        self.existing_files.add(file)
        self.state.sheets_placed += 1
        return f'Add sheet {name} ({file}) at ({mm(x)}, {mm(y)})'

    def add_sheet_pin(self, action: Action) -> str:
        name, shape = action.field_name, action.value
        if not SHEET_PIN_NAME.fullmatch(name):
            raise ActionError('the pin name may only contain letters, digits, _ - + and .')
        if shape not in SHEET_SHAPES:
            raise ActionError(f'the pin type must be one of {", ".join(SHEET_SHAPES)}')
        symbol = self.find_sheet(action.reference)
        child = self.child_state(action.reference)
        if any(pin['name'] == name for pin in symbol['pins']):
            raise ActionError(f'sheet {action.reference} already has a pin named {name}')
        left = shape in ('input', 'passive')
        angle = '180' if left else '0'
        index = sum(1 for pin in symbol['pins'] if (pin['angle'] == '180') == left)
        sx, sy, sw, sh = (Decimal(symbol[key]) for key in ('x', 'y', 'width', 'height'))
        y = sy + Decimal('2.54') * (index + 1)
        new_h = max(sh, Decimal('2.54') * (index + 2))
        block = self.text[symbol['start']:symbol['end']]
        anchor = block.rfind('\n\t\t(instances')
        if anchor < 0:
            raise ActionError(f'sheet {action.reference} cannot take pins')
        block = block[:anchor + 1] + render_sheet_pin(name, shape, mm(sx if left else sx + sw), mm(y), angle) \
            + block[anchor + 1:]
        if new_h != sh:
            block = re.sub(r'\(size (\S+) \S+\)', f'(size \\1 {mm(new_h)})', block, count=1)
            block = re.sub(r'(\(property "Sheet ?file" "[^"]*"\s*\(at \S+ )\S+',
                           lambda found: f'{found.group(1)}{mm(sy + new_h + Decimal("0.5846"))}', block, count=1)
        self.text = self.text[:symbol['start']] + block + self.text[symbol['end']:]
        count = len(re.findall(r'\n\t\(hierarchical_label ', child.text))
        end = child.text.rstrip().rfind(')')
        child.text = child.text[:end] + render_hierarchical_label(
            name, shape, '12.7', mm(Decimal('25.4') + Decimal('7.62') * count), '180') + child.text[end:]
        return f'Add {shape} pin {name} to sheet {action.reference} and a hierarchical label {name} inside it'

    def sheet_pin_position(self, pin: str) -> tuple[str, str]:
        found = SHEET_PIN_REFERENCE.fullmatch(pin)
        symbol = self.find_sheet(found.group(1))
        for candidate in symbol['pins']:
            if candidate['name'] == found.group(2):
                point = (mm(Decimal(candidate['x'])), mm(Decimal(candidate['y'])))
                if pin not in self.model.pin_net:
                    if point in self.attachment_points() | self.occupied_points():
                        raise ActionError(f'{pin} already has something attached; edit it in KiCad')
                    self.model.add_unconnected_named(pin)
                return point
        pins = ', '.join(candidate['name'] for candidate in symbol['pins']) or 'none'
        raise ActionError(f'sheet {found.group(1)} has no pin {found.group(2)}; its pins are {pins}')

    def undo_last(self, action: Action) -> str:
        raise ActionError('undo must be the only command of a plan')

    def apply(self, action: Action) -> str:
        snapshot = (copy.deepcopy(self.states), self.current, list(self.added), set(self.gone),
                    copy.deepcopy(self.model), set(self.existing_files), dict(self.assets), list(self.imports),
                    self.last_footprint)
        try:
            return getattr(self, action.kind)(action)
        except (ValueError, OSError):
            (self.states, self.current, self.added, self.gone, self.model, self.existing_files, self.assets,
             self.imports, self.last_footprint) = snapshot
            raise

    def results(self) -> tuple[dict[str, str | bytes], list[str]]:
        """The files that differ from what was read (line endings restored) and the ones that are new."""
        files: dict[str, str | bytes] = {}
        created = []
        for state in self.states.values():
            text = state.text.replace('\n', state.newline)
            if state.created:
                created.append(state.file)
            if state.created or text != state.original:
                files[state.file] = text
        files.update(self.assets)
        return files, created


def build_edits(actions: list[Action], text: str, inventory: dict, libs: Libraries, project: str = '',
                sheets: dict[str, Sheet] | None = None, existing_files: set[str] | None = None,
                parts: PartStore | None = None) -> Built:
    if len(actions) > MAX_ACTIONS:
        return Built(text, [f'too many actions ({len(actions)}); at most {MAX_ACTIONS} are allowed'], [])
    editor = Editor(text, inventory, libs, project, sheets, existing_files, parts)
    errors, lines = [], []
    for index, action in enumerate(actions, start=1):
        try:
            lines.append(editor.apply(action))
        except (ValueError, OSError) as error:
            errors.append(f'action {index} ({action.kind}): {error}')
    root = editor.states['/']
    files, created = editor.results()
    return Built(root.text.replace('\n', root.newline), errors, lines, files, created, editor.imports)


def describe_components(text: str) -> list[dict]:
    described = []
    for item in parse_instances(text):
        if item['reference'].startswith('#'):
            continue
        block = lib_symbol_block(text, item['lib_id'])
        pins = sorted(lib_pins(block, item['unit']), key=lambda number: (len(number), number)) if block else []
        described.append({'reference': item['reference'], 'lib_id': item['lib_id'], 'pins': pins,
                          'mirrored': bool(item['mirror']), 'x': mm(item['x']), 'y': mm(item['y']),
                          'rotation': item['rotation'] % 360, 'mirror': item['mirror']})
    return described


def instance_property(text: str, reference: str, name: str) -> str | None:
    for item in parse_instances(text):
        if item['reference'] == reference:
            found = re.search(r'\(property "' + re.escape(name) + r'" "((?:[^"\\]|\\.)*)"',
                              text[item['start']:item['end']])
            return found.group(1) if found else None
    return None


def final_ref(reference: str, actions: list[Action], start: int) -> str | None:
    for action in actions[start:]:
        if action.kind == 'delete_component' and action.reference == reference:
            return None
        if action.kind == 'rename_component' and action.reference == reference:
            reference = action.value
    return reference


def final_pin(pin: str, actions: list[Action], start: int) -> str | None:
    if '.' not in pin:
        return pin
    reference, number = pin.split('.', 1)
    final = final_ref(reference, actions, start)
    return None if final is None else f'{final}.{number}'


def pin_touched_later(pin: str, actions: list[Action], index: int) -> bool:
    target = final_pin(pin, actions, index + 1)
    for later, action in enumerate(actions[index + 1:], start=index + 1):
        if action.kind in ('connect_pins', 'disconnect_pin') and any(
                candidate and final_pin(candidate, actions, later + 1) == target
                for candidate in (action.pin_a, action.pin_b)):
            return True
    return False


def field_overwritten_later(reference: str, field_name: str, actions: list[Action], index: int) -> bool:
    final = final_ref(reference, actions, index + 1)
    return any(action.kind in ('set_field', 'set_property') and action.field_name == field_name
               and final_ref(action.reference, actions, later + 1) == final
               for later, action in enumerate(actions[index + 1:], start=index + 1))


def partition(inventory: dict, rename: dict[str, str], dropped: set[str], keep: set[str]) -> set[frozenset]:
    groups = set()
    for net in inventory['nets']:
        pins = {f"{rename.get(node['reference'], node['reference'])}.{node['pin']}"
                for node in net['connections'] if node['reference'] not in dropped}
        pins = {pin for pin in pins if pin.split('.')[0] in keep}
        if pins:
            groups.add(frozenset(pins))
    return groups


def verify(before: dict, after: dict, actions: list[Action], text_after: str = '',
           report_after: dict | None = None) -> list[str]:
    problems = []
    before_components = {item['reference']: item for item in before['components']}
    after_components = {item['reference']: item for item in after['components']}
    alive = set(before_components)
    for action in actions:
        if action.kind == 'add_component':
            alive.add(action.reference)
        elif action.kind == 'delete_component':
            alive.discard(action.reference)
        elif action.kind == 'rename_component':
            alive.discard(action.reference)
            alive.add(action.value)
    for reference in sorted(alive - after_components.keys()):
        problems.append(f'component {reference} disappeared')
    for reference in sorted(after_components.keys() - alive):
        problems.append(f'{reference} is still in the schematic although the plan removed it')
    pin_net = {f"{node['reference']}.{node['pin']}": net['name']
               for net in after['nets'] for node in net['connections']}
    pin_group = {f"{node['reference']}.{node['pin']}": frozenset(
        f"{other['reference']}.{other['pin']}" for other in net['connections'])
        for net in after['nets'] for node in net['connections']}
    hierarchy = any(action.kind in ('add_sheet', 'add_sheet_pin', 'select_sheet') for action in actions)
    current = '/'
    planned_pins: set[tuple[str, str]] = set()
    renames: dict[str, str] = {}
    parent_side: dict[tuple[str, str], tuple[str, str]] = {}
    child_side: dict[tuple[str, str], str] = {}
    for index, action in enumerate(actions):
        if action.kind == 'select_sheet':
            current = '/' if action.value == '/' else (current.rsplit('/', 1)[0] or '/') if action.value == '..' \
                else f"{'' if current == '/' else current}/{action.value}"
        elif action.kind == 'add_sheet_pin':
            planned_pins.add((f"{'' if current == '/' else current}/{action.reference}", action.field_name))
        prefix = '' if current == '/' else current
        final = final_ref(action.reference, actions, index + 1) if action.reference else None
        component = after_components.get(final) if final else None
        if action.kind == 'add_component':
            if (component is not None and action.value and component['value'] != action.value
                    and not field_overwritten_later(action.reference, 'Value', actions, index)):
                problems.append(f'{final} value is {component["value"]!r}, expected {action.value!r}')
        elif action.kind == 'set_field' and component is not None:
            if (component[action.field_name.lower()] != action.value
                    and not field_overwritten_later(action.reference, action.field_name, actions, index)):
                problems.append(f'{final} {action.field_name} was not updated')
        elif action.kind == 'set_property' and component is not None and text_after:
            if (instance_property(text_after, final, action.field_name) != action.value
                    and not field_overwritten_later(action.reference, action.field_name, actions, index)):
                problems.append(f'{final} property {action.field_name} was not updated')
        elif action.kind == 'rename_net':
            origin = next((first for first, last in renames.items() if last == f'{prefix}/{action.net}'),
                          f'{prefix}/{action.net}')
            renames[origin] = f'{prefix}/{action.value}'
        elif action.kind == 'connect_pins':
            sheet_pins = [pin for pin in (action.pin_a, action.pin_b) if pin and SHEET_PIN_REFERENCE.fullmatch(pin)]
            if sheet_pins:
                sheet, name = sheet_pins[0].split('/', 1)
                other_pin = next((pin for pin in (action.pin_a, action.pin_b) if pin and pin not in sheet_pins), '')
                parent_side[(f"{prefix}/{sheet}", name)] = ('pin', other_pin) if other_pin else ('net', action.net)
                continue
            if not action.pin_b and (prefix, action.net) in planned_pins:
                child_side[(prefix, action.net)] = action.pin_a
            pin = final_pin(action.pin_a, actions, index + 1)
            other = final_pin(action.pin_b, actions, index + 1) if action.pin_b else None
            if pin is None or (action.pin_b and other is None) or any(
                    pin_touched_later(candidate, actions, index) for candidate in (action.pin_a, action.pin_b)
                    if candidate):
                continue
            expected = pin_net.get(other) if other else action.net
            seen = pin_net.get(pin)
            if seen is not None and hierarchy and not is_auto_net(seen):
                continue
            if seen is None or seen not in {expected, f'/{expected}', f'{prefix}/{expected}'}:
                problems.append(f'KiCad does not see {pin} connected to {other or action.net}')
        elif action.kind == 'disconnect_pin':
            pin = final_pin(action.pin_a, actions, index + 1)
            if pin and not pin_touched_later(action.pin_a, actions, index) and len(pin_group.get(pin, ())) > 1:
                problems.append(f'{pin} is still connected to other pins (wired elsewhere?)')
        elif action.kind == 'no_connect' and report_after is not None:
            pin = final_pin(action.pin_a, actions, index + 1)
            if pin is None:
                continue
            reference, number = pin.split('.', 1)
            for sheet in report_after['sheets']:
                for violation in sheet.get('violations', []):
                    if violation['type'] == 'pin_not_connected' and any(
                            f'Symbol {reference} Pin {number} ' in item['description']
                            for item in violation.get('items', [])):
                        problems.append(f'{pin} is still reported as not connected')
    for key, (kind, target) in parent_side.items():
        child_pin = child_side.get(key)
        if child_pin is None:
            continue
        child_net = pin_net.get(child_pin, '')
        if kind == 'pin' and target in pin_net and pin_net[target] != child_net:
            problems.append(f'KiCad does not see sheet pin {key[0].lstrip("/")}/{key[1]} joining {target} and '
                            f'{child_pin}')
        elif kind == 'net' and (not child_net or is_auto_net(child_net)):
            problems.append(f'KiCad does not see {child_pin} joined to net {target} through the sheet pin')
    original_final = {reference: final_ref(reference, actions, 0) for reference in before_components}
    deleted_before = {reference for reference, final in original_final.items() if final is None}
    if not any(action.kind in ('connect_pins', 'disconnect_pin') for action in actions):
        rename = {reference: final for reference, final in original_final.items() if final}
        keep = set(rename.values())
        if partition(before, rename, deleted_before, keep) != partition(after, {}, set(), keep):
            problems.append('the connectivity of the remaining components changed unexpectedly')
    deleted_pins = {f"{node['reference']}.{node['pin']}" for net in before['nets']
                    for node in net['connections'] if node['reference'] in deleted_before}
    lost = {net['name'] for net in before['nets'] if not is_auto_net(net['name'])
            and not {f"{node['reference']}.{node['pin']}" for node in net['connections']} & deleted_pins} \
        - {net['name'] for net in after['nets']}
    lost -= set(renames)
    # A net that now crosses a sheet pin takes the name KiCad picks for the joined net.
    lost -= {f'{child_path}/{pin_name}' for child_path, pin_name in parent_side}
    for last in sorted(set(renames.values()) - {net['name'] for net in after['nets']}):
        problems.append(f'net {last.lstrip("/")} does not exist after the rename')
    if lost:
        problems.append(f'named nets disappeared (accidental merge?): {", ".join(sorted(lost))}')
    return problems


def violation_keys(report: dict) -> dict[tuple, dict]:
    keys = {}
    for sheet in report['sheets']:
        for violation in sheet.get('violations', []):
            items = tuple(item['description'] for item in violation.get('items', []))
            keys[(violation['type'], items)] = {'type': violation['type'], 'items': list(items)}
    return keys


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def library_problems(files: dict[str, str | bytes], imports: list[dict], before: dict, after: dict, libs: Libraries,
                     cli: str) -> list[str]:
    """What a written footprint or symbol must satisfy: KiCad loads it and the part's pins all have a pad."""
    problems = []
    for file, content in files.items():
        if file.startswith(f'{FOOTPRINT_FOLDER}/') and file.endswith('.kicad_mod') and isinstance(content, str):
            reason = footprint_loads(cli, content, Path(file).stem)
            if reason:
                problems.append(f'{file}: {reason}')
        elif file == SYMBOL_FILE and isinstance(content, str):
            for item in imports:
                if item['kind'] == 'symbol':
                    name = item['lib_id'].split(':', 1)[1]
                    reason = symbol_loads(cli, content, name)
                    if reason:
                        problems.append(f'{SYMBOL_FILE}: {name}: {reason}')
    pins = {item['reference']: item['pins'] for file, text in files.items()
            if file.endswith('.kicad_sch') and isinstance(text, str) for item in describe_components(text)}
    old = {item['reference']: item['footprint'] for item in before['components']}
    for item in after['components']:
        reference, footprint = item['reference'], item['footprint']
        if not footprint or footprint == old.get(reference) or reference not in pins:
            continue
        try:
            text = footprint_file(footprint, libs.footprints, libs.project).read_text(encoding='utf-8', errors='replace')
        except (LibraryError, OSError):
            continue
        pads = set(re.findall(r'\(pad "([^"]*)"', text))
        missing = [pin for pin in pins[reference] if pin not in pads]
        if pads and missing:
            problems.append(f'{reference}: pin(s) {", ".join(missing[:6])} of its symbol have no pad in {footprint}')
    return problems


def execute(schematic: Path, actions: list[Action], cli: str, *, make_backup: bool,
            rollback_on_erc_worse: bool, parts: PartStore | None = None) -> dict:
    folder = schematic.parent
    libs = replace(libraries(cli), project=folder)
    before = read_schematic(schematic, cli)
    report_before = check_document(schematic, cli, 'erc')['report']
    sheets = load_hierarchy(schematic)
    original = schematic.read_bytes()
    built = build_edits(actions, original.decode('utf-8'), before, libs, schematic.stem, sheets,
                        {path.name for path in folder.glob('*.kicad_sch')}, parts)
    if built.errors:
        return {'applied': False, 'rolled_back': False, 'errors': built.errors}
    files = {file: data if isinstance(data, bytes) else data.encode('utf-8') for file, data in built.files.items()}
    previous = {file: (folder / file).read_bytes() if (folder / file).is_file() else None for file in files}
    stamp = f'{datetime.now():%Y%m%d%H%M%S}'
    backups: dict[str, Path] = {}
    if make_backup:
        for file, data in previous.items():
            if data is not None:
                backups[file] = (folder / file).with_name(f'{Path(file).name}.agent-backup-{stamp}')
                backups[file].write_bytes(data)

    def restore() -> None:
        for file, data in previous.items():
            if data is None:
                (folder / file).unlink(missing_ok=True)
                if (folder / file).parent != folder:
                    try:
                        (folder / file).parent.rmdir()
                    except OSError:
                        pass
            else:
                replace_atomically(folder / file, data)
        for backup in backups.values():
            backup.unlink(missing_ok=True)

    try:
        for file, data in files.items():
            (folder / file).parent.mkdir(parents=True, exist_ok=True)
            replace_atomically(folder / file, data)
        after = read_schematic(schematic, cli)
        report_after = check_document(schematic, cli, 'erc')['report']
        sheet_text = '\n'.join(text for file, text in built.files.items()
                               if file.endswith('.kicad_sch') and isinstance(text, str))
        problems = verify(before, after, actions, sheet_text, report_after)
        problems += library_problems(built.files, built.imports, before, after, libs, cli)
        if rollback_on_erc_worse and sum(erc_summary(report_after).values()) > sum(erc_summary(report_before).values()):
            problems.append('ERC reports more violations than before')
        if problems:
            raise ValueError('; '.join(problems))
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, KeyError,
            ElementTree.ParseError) as error:
        restore()
        return {'applied': False, 'rolled_back': True, 'error': str(error), 'backup': None}
    new = violation_keys(report_after).keys() - violation_keys(report_before).keys()
    root_backup = backups.get(schematic.name)
    return {
        'applied': True, 'rolled_back': False, 'backup': str(root_backup) if root_backup else None,
        'before_sha256': sha256_hex(original) if schematic.name in files else None,
        'after_sha256': sha256_hex((folder / schematic.name).read_bytes()),
        'files': [{'file': file, 'created': previous[file] is None,
                   'backup': str(backups[file]) if file in backups else None,
                   'before_sha256': sha256_hex(previous[file]) if previous[file] is not None else None,
                   'after_sha256': sha256_hex(data)} for file, data in files.items()],
        'changes': built.lines, 'imports': built.imports,
        'erc_before': erc_summary(report_before), 'erc_after': erc_summary(report_after),
        'new_violations': [violation_keys(report_after)[key] for key in sorted(new)],
    }
