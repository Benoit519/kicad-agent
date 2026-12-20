"""The closed catalog of board edits. Each action is checked, applied to the board text, and later proven by KiCad."""
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

from pcb_checks import Netlist
from pcb_geometry import (dist, is_routable_angle, point_rect, point_segment, segment_rect, segment_segment)
from pcb_library import (LibraryError, at_text, flip_text, footprint_file, instantiate, normalized,
                         transform_node)
from pcb_model import (Board, Footprint, Pad, read_board, read_footprint, render_arc, render_line,
                       render_rectangle, render_segment, render_text, render_via, render_zone)
from pcb_sexp import Node, dump, num, parse_node, quote, splice, unquote

MAX_ACTIONS = 40
MAX_COORDINATE = 5000.0
REFERENCE = re.compile(r'[A-Za-z]{1,4}[0-9]{1,5}')
PAD_POINT = re.compile(r'([A-Za-z]{1,4}[0-9]{1,5})\.([A-Za-z0-9]{1,6})')
XY_POINT = re.compile(r'(-?[0-9]+(?:\.[0-9]+)?),(-?[0-9]+(?:\.[0-9]+)?)')
COPPER_NAME = re.compile(r'(F|B|In[0-9]{1,2})\.Cu')
TEXT_LAYERS = ('F.SilkS', 'B.SilkS', 'F.Fab', 'B.Fab', 'Dwgs.User', 'Cmts.User')
FREE_TEXT = re.compile(r'[^"\\\x00-\x1f]{1,120}')
NET_NAME = re.compile(r'[^"\\\x00-\x1f]{1,120}')
GRID_ROW_WIDTH = 90.0
GRID_GAP = 2.0
OUTLINE_WIDTH = 0.05
SAFETY = 0.02


class PcbActionError(ValueError):
    pass


class PcbAction(BaseModel):
    model_config = ConfigDict(extra='forbid')

    kind: Literal['sync_from_schematic', 'add_footprint', 'place_footprint', 'shift_footprint',
                  'rotate_footprint', 'flip_footprint', 'lock_footprint', 'unlock_footprint',
                  'delete_footprint', 'change_footprint', 'set_outline', 'add_track', 'route', 'add_via',
                  'ripup', 'set_track_width', 'add_zone', 'fill_zones', 'add_text', 'undo_last']
    reference: str = ''
    lib_id: str = ''
    net: str = ''
    layer: str = ''
    side: str = ''
    x: str = ''
    y: str = ''
    angle: str = ''
    width: str = ''
    height: str = ''
    size: str = ''
    drill: str = ''
    text: str = ''
    points: list[str] = []


@dataclass(frozen=True)
class Rules:
    clearance: float = 0.2
    track: float = 0.2
    via: float = 0.6
    drill: float = 0.3
    edge: float = 0.3


def read_rules(project_file: Path) -> Rules:
    try:
        classes = json.loads(project_file.read_text(encoding='utf-8')).get('net_settings', {}).get('classes', [])
        default = next((item for item in classes if item.get('name') == 'Default'), {})
        return Rules(float(default.get('clearance', 0.2)), float(default.get('track_width', 0.2)),
                     float(default.get('via_diameter', 0.6)), float(default.get('via_drill', 0.3)))
    except (OSError, ValueError, TypeError):
        return Rules()


def number(value: str, name: str, low: float = -MAX_COORDINATE, high: float = MAX_COORDINATE) -> float:
    try:
        found = float(value)
    except (TypeError, ValueError):
        raise PcbActionError(f'{name} must be a number, got {value!r}')
    if not math.isfinite(found) or not low <= found <= high:
        raise PcbActionError(f'{name} must be between {low:g} and {high:g}, got {value}')
    return found


def check_reference(value: str) -> str:
    if not REFERENCE.fullmatch(value or ''):
        raise PcbActionError(f'{value!r} is not a reference such as R1 or U3')
    return value


def check_side(value: str) -> str:
    if value not in ('front', 'back'):
        raise PcbActionError(f'side must be front or back, got {value!r}')
    return value


def remove_span(text: str, start: int, end: int) -> tuple[int, int, str]:
    """Edit that deletes a node together with the whitespace in front of it."""
    while start > 0 and text[start - 1] in ' \t\r\n':
        start -= 1
    return start, end, ''


class PcbEditor:
    def __init__(self, text: str, footprints_dir: Path, project_dir: Path, rules: Rules,
                 netlist: Netlist | None = None, schematic_name: str = ''):
        self.text = text
        self.footprints_dir, self.project_dir, self.rules = footprints_dir, project_dir, rules
        self.netlist, self.schematic_name = netlist, schematic_name
        self.changes: list[str] = []
        self.expected: dict[str, dict] = {}
        self.deleted: set[str] = set()
        self.connections: list[tuple[str, str, str]] = []
        self.fill = False
        self._board: Board | None = None
        self._cursor: list[float] | None = None

    @property
    def board(self) -> Board:
        if self._board is None:
            self._board = read_board(self.text)
        return self._board

    def set_text(self, text: str) -> None:
        self.text, self._board = text, None

    def insert(self, block: str) -> None:
        root = self.board.root_end
        self.set_text(self.text[:root] + '\t' + block + '\n' + self.text[root:])

    def apply(self, action: PcbAction) -> None:
        handler = getattr(self, f'do_{action.kind}', None)
        if handler is None:
            raise PcbActionError(f'unknown action {action.kind}')
        handler(action)

    def footprint(self, reference: str, movable: bool = False) -> Footprint:
        found = self.board.footprint(check_reference(reference))
        if found is None:
            raise PcbActionError(f'footprint {reference} is not on the board')
        if movable and found.locked:
            raise PcbActionError(f'{reference} is locked; unlock_footprint it first')
        return found

    def remember(self, fp: Footprint) -> None:
        self.expected[fp.reference] = {'x': fp.x, 'y': fp.y, 'rotation': fp.rotation % 360, 'side': fp.side}

    # footprints ---------------------------------------------------------------------------------------------

    def pin_table(self, reference: str) -> dict[str, dict]:
        table: dict[str, dict] = {}
        if self.netlist is None:
            return table
        for net, nodes in self.netlist.nets.items():
            for node in nodes:
                if node['reference'] == reference:
                    table[node['pin']] = {'net': net, 'function': node['function'], 'type': node['type']}
        return table

    def library_text(self, lib_id: str) -> str:
        try:
            return footprint_file(lib_id, self.footprints_dir, self.project_dir).read_text(encoding='utf-8')
        except (LibraryError, OSError) as error:
            raise PcbActionError(str(error))

    def build_footprint(self, reference: str, lib_id: str, x: float, y: float, rotation: float, side: str,
                        value: str = '', locked: bool = False) -> str:
        comp = self.netlist.components.get(reference) if self.netlist else None
        try:
            return instantiate(
                self.library_text(lib_id), lib_id, reference, value or (comp.value if comp else ''), x, y, rotation,
                side, path=comp.path if comp else '', sheetname=comp.sheetname if comp else '',
                sheetfile=comp.sheetfile if comp else '', pads=self.pin_table(reference) if comp else None,
                locked=locked, description=comp.description if comp else '')
        except (LibraryError, ValueError) as error:
            raise PcbActionError(f'{lib_id}: {error}')

    def free_spot(self, width: float, height: float) -> tuple[float, float]:
        """Top-left corner of the next free cell in a tidy grid to the right of the board."""
        if self._cursor is None:
            board = self.board
            if board.bounds:
                self._cursor = [board.bounds[2] + 10, board.bounds[1], 0.0]
            elif board.footprints:
                self._cursor = [max(fp.box[2] for fp in board.footprints) + 10, min(fp.box[1] for fp in board.footprints), 0.0]
            else:
                self._cursor = [20.0, 20.0, 0.0]
            self._origin_x = self._cursor[0]
        cursor = self._cursor
        if cursor[0] > self._origin_x and cursor[0] + width > self._origin_x + GRID_ROW_WIDTH:
            cursor[0], cursor[1], cursor[2] = self._origin_x, cursor[1] + cursor[2] + GRID_GAP, 0.0
        spot = (cursor[0], cursor[1])
        cursor[0] += width + GRID_GAP
        cursor[2] = max(cursor[2], height)
        return spot

    def new_footprint_at_free_spot(self, reference: str, lib_id: str, value: str = '') -> tuple[str, float, float]:
        probe = self.build_footprint(reference, lib_id, 0, 0, 0, 'front', value)
        box = read_footprint(probe, 0, len(probe)).box
        left, top = self.free_spot(box[2] - box[0], box[3] - box[1])
        x, y = round(left - box[0], 3), round(top - box[1], 3)
        return self.build_footprint(reference, lib_id, x, y, 0, 'front', value), x, y

    def do_sync_from_schematic(self, action: PcbAction) -> None:
        if self.netlist is None:
            raise PcbActionError('there is no schematic next to this board to synchronise with')
        board = self.board
        added, updated, skipped, notes = [], [], [], []
        edits: list[tuple[int, int, str]] = []
        new_blocks: list[str] = []
        known = {fp.reference for fp in board.footprints}
        for reference in sorted(self.netlist.components, key=lambda ref: (re.sub(r'\d+', '', ref), int(re.sub(r'\D', '', ref) or 0))):
            comp = self.netlist.components[reference]
            fp = board.footprint(reference)
            table = self.pin_table(reference)
            if fp is None:
                if not comp.footprint:
                    skipped.append(f'{reference} has no footprint assigned in the schematic')
                    continue
                try:
                    block, x, y = self.new_footprint_at_free_spot(reference, comp.footprint, comp.value)
                except PcbActionError as error:
                    skipped.append(f'{reference}: {error}')
                    continue
                new_blocks.append(block)
                self.expected[reference] = {'x': x, 'y': y, 'rotation': 0.0, 'side': 'front'}
                added.append(reference)
                continue
            changed = self.pad_net_edits(fp, table, edits)
            if comp.value and comp.value != fp.value:
                changed = self.value_edit(fp, comp.value, edits) or changed
            if comp.footprint and comp.footprint != fp.lib_id:
                notes.append(f'{reference} uses {fp.lib_id} but the schematic says {comp.footprint}; use change_footprint to swap it')
            if comp.path and not fp.path:
                changed = self.link_edit(fp, comp, edits) or changed
            if changed:
                updated.append(reference)
        extra = sorted(known - set(self.netlist.components))
        self.set_text(splice(self.text, edits))
        for block in new_blocks:
            self.insert(block)
        if added:
            self.changes.append(f'Add {len(added)} footprint(s) from the schematic in a grid beside the board: {", ".join(added)}')
        if updated:
            self.changes.append(f'Update nets, value or link of {len(updated)} footprint(s): {", ".join(updated)}')
        for line in skipped:
            self.changes.append(f'Skipped: {line}')
        for line in notes:
            self.changes.append(f'Note: {line}')
        if extra:
            self.changes.append(f'Note: not in the schematic and left alone: {", ".join(extra)}')
        if not (added or updated or skipped or notes):
            self.changes.append('The board already matches the schematic; nothing to synchronise')

    def pad_net_edits(self, fp: Footprint, table: dict[str, dict], edits: list) -> bool:
        changed = False
        for pad_node, pad in zip(fp.node.nodes('pad'), fp.pads):
            want = table.get(pad.number)
            if want is None and not pad.net:
                continue
            wanted = {'net': want['net'] if want else None, 'pinfunction': want['function'] if want else None,
                      'pintype': want['type'] if want else None}
            before = len(edits)
            for head, value in wanted.items():
                self.child_edit(pad_node, head, value, edits)
            changed = changed or len(edits) > before
        return changed

    def child_edit(self, node: Node, head: str, value: str | None, edits: list) -> None:
        current = node.first(head)
        text = f'({head} "{quote(value)}")' if value else None
        if current is not None:
            if text is None:
                edits.append(remove_span(self.text, current.start, current.end))
            elif self.text[current.start:current.end] != text:
                edits.append((current.start, current.end, text))
        elif text is not None:
            anchor = next((node.first(name) for name in ('pinfunction', 'pintype', 'uuid') if node.first(name)), None)
            where = anchor.start if anchor is not None else node.end - 1
            edits.append((where, where, f'{text}\n\t\t\t'))

    def value_edit(self, fp: Footprint, value: str, edits: list) -> bool:
        for prop in fp.node.nodes('property'):
            atoms = prop.atoms()
            if atoms and atoms[0] == 'Value':
                found = re.compile(r'\(property "Value" "(?:[^"\\]|\\.)*"').match(self.text, prop.start)
                if found:
                    edits.append((found.start(), found.end(), f'(property "Value" "{quote(value)}"'))
                    return True
        return False

    def link_edit(self, fp: Footprint, comp, edits: list) -> bool:
        properties = list(fp.node.nodes('property'))
        if not properties:
            return False
        last = properties[-1]
        edits.append((last.end, last.end,
                      f'\n\t\t(path "{quote(comp.path)}")\n\t\t(sheetname "{quote(comp.sheetname)}")\n\t\t(sheetfile "{quote(comp.sheetfile)}")'))
        return True

    def do_add_footprint(self, action: PcbAction) -> None:
        reference = check_reference(action.reference)
        if self.board.footprint(reference) is not None:
            raise PcbActionError(f'{reference} is already on the board')
        x, y = number(action.x, 'x'), number(action.y, 'y')
        rotation = number(action.angle or '0', 'angle', -360, 360)
        side = check_side(action.side or 'front')
        if action.text and not FREE_TEXT.fullmatch(action.text):
            raise PcbActionError('the value contains forbidden characters')
        self.insert(self.build_footprint(reference, action.lib_id, x, y, rotation, side, action.text))
        placed = self.footprint(reference)
        self.remember(placed)
        linked = ' (linked to the schematic symbol)' if self.netlist and reference in self.netlist.components else ''
        self.changes.append(f'Add {reference} ({action.lib_id}) at ({num(x)}, {num(y)}), turned {num(placed.rotation)}, '
                            f'{side} side{linked}')
        if linked and not self.netlist.components[reference].footprint:
            self.changes.append(f'Note: the schematic symbol {reference} has no footprint field; assign it there too so the two stay in step')

    def retarget(self, fp: Footprint, x: float, y: float, rotation: float) -> str:
        """Board text with the footprint moved; pads and texts keep their absolute angle in step."""
        node = fp.node
        transform = node.first('transform')
        if transform is not None:
            scale = tuple(transform.first('scale').atoms()) if transform.first('scale') is not None else ('1', '1')
            edits = [(transform.start, transform.end, dump(transform_node(x, y, rotation, scale), 2))]
        else:
            at = node.first('at')
            edits = [(at.start, at.end, f'(at {num(x)} {num(y)}{" " + num(normalized(rotation)) if normalized(rotation) else ""})')]
        delta = normalized(rotation) - normalized(fp.rotation)
        if delta % 360:
            for child in node.nodes():
                if child.head in ('pad', 'property', 'fp_text') and child.first('at') is not None:
                    edits.append((child.first('at').start, child.first('at').end, at_text(child.first('at'), delta)))
        return splice(self.text, edits)

    def do_place_footprint(self, action: PcbAction) -> None:
        fp = self.footprint(action.reference, True)
        x, y = number(action.x, 'x'), number(action.y, 'y')
        rotation = number(action.angle, 'angle', -360, 360) if action.angle else fp.rotation
        self.move_to(fp, x, y, rotation, action.side or fp.side)
        self.changes.append(f'Place {fp.reference} at ({num(x)}, {num(y)}), turned {num(normalized(rotation))}'
                            + (f', now on the {action.side} side' if action.side and action.side != fp.side else ''))

    def move_to(self, fp: Footprint, x: float, y: float, rotation: float, side: str) -> None:
        """Move to x, y with the stored orientation `rotation` on the given side."""
        check_side(side)
        flipping = side != fp.side
        self.set_text(self.retarget(fp, x, y, -rotation if flipping else rotation))
        if flipping:
            self.flip_in_place(self.footprint(fp.reference))
        self.remember(self.footprint(fp.reference))

    def flip_in_place(self, fp: Footprint) -> None:
        self.set_text(self.text[:fp.start] + flip_text(self.text[fp.start:fp.end]) + self.text[fp.end:])

    def do_shift_footprint(self, action: PcbAction) -> None:
        fp = self.footprint(action.reference, True)
        dx, dy = number(action.x, 'dx'), number(action.y, 'dy')
        self.move_to(fp, round(fp.x + dx, 6), round(fp.y + dy, 6), fp.rotation, fp.side)
        self.changes.append(f'Shift {fp.reference} by ({num(dx)}, {num(dy)}) to ({num(fp.x + dx)}, {num(fp.y + dy)})')

    def do_rotate_footprint(self, action: PcbAction) -> None:
        fp = self.footprint(action.reference, True)
        angle = number(action.angle, 'angle', -360, 360)
        self.move_to(fp, fp.x, fp.y, fp.rotation + angle, fp.side)
        self.changes.append(f'Rotate {fp.reference} by {num(angle)} degrees counter-clockwise (now {num(normalized(fp.rotation + angle))})')

    def do_flip_footprint(self, action: PcbAction) -> None:
        fp = self.footprint(action.reference, True)
        self.flip_in_place(fp)
        self.remember(self.footprint(fp.reference))
        self.changes.append(f'Flip {fp.reference} to the {"back" if fp.side == "front" else "front"} side')

    def do_lock_footprint(self, action: PcbAction) -> None:
        fp = self.footprint(action.reference)
        if not fp.locked:
            first = next(fp.node.nodes())
            self.set_text(self.text[:first.start] + '(locked yes)\n\t\t' + self.text[first.start:])
        self.changes.append(f'Lock {fp.reference}')

    def do_unlock_footprint(self, action: PcbAction) -> None:
        fp = self.footprint(action.reference)
        locked = fp.node.first('locked')
        if locked is not None:
            self.set_text(splice(self.text, [remove_span(self.text, locked.start, locked.end)]))
        self.changes.append(f'Unlock {fp.reference}')

    def do_delete_footprint(self, action: PcbAction) -> None:
        fp = self.footprint(action.reference, True)
        self.set_text(splice(self.text, [remove_span(self.text, fp.start, fp.end)]))
        self.expected.pop(fp.reference, None)
        self.deleted.add(fp.reference)
        self.changes.append(f'Delete footprint {fp.reference}')

    def do_change_footprint(self, action: PcbAction) -> None:
        fp = self.footprint(action.reference, True)
        mod = self.library_text(action.lib_id)
        old_nets = {pad.number: {'net': pad.net, 'function': child_text(node, 'pinfunction'),
                                 'type': child_text(node, 'pintype')}
                    for node, pad in zip(fp.node.nodes('pad'), fp.pads) if pad.net}
        comp = self.netlist.components.get(fp.reference) if self.netlist else None
        try:
            block = instantiate(mod, action.lib_id, fp.reference, fp.value, fp.x, fp.y, fp.rotation, fp.side,
                                path=fp.path or (comp.path if comp else ''), sheetname=comp.sheetname if comp else '',
                                sheetfile=comp.sheetfile if comp else '', pads=old_nets, locked=fp.locked)
        except (LibraryError, ValueError) as error:
            raise PcbActionError(f'{action.lib_id}: {error}')
        self.set_text(self.text[:fp.start] + block + self.text[fp.end:])
        new = self.footprint(fp.reference)
        lost = sorted(set(old_nets) - {pad.number for pad in new.pads})
        self.remember(new)
        self.changes.append(f'Change {fp.reference} from {fp.lib_id} to {action.lib_id}, same place and nets'
                            + (f'; pads {", ".join(lost)} do not exist in the new footprint, their nets were dropped' if lost else ''))
        if comp and comp.footprint != action.lib_id:
            self.changes.append(f'Note: the schematic assigns {comp.footprint or "no footprint"} to {fp.reference}; '
                                'change it there too or the board and schematic will disagree')

    # outline and text ------------------------------------------------------------------------------------

    def do_set_outline(self, action: PcbAction) -> None:
        x, y = number(action.x, 'x'), number(action.y, 'y')
        width, height = number(action.width, 'width', 1, MAX_COORDINATE), number(action.height, 'height', 1, MAX_COORDINATE)
        radius = number(action.size or '0', 'radius', 0, min(width, height) / 2)
        edits = [remove_span(self.text, start, end) for _, start, end in self.board.edges]
        self.set_text(splice(self.text, edits))
        if not radius:
            self.insert(render_rectangle(x, y, x + width, y + height, 'Edge.Cuts', OUTLINE_WIDTH))
        else:
            x2, y2, r, k = x + width, y + height, radius, radius * (1 - math.sqrt(0.5))
            for line in ((x + r, y, x2 - r, y), (x2, y + r, x2, y2 - r), (x2 - r, y2, x + r, y2), (x, y2 - r, x, y + r)):
                self.insert(render_line(*line, 'Edge.Cuts', OUTLINE_WIDTH))
            for start, mid, end in (((x2 - r, y), (x2 - k, y + k), (x2, y + r)),
                                    ((x2, y2 - r), (x2 - k, y2 - k), (x2 - r, y2)),
                                    ((x + r, y2), (x + k, y2 - k), (x, y2 - r)),
                                    ((x, y + r), (x + k, y + k), (x + r, y))):
                self.insert(render_arc(start, mid, end, 'Edge.Cuts', OUTLINE_WIDTH))
        self.changes.append(f'Set the board outline to a {num(width)} x {num(height)} mm rectangle at ({num(x)}, {num(y)})'
                            + (f' with {num(radius)} mm rounded corners' if radius else ''))

    def do_add_text(self, action: PcbAction) -> None:
        if not FREE_TEXT.fullmatch(action.text or ''):
            raise PcbActionError('the text is empty or contains forbidden characters')
        layer = action.layer or 'F.SilkS'
        if layer not in TEXT_LAYERS:
            raise PcbActionError(f'text layer must be one of {", ".join(TEXT_LAYERS)}')
        x, y = number(action.x, 'x'), number(action.y, 'y')
        size = number(action.size or '1', 'size', 0.3, 20)
        self.insert(render_text(action.text, x, y, layer, size))
        self.changes.append(f'Add the text "{action.text}" on {layer} at ({num(x)}, {num(y)})')

    # copper -------------------------------------------------------------------------------------------------

    def known_nets(self) -> set[str]:
        found = {pad.net for fp in self.board.footprints for pad in fp.pads if pad.net}
        found |= {item.net for item in (*self.board.segments, *self.board.vias, *self.board.zones) if item.net}
        if self.netlist:
            found |= set(self.netlist.nets)
        return found

    def check_net(self, net: str) -> str:
        if not NET_NAME.fullmatch(net or ''):
            raise PcbActionError('a net name is required')
        if net not in self.known_nets():
            near = [name for name in sorted(self.known_nets()) if net.lower() in name.lower()][:4]
            raise PcbActionError(f'unknown net {net!r}' + (f'; did you mean {", ".join(near)}?' if near else ''))
        return net

    def check_layer(self, layer: str) -> str:
        layer = layer or 'F.Cu'
        if not COPPER_NAME.fullmatch(layer) or layer not in self.board.copper_layers:
            raise PcbActionError(f'copper layer must be one of {", ".join(self.board.copper_layers)}, got {layer!r}')
        return layer

    def resolve_point(self, token: str, layer: str | None = None) -> tuple[tuple[float, float], Pad | None, str]:
        """A point given as REF.PAD or X,Y: its position, the pad it is, and the pad's net."""
        found = PAD_POINT.fullmatch(token)
        if found:
            fp = self.footprint(found.group(1))
            pad = fp.pad(found.group(2))
            if pad is None:
                raise PcbActionError(f'{token}: {fp.reference} has no pad {found.group(2)}')
            if layer and layer not in pad.copper(self.board.copper_layers):
                raise PcbActionError(f'{token} is a pad on {", ".join(pad.copper(self.board.copper_layers)) or "no copper layer"}, '
                                     f'not on {layer}; use a via or the other layer')
            return (pad.x, pad.y), pad, pad.net
        found = XY_POINT.fullmatch(token)
        if found:
            return (number(found.group(1), 'x'), number(found.group(2), 'y')), None, ''
        raise PcbActionError(f'{token!r} is not a point; use REF.PAD or X,Y')

    def clearance_problems(self, a: tuple[float, float], b: tuple[float, float], width: float, layer: str,
                           net: str, ignore: set[str] | None = None) -> list[str]:
        board, need = self.board, self.rules.clearance + SAFETY
        problems: list[str] = []
        if board.bounds:
            margin = self.rules.edge + width / 2
            low_x, low_y, high_x, high_y = board.bounds[0] + margin, board.bounds[1] + margin, board.bounds[2] - margin, board.bounds[3] - margin
            if any(not (low_x <= px <= high_x and low_y <= py <= high_y) for px, py in (a, b)):
                problems.append(f'({num(a[0])}, {num(a[1])})-({num(b[0])}, {num(b[1])}) leaves the board outline or comes closer than {self.rules.edge:g} mm to its edge')
        for fp in board.footprints:
            for pad in fp.pads:
                copper = pad.copper(board.copper_layers)
                if (net and pad.net == net) or layer not in copper:
                    continue
                gap = segment_rect(a, b, (pad.x, pad.y), pad.width, pad.height, 0) - width / 2
                if gap < need:
                    problems.append(f'it passes {gap:.2f} mm from pad {fp.reference}.{pad.number} ({pad.net or "no net"}), {need:.2f} needed')
        for seg in board.segments:
            if seg.layer == layer and not (net and seg.net == net):
                gap = segment_segment(a, b, (seg.x1, seg.y1), (seg.x2, seg.y2)) - width / 2 - seg.width / 2
                if gap < need:
                    problems.append(f'it passes {max(gap, 0):.2f} mm from a track of net {seg.net or "no net"}, {need:.2f} needed')
        for via in board.vias:
            if not (net and via.net == net):
                gap = point_segment((via.x, via.y), a, b) - via.size / 2 - width / 2
                if gap < need:
                    problems.append(f'it passes {max(gap, 0):.2f} mm from a via of net {via.net or "no net"}, {need:.2f} needed')
        return problems

    def add_segments(self, points: list[tuple[float, float]], width: float, layer: str, net: str) -> int:
        count = 0
        for a, b in zip(points, points[1:]):
            if dist(a, b) < 1e-4:
                continue
            self.insert(render_segment(a[0], a[1], b[0], b[1], width, layer, net))
            count += 1
        return count

    def track_width(self, text: str) -> float:
        return number(text, 'width', 0.05, 10) if text else self.rules.track

    def do_add_track(self, action: PcbAction) -> None:
        net, layer, width = self.check_net(action.net), self.check_layer(action.layer), self.track_width(action.width)
        if len(action.points) < 2:
            raise PcbActionError('a track needs at least two points')
        resolved = [self.resolve_point(token, layer) for token in action.points]
        points = [item[0] for item in resolved]
        for token, (_, pad, pad_net) in zip(action.points, resolved):
            if pad is not None and pad_net != net:
                raise PcbActionError(f'{token} is on net {pad_net or "(none)"}, not {net}')
        problems = []
        for a, b in zip(points, points[1:]):
            if dist(a, b) >= 1e-4 and not is_routable_angle(a, b):
                problems.append(f'segment ({num(a[0])}, {num(a[1])})-({num(b[0])}, {num(b[1])}) is not horizontal, vertical or at 45 degrees')
            else:
                problems += self.clearance_problems(a, b, width, layer, net)
        if problems:
            raise PcbActionError('track refused: ' + '; '.join(dict.fromkeys(problems)))
        count = self.add_segments(points, width, layer, net)
        pads = [token for token, (_, pad, _) in zip(action.points, resolved) if pad is not None]
        if len(pads) >= 2:
            self.connections.append((pads[0], pads[-1], net))
        self.changes.append(f'Add a {num(width)} mm track of {net} on {layer}: {" -> ".join(action.points)} ({count} segment(s))')

    def route_candidates(self, a: tuple[float, float], b: tuple[float, float]) -> list[list[tuple[float, float]]]:
        dx, dy = b[0] - a[0], b[1] - a[1]
        ax, ay = abs(dx), abs(dy)
        sx, sy = (1 if dx >= 0 else -1), (1 if dy >= 0 else -1)
        candidates = []
        if is_routable_angle(a, b):
            candidates.append([a, b])
        else:
            short = min(ax, ay)
            if ax > ay:
                diagonal_first = (a[0] + sx * short, a[1] + dy)
                straight_first = (b[0] - sx * short, a[1])
            else:
                diagonal_first = (a[0] + dx, a[1] + sy * short)
                straight_first = (a[0], b[1] - sy * short)
            candidates += [[a, diagonal_first, b], [a, straight_first, b], [a, (b[0], a[1]), b], [a, (a[0], b[1]), b]]
        return candidates

    def do_route(self, action: PcbAction) -> None:
        if len(action.points) != 2:
            raise PcbActionError('route takes exactly two points')
        layer, width = self.check_layer(action.layer), self.track_width(action.width)
        (a, pad_a, net_a), (b, pad_b, net_b) = (self.resolve_point(token, layer) for token in action.points)
        net = action.net or net_a or net_b
        if not net:
            raise PcbActionError('neither end is a pad with a net; use add_track with a net name')
        self.check_net(net)
        for token, pad, pad_net in ((action.points[0], pad_a, net_a), (action.points[1], pad_b, net_b)):
            if pad is not None and pad_net != net:
                raise PcbActionError(f'{token} is on net {pad_net or "(none)"}, not {net}')
        if dist(a, b) < 1e-4:
            raise PcbActionError('both ends are the same point')
        best: list[str] = []
        for path in self.route_candidates(a, b):
            problems = [problem for p, q in zip(path, path[1:]) for problem in self.clearance_problems(p, q, width, layer, net)]
            if not problems:
                self.add_segments(path, width, layer, net)
                if pad_a is not None and pad_b is not None:
                    self.connections.append((action.points[0], action.points[1], net))
                self.changes.append(f'Route {net} on {layer} ({num(width)} mm) from {action.points[0]} to {action.points[1]} '
                                    f'with {len(path) - 1} segment(s)')
                return
            best = best or problems
        raise PcbActionError(f'no clean route from {action.points[0]} to {action.points[1]} on {layer}: {"; ".join(dict.fromkeys(best))}. '
                             'Try another layer with a via, or give the points yourself with add_track')

    def do_add_via(self, action: PcbAction) -> None:
        net = self.check_net(action.net)
        x, y = number(action.x, 'x'), number(action.y, 'y')
        size = number(action.size, 'via diameter', 0.3, 5) if action.size else self.rules.via
        drill = number(action.drill, 'via drill', 0.1, 4) if action.drill else min(self.rules.drill, size - 0.2)
        if drill >= size - 0.1:
            raise PcbActionError('the via drill must be smaller than its diameter by at least 0.1 mm')
        board, need = self.board, self.rules.clearance + SAFETY
        problems = []
        if board.bounds and not (board.bounds[0] + self.rules.edge + size / 2 <= x <= board.bounds[2] - self.rules.edge - size / 2
                                 and board.bounds[1] + self.rules.edge + size / 2 <= y <= board.bounds[3] - self.rules.edge - size / 2):
            problems.append('it is outside the board outline or too close to its edge')
        for fp in board.footprints:
            for pad in fp.pads:
                if pad.net != net or not net:
                    gap = point_rect((x, y), (pad.x, pad.y), pad.width, pad.height, 0) - size / 2
                    if gap < need:
                        problems.append(f'{max(gap, 0):.2f} mm from pad {fp.reference}.{pad.number} ({pad.net or "no net"})')
        for seg in board.segments:
            if seg.net != net or not net:
                gap = point_segment((x, y), (seg.x1, seg.y1), (seg.x2, seg.y2)) - size / 2 - seg.width / 2
                if gap < need:
                    problems.append(f'{max(gap, 0):.2f} mm from a track of net {seg.net or "no net"} on {seg.layer}')
        for via in board.vias:
            if via.net != net or not net:
                if dist((x, y), (via.x, via.y)) - size / 2 - via.size / 2 < need:
                    problems.append(f'too close to a via of net {via.net or "no net"}')
        if problems:
            raise PcbActionError(f'via refused: {"; ".join(dict.fromkeys(problems))} ({need:.2f} mm clearance needed)')
        layers = (board.copper_layers[0], board.copper_layers[-1])
        self.insert(render_via(x, y, size, drill, layers, net))
        self.changes.append(f'Add a via of {net} at ({num(x)}, {num(y)}), {num(size)} mm / drill {num(drill)} mm, {layers[0]} to {layers[1]}')

    def do_ripup(self, action: PcbAction) -> None:
        net = self.check_net(action.net)
        layer = self.check_layer(action.layer) if action.layer else ''
        board = self.board
        spans = [(s.start, s.end) for s in board.segments if s.net == net and (not layer or s.layer == layer)]
        spans += [(v.start, v.end) for v in board.vias if v.net == net and not layer]
        if not spans:
            raise PcbActionError(f'there are no tracks or vias of {net}' + (f' on {layer}' if layer else ''))
        self.set_text(splice(self.text, [remove_span(self.text, start, end) for start, end in spans]))
        self.changes.append(f'Remove {len(spans)} track/via item(s) of {net}' + (f' on {layer}' if layer else ''))

    def do_set_track_width(self, action: PcbAction) -> None:
        net = self.check_net(action.net)
        width = number(action.width, 'width', 0.05, 10)
        edits, count = [], 0
        for seg in self.board.segments:
            if seg.net == net and abs(seg.width - width) > 1e-6:
                node = parse_node(self.text, seg.start, seg.end)
                edits.append((node.first('width').start, node.first('width').end, f'(width {num(width)})'))
                count += 1
        if not count:
            raise PcbActionError(f'no track of {net} has a different width')
        self.set_text(splice(self.text, edits))
        self.changes.append(f'Set the width of {count} track segment(s) of {net} to {num(width)} mm')

    def do_add_zone(self, action: PcbAction) -> None:
        net, layer = self.check_net(action.net), self.check_layer(action.layer)
        board = self.board
        if action.x:
            x, y = number(action.x, 'x'), number(action.y, 'y')
            width, height = number(action.width, 'width', 1, MAX_COORDINATE), number(action.height, 'height', 1, MAX_COORDINATE)
            rect = (x, y, x + width, y + height)
        elif board.bounds:
            inset = self.rules.edge
            rect = (board.bounds[0] + inset, board.bounds[1] + inset, board.bounds[2] - inset, board.bounds[3] - inset)
        else:
            raise PcbActionError('there is no board outline yet; give the zone X Y WIDTH HEIGHT or set_outline first')
        points = [(rect[0], rect[1]), (rect[2], rect[1]), (rect[2], rect[3]), (rect[0], rect[3])]
        self.insert(render_zone(net, layer, points, self.rules.clearance, max(self.rules.track, 0.25)))
        self.changes.append(f'Add a {net} copper zone on {layer} covering ({num(rect[0])}, {num(rect[1])}) to ({num(rect[2])}, {num(rect[3])})')
        self.fill = True

    def do_fill_zones(self, action: PcbAction) -> None:
        if not self.board.zones:
            raise PcbActionError('the board has no copper zone to fill')
        self.fill = True
        self.changes.append('Fill all copper zones')

    def do_undo_last(self, action: PcbAction) -> None:
        raise PcbActionError('undo cannot be combined with other commands')


def child_text(node: Node, head: str) -> str:
    child = node.first(head)
    return unquote(child.atom()) if child is not None else ''


@dataclass
class PcbBuilt:
    text: str
    changes: list[str]
    expected: dict[str, dict]
    deleted: set[str]
    connections: list[tuple[str, str, str]]
    fill: bool
    errors: list[str]


def build_pcb(actions: list[PcbAction], text: str, footprints_dir: Path, project_dir: Path, rules: Rules,
              netlist: Netlist | None, schematic_name: str = '') -> PcbBuilt:
    editor = PcbEditor(text, footprints_dir, project_dir, rules, netlist, schematic_name)
    errors: list[str] = []
    if len(actions) > MAX_ACTIONS:
        errors.append(f'too many commands ({len(actions)}); at most {MAX_ACTIONS}')
    else:
        for number_, action in enumerate(actions, start=1):
            try:
                editor.apply(action)
            except (PcbActionError, ValueError, KeyError, IndexError) as error:
                errors.append(f'command {number_} ({action.kind}): {error}')
                break
    return PcbBuilt(editor.text, editor.changes, editor.expected, editor.deleted, editor.connections, editor.fill, errors)
