"""Reading a KiCad 11 board file and the geometry the editor needs; nothing here writes to disk."""
from dataclasses import dataclass, field
import math
import re
from uuid import uuid4

from pcb_sexp import Node, Str, N, dump, num, parse_node, quote, top_blocks, unquote

COPPER = re.compile(r'(F|B|In\d+)\.Cu')
DEFAULT_COPPER = ['F.Cu', 'B.Cu']
POINT_NODES = ('start', 'end', 'mid', 'center')
COURTYARD = ('F.CrtYd', 'B.CrtYd')
FOOTPRINT_GRAPHICS = ('fp_rect', 'fp_line', 'fp_circle', 'fp_arc', 'fp_poly')
EDGE_LAYER = 'Edge.Cuts'
COURTYARD_MARGIN = 0.25


def rotate(x: float, y: float, degrees: float) -> tuple[float, float]:
    """Offset of a footprint-local point on screen (y grows downwards, positive angles turn counter-clockwise)."""
    turn = degrees % 360
    if turn == 0:
        return x, y
    if turn == 90:
        return y, -x
    if turn == 180:
        return -x, -y
    if turn == 270:
        return -y, x
    radians = math.radians(turn)
    return (round(x * math.cos(radians) + y * math.sin(radians), 6),
            round(-x * math.sin(radians) + y * math.cos(radians), 6))


def floats(node: Node | None, count: int = 2) -> list[float]:
    if node is None:
        return [0.0] * count
    values = [float(value) for value in node.atoms()[:count]]
    return values + [0.0] * (count - len(values))


def new_uuid() -> str:
    return str(uuid4())


@dataclass
class Pad:
    number: str
    kind: str
    shape: str
    x: float
    y: float
    angle: float
    width: float
    height: float
    layers: list[str]
    net: str
    start: int
    end: int

    def copper(self, board_layers: list[str]) -> list[str]:
        if '*.Cu' in self.layers:
            return list(board_layers)
        return [layer for layer in self.layers if COPPER.fullmatch(layer)]

    @property
    def radius(self) -> float:
        return max(self.width, self.height) / 2


@dataclass
class Footprint:
    reference: str
    value: str
    lib_id: str
    x: float
    y: float
    rotation: float
    side: str
    locked: bool
    uuid: str
    path: str
    pads: list[Pad]
    box: tuple[float, float, float, float]
    start: int
    end: int
    node: Node = field(repr=False, default_factory=Node)

    @property
    def size(self) -> tuple[float, float]:
        return round(self.box[2] - self.box[0], 3), round(self.box[3] - self.box[1], 3)

    def pad(self, number: str) -> Pad | None:
        return next((pad for pad in self.pads if pad.number == number), None)


@dataclass
class Segment:
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    layer: str
    net: str
    start: int
    end: int


@dataclass
class Via:
    x: float
    y: float
    size: float
    drill: float
    layers: list[str]
    net: str
    start: int
    end: int


@dataclass
class Zone:
    net: str
    layers: list[str]
    points: list[tuple[float, float]]
    filled: bool
    start: int
    end: int


@dataclass
class Board:
    text: str
    footprints: list[Footprint]
    segments: list[Segment]
    vias: list[Via]
    zones: list[Zone]
    edges: list[tuple[str, int, int]]
    bounds: tuple[float, float, float, float] | None
    copper_layers: list[str]
    root_end: int

    def footprint(self, reference: str) -> Footprint | None:
        return next((item for item in self.footprints if item.reference == reference), None)

    def nets(self) -> dict[str, list[tuple[str, str]]]:
        """Net name to the (reference, pad) pairs that carry it."""
        found: dict[str, list[tuple[str, str]]] = {}
        for item in self.footprints:
            for pad in item.pads:
                if pad.net:
                    found.setdefault(pad.net, []).append((item.reference, pad.number))
        return found


def read_text_property(node: Node, name: str) -> str:
    for prop in node.nodes('property'):
        atoms = prop.atoms()
        if atoms and atoms[0] == name and len(atoms) > 1:
            return unquote(str(atoms[1]))
    return ''


def read_reference(node: Node) -> str:
    found = read_text_property(node, 'Reference')
    if found:
        return found
    for text in node.nodes('fp_text'):
        atoms = text.atoms()
        if len(atoms) > 1 and atoms[0] == 'reference':
            return unquote(str(atoms[1]))
    return ''


def read_value(node: Node) -> str:
    found = read_text_property(node, 'Value')
    if found:
        return found
    for text in node.nodes('fp_text'):
        atoms = text.atoms()
        if len(atoms) > 1 and atoms[0] == 'value':
            return unquote(str(atoms[1]))
    return ''


def placement(node: Node) -> tuple[float, float, float]:
    """x, y and rotation of a footprint, from the KiCad 11 transform or the older (at x y angle)."""
    transform = node.first('transform')
    if transform is not None:
        x, y = floats(transform.first('translate'))
        return x, y, floats(transform.first('rotate'), 1)[0]
    x, y, angle = floats(node.first('at'), 3)
    return x, y, angle


def layer_of(node: Node) -> str:
    return node.first('layer').atom() if node.first('layer') is not None else ''


def local_points(node: Node) -> list[tuple[float, float]]:
    points = []
    for head in POINT_NODES:
        child = node.first(head)
        if child is not None:
            points.append(tuple(floats(child)))
    if node.head == 'fp_circle' and node.first('center') and node.first('end'):
        (cx, cy), (ex, ey) = floats(node.first('center')), floats(node.first('end'))
        radius = math.hypot(ex - cx, ey - cy)
        points += [(cx - radius, cy - radius), (cx + radius, cy + radius)]
    pts = node.first('pts')
    if pts is not None:
        points += [tuple(floats(point)) for point in pts.nodes('xy')]
    return points


def pad_size(pad_node: Node, angle: float) -> tuple[float, float]:
    width, height = floats(pad_node.first('size'))
    turn = angle % 180
    if turn == 90:
        return height, width
    if turn == 0:
        return width, height
    radians = math.radians(turn)
    return (abs(width * math.cos(radians)) + abs(height * math.sin(radians)),
            abs(width * math.sin(radians)) + abs(height * math.cos(radians)))


def read_footprint(text: str, start: int, end: int) -> Footprint:
    node = parse_node(text, start, end)
    x, y, rotation = placement(node)
    pads = []
    for pad_node in node.nodes('pad'):
        atoms = pad_node.atoms()
        at = floats(pad_node.first('at'), 3)
        offset = rotate(at[0], at[1], rotation)
        width, height = pad_size(pad_node, at[2])
        layers = [str(item) for item in pad_node.first('layers').atoms()] if pad_node.first('layers') else []
        net = unquote(pad_node.first('net').atom()) if pad_node.first('net') is not None else ''
        pads.append(Pad(str(atoms[0]) if atoms else '', str(atoms[1]) if len(atoms) > 1 else '',
                        str(atoms[2]) if len(atoms) > 2 else '', round(x + offset[0], 6), round(y + offset[1], 6),
                        at[2], round(width, 6), round(height, 6), layers, net, pad_node.start, pad_node.end))
    points = []
    for child in node.nodes():
        if child.head in FOOTPRINT_GRAPHICS and layer_of(child) in COURTYARD:
            points += local_points(child)
    if not points:
        for pad_node in node.nodes('pad'):
            at = floats(pad_node.first('at'), 3)
            width, height = pad_size(pad_node, at[2] - rotation)
            points += [(at[0] - width / 2 - COURTYARD_MARGIN, at[1] - height / 2 - COURTYARD_MARGIN),
                       (at[0] + width / 2 + COURTYARD_MARGIN, at[1] + height / 2 + COURTYARD_MARGIN)]
    if points:
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        corners = [(a, b) for a in (min(xs), max(xs)) for b in (min(ys), max(ys))]
        spots = [rotate(a, b, rotation) for a, b in corners]
        box = (round(x + min(s[0] for s in spots), 6), round(y + min(s[1] for s in spots), 6),
               round(x + max(s[0] for s in spots), 6), round(y + max(s[1] for s in spots), 6))
    else:
        box = (x, y, x, y)
    locked_node = node.first('locked')
    locked = (locked_node is not None and locked_node.atom(0) != 'no') or 'locked' in node.atoms()
    return Footprint(
        read_reference(node), read_value(node), unquote(node.atom()), x, y, rotation,
        'back' if layer_of(node).startswith('B.') else 'front', locked,
        unquote(node.first('uuid').atom()) if node.first('uuid') is not None else '',
        unquote(node.first('path').atom()) if node.first('path') is not None else '',
        pads, box, start, end, node)


def read_segment(text: str, start: int, end: int) -> Segment:
    node = parse_node(text, start, end)
    (x1, y1), (x2, y2) = floats(node.first('start')), floats(node.first('end'))
    return Segment(x1, y1, x2, y2, floats(node.first('width'), 1)[0], layer_of(node),
                   unquote(node.first('net').atom()) if node.first('net') is not None else '', start, end)


def read_via(text: str, start: int, end: int) -> Via:
    node = parse_node(text, start, end)
    x, y = floats(node.first('at'))
    layers = [str(item) for item in node.first('layers').atoms()] if node.first('layers') else []
    return Via(x, y, floats(node.first('size'), 1)[0], floats(node.first('drill'), 1)[0], layers,
               unquote(node.first('net').atom()) if node.first('net') is not None else '', start, end)


ZONE_NET = re.compile(r'\(net "((?:[^"\\]|\\.)*)"\)')
ZONE_LAYER = re.compile(r'\(layers? ((?:"[^"]+"\s*)+)\)')
ZONE_XY = re.compile(r'\(xy ([^\s)]+) ([^\s)]+)\)')


def read_zone(text: str, start: int, end: int) -> Zone:
    block = text[start:end]
    polygon = block.find('(polygon')
    filled = block.find('(filled_polygon')
    header = block[:filled] if filled >= 0 else block
    net = ZONE_NET.search(header)
    layers = ZONE_LAYER.search(header)
    outline = header[polygon:] if polygon >= 0 else ''
    return Zone(unquote(net.group(1)) if net else '', re.findall(r'"([^"]+)"', layers.group(1)) if layers else [],
                [(float(a), float(b)) for a, b in ZONE_XY.findall(outline)], filled >= 0, start, end)


def read_board(text: str) -> Board:
    footprints, segments, vias, zones, edges = [], [], [], [], []
    points: list[tuple[float, float]] = []
    copper = list(DEFAULT_COPPER)
    blocks = top_blocks(text)
    for head, start, end in blocks:
        if head == 'footprint':
            footprints.append(read_footprint(text, start, end))
        elif head == 'segment':
            segments.append(read_segment(text, start, end))
        elif head == 'via':
            vias.append(read_via(text, start, end))
        elif head == 'zone':
            zones.append(read_zone(text, start, end))
        elif head == 'layers':
            found = [entry.atom(0) for entry in parse_node(text, start, end).nodes()
                     if COPPER.fullmatch(entry.atom(0))]
            copper = found or copper
        elif head.startswith('gr_'):
            node = parse_node(text, start, end)
            if layer_of(node) == EDGE_LAYER:
                edges.append((head, start, end))
                points += local_points(node)
    bounds = None
    if points:
        bounds = (min(p[0] for p in points), min(p[1] for p in points),
                  max(p[0] for p in points), max(p[1] for p in points))
    return Board(text, footprints, segments, vias, zones, edges, bounds, copper, text.rstrip().rfind(')'))


def render_segment(x1: float, y1: float, x2: float, y2: float, width: float, layer: str, net: str) -> str:
    return dump(N('segment', N('start', num(x1), num(y1)), N('end', num(x2), num(y2)), N('width', num(width)),
                  N('layer', quote(layer)), N('net', quote(net)) if net else None,
                  N('uuid', quote(new_uuid()))), 1)


def render_via(x: float, y: float, size: float, drill: float, layers: tuple[str, str], net: str) -> str:
    return dump(N('via', N('at', num(x), num(y)), N('size', num(size)), N('drill', num(drill)),
                  N('layers', *[quote(layer) for layer in layers]), N('net', quote(net)) if net else None,
                  N('uuid', quote(new_uuid()))), 1)


def render_rectangle(x1: float, y1: float, x2: float, y2: float, layer: str, width: float) -> str:
    return dump(N('gr_rect', N('start', num(x1), num(y1)), N('end', num(x2), num(y2)),
                  N('stroke', N('width', num(width)), N('type', 'solid')), N('fill', 'no'),
                  N('layer', quote(layer)), N('uuid', quote(new_uuid()))), 1)


def render_line(x1: float, y1: float, x2: float, y2: float, layer: str, width: float) -> str:
    return dump(N('gr_line', N('start', num(x1), num(y1)), N('end', num(x2), num(y2)),
                  N('stroke', N('width', num(width)), N('type', 'solid')), N('layer', quote(layer)),
                  N('uuid', quote(new_uuid()))), 1)


def render_arc(start: tuple[float, float], mid: tuple[float, float], end: tuple[float, float], layer: str,
               width: float) -> str:
    return dump(N('gr_arc', N('start', num(start[0]), num(start[1])), N('mid', num(mid[0]), num(mid[1])),
                  N('end', num(end[0]), num(end[1])), N('stroke', N('width', num(width)), N('type', 'solid')),
                  N('layer', quote(layer)), N('uuid', quote(new_uuid()))), 1)


def render_text(text: str, x: float, y: float, layer: str, size: float) -> str:
    mirror = N('justify', 'mirror') if layer.startswith('B.') else None
    return dump(N('gr_text', quote(text), N('at', num(x), num(y), '0'), N('layer', quote(layer)),
                  N('uuid', quote(new_uuid())),
                  N('effects', N('font', N('size', num(size), num(size)), N('thickness', num(round(size * 0.15, 4)))),
                    mirror)), 1)


def render_zone(net: str, layer: str, points: list[tuple[float, float]], clearance: float, min_width: float) -> str:
    return dump(N('zone', N('net', quote(net)) if net else None, N('layer', quote(layer)),
                  N('uuid', quote(new_uuid())), N('hatch', 'edge', '0.5'),
                  N('connect_pads', N('clearance', num(clearance))), N('min_thickness', num(min_width)),
                  N('fill', N('thermal_gap', num(clearance)), N('thermal_bridge_width', num(max(min_width, 0.5)))),
                  N('polygon', N('pts', *[N('xy', num(a), num(b)) for a, b in points]))), 1)
