"""Footprints from the KiCad libraries turned into board footprints, and flipping between board sides."""
import copy
from pathlib import Path
import re

from pcb_sexp import N, Node, Str, dump, num, parse_node, quote, unquote
from pcb_model import floats, new_uuid

LIB_PART = re.compile(r'[A-Za-z0-9_+.\-]{1,100}')
PROJECT_LIB = re.compile(r'\(lib\s*\(name "([^"]+)"\).*?\(uri "([^"]+)"\)', re.S)
NEEDS_UUID = ('fp_line', 'fp_rect', 'fp_circle', 'fp_arc', 'fp_poly', 'fp_curve', 'fp_text', 'fp_text_box', 'pad')
MIRRORED_POINTS = ('start', 'end', 'mid', 'center', 'xy', 'offset')
SIDE_SUFFIXES = ('Cu', 'Mask', 'Paste', 'SilkS', 'Fab', 'CrtYd', 'Adhes')
FLIP_DIRECTION = 'top_bottom'
HIDDEN_FIELDS = (('Datasheet', ''), ('Description', ''))


class LibraryError(ValueError):
    pass


def split_lib_id(lib_id: str) -> tuple[str, str]:
    library, _, name = lib_id.partition(':')
    if not (LIB_PART.fullmatch(library) and LIB_PART.fullmatch(name)) or '..' in library + name:
        raise LibraryError(f'{lib_id!r} is not a LIBRARY:FOOTPRINT identifier')
    return library, name


def footprint_file(lib_id: str, footprints_dir: Path, project_dir: Path | None = None) -> Path:
    library, name = split_lib_id(lib_id)
    candidates = []
    table = project_dir / 'fp-lib-table' if project_dir else None
    if table is not None and table.is_file():
        for nickname, uri in PROJECT_LIB.findall(table.read_text(encoding='utf-8', errors='replace')):
            if nickname == library and uri.startswith('${KIPRJMOD}/'):
                candidates.append((project_dir / uri[len('${KIPRJMOD}/'):], project_dir))
    candidates.append((footprints_dir / f'{library}.pretty', footprints_dir))
    for folder, root in candidates:
        path = (folder / f'{name}.kicad_mod').resolve()
        if path.is_file() and path.is_relative_to(root.resolve()):
            return path
    raise LibraryError(f'footprint {lib_id} not found in the KiCad libraries')


def swap_layer(layer: str) -> str:
    for suffix in SIDE_SUFFIXES:
        if layer == f'F.{suffix}':
            return f'B.{suffix}'
        if layer == f'B.{suffix}':
            return f'F.{suffix}'
    return layer


def flip_justify(effects: Node) -> None:
    justify = effects.first('justify')
    tokens = [str(item) for item in justify.atoms()] if justify is not None else []
    was_mirrored = 'mirror' in tokens
    tokens = [{'left': 'right', 'right': 'left'}.get(token, token) for token in tokens if token != 'mirror']
    if not was_mirrored:
        tokens.append('mirror')
    effects.remove('justify')
    if tokens:
        effects.items.append(N('justify', *tokens))


def mirror_point(node: Node, direction: str) -> None:
    values = node.atoms()
    if len(values) < 2:
        return
    index = 1 if direction == 'top_bottom' else 0
    node.items[index] = num(-float(values[index]))


def mirror_angle(node: Node, direction: str, text: bool) -> None:
    at = node.first('at')
    if at is None:
        return
    values = at.atoms()
    mirror_point(at, direction)
    angle = float(values[2]) if len(values) > 2 else 0.0
    flipped = normalized(180 - angle if text and direction == 'top_bottom' else -angle)
    at.items = [at.items[0], at.items[1], *([num(flipped)] if flipped else [])]


def flip_node(node: Node, direction: str = 'top_bottom') -> None:
    """Mirror a footprint (or a part of it) and swap its layers, as moving it to the other side of the board does."""
    if node.head == 'model':
        return
    if node.head == 'layer' and node.atoms():
        node.items = [Str(swap_layer(str(node.items[0])))] + node.items[1:]
    elif node.head == 'layers':
        node.items = [Str(swap_layer(str(item))) if isinstance(item, Str) else item for item in node.items]
    elif node.head in MIRRORED_POINTS:
        mirror_point(node, direction)
    elif node.head in ('pad', 'property', 'fp_text'):
        mirror_angle(node, direction, node.head != 'pad')
    elif node.head == 'effects':
        flip_justify(node)
    for child in node.nodes():
        if child.head != 'at':
            flip_node(child, direction)


def normalized(angle: float) -> float:
    turn = angle % 360
    return turn - 360 if turn > 180 else turn


def shift_angle(node: Node, delta: float) -> None:
    """Pads and texts keep an absolute angle, so a footprint rotation changes it too."""
    at = node.first('at')
    if at is None or not delta:
        return
    values = at.atoms()
    current = float(values[2]) if len(values) > 2 else 0.0
    angle = normalized(current + delta)
    at.items = [values[0], values[1], *([num(angle)] if angle else [])]


def at_text(at: Node, delta: float) -> str:
    """The (at x y angle) text of a pad or text with its absolute angle turned by delta."""
    values = at.atoms()
    angle = normalized((float(values[2]) if len(values) > 2 else 0.0) + delta)
    return f'(at {values[0]} {values[1]}{" " + num(angle) if angle else ""})'


def apply_rotation(root: Node, delta: float) -> None:
    for child in root.nodes():
        if child.head in ('pad', 'property', 'fp_text'):
            shift_angle(child, delta)


def transform_node(x: float, y: float, rotation: float, scale: tuple[str, str] = ('1', '1')) -> Node:
    return N('transform', N('translate', num(x), num(y)), N('rotate', num(normalized(rotation))),
             N('scale', *scale))


def hidden_field(name: str, value: str) -> Node:
    return N('property', quote(name), quote(value), N('at', '0', '0', '0'), N('layer', quote('F.Fab')),
             N('hide', 'yes'), N('uuid', quote(new_uuid())),
             N('effects', N('font', N('size', '1.27', '1.27'), N('thickness', '0.15'))))


def instantiate(mod_text: str, lib_id: str, reference: str, value: str, x: float, y: float, rotation: float,
                side: str, *, path: str = '', sheetname: str = '', sheetfile: str = '',
                pads: dict[str, dict] | None = None, locked: bool = False, description: str = '') -> str:
    """Board text of a footprint read from a library file, placed at x, y with the given stored orientation."""
    source = parse_node(mod_text)
    if source.head != 'footprint':
        raise LibraryError(f'{lib_id} is not a footprint file')
    back = side == 'back'
    front_angle = -rotation if back else rotation
    children: list = []
    seen: set[str] = set()
    for child in source.nodes():
        if child.head in ('version', 'generator', 'generator_version', 'layer', 'uuid', 'locked'):
            continue
        child = copy.deepcopy(child)
        if child.head == 'property':
            name = unquote(child.atom())
            seen.add(name)
            if name == 'Reference':
                child.items[1] = quote(reference)
            elif name == 'Value':
                child.items[1] = quote(value or unquote(str(child.items[1])))
            elif name == 'Description' and description:
                child.items[1] = quote(description)
            if child.first('uuid') is None:
                child.items.append(N('uuid', quote(new_uuid())))
        elif child.head in NEEDS_UUID and child.first('uuid') is None:
            if child.head == 'pad':
                number = unquote(child.atom())
                info = (pads or {}).get(number)
                if info and info.get('net'):
                    child.items.append(N('net', quote(info['net'])))
                    if info.get('function'):
                        child.items.append(N('pinfunction', quote(info['function'])))
                    if info.get('type'):
                        child.items.append(N('pintype', quote(info['type'])))
            child.items.append(N('uuid', quote(new_uuid())))
        children.append(child)
    properties = [index for index, child in enumerate(children) if child.head == 'property']
    at_index = (properties[-1] + 1) if properties else 0
    for name, text in HIDDEN_FIELDS:
        if name not in seen:
            children.insert(at_index, hidden_field(name, description if name == 'Description' else text))
            at_index += 1
    links = []
    if path:
        links = [N('path', quote(path))]
        if sheetname:
            links.append(N('sheetname', quote(sheetname)))
        if sheetfile:
            links.append(N('sheetfile', quote(sheetfile)))
    children[at_index:at_index] = links
    root = N('footprint', quote(lib_id), N('locked', 'yes') if locked else None, N('layer', quote('F.Cu')),
             N('uuid', quote(new_uuid())), transform_node(x, y, front_angle), *children)
    apply_rotation(root, front_angle)
    if back:
        for child in root.nodes():
            if child.head not in ('transform', 'uuid', 'path', 'sheetname', 'sheetfile', 'locked'):
                flip_node(child, FLIP_DIRECTION)
        root.first('layer').items = [quote('B.Cu')]
        root.first('transform').first('rotate').items = [num(normalized(rotation))]
    return dump(root, 1)


def flip_text(footprint_text: str) -> str:
    """Board text of an existing footprint moved to the other side, orientation kept as KiCad would negate it."""
    root = parse_node(footprint_text)
    rotation = floats(root.first('transform').first('rotate'), 1)[0] if root.first('transform') else 0.0
    for child in root.nodes():
        if child.head not in ('transform', 'uuid', 'path', 'sheetname', 'sheetfile', 'locked', 'at'):
            flip_node(child, FLIP_DIRECTION)
    transform = root.first('transform')
    if transform is not None:
        transform.first('rotate').items = [num(normalized(-rotation))]
    return dump(root, 1)
