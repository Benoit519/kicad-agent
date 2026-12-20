"""Turn the footprint of an EasyEDA / LCSC component (their public JSON) into a KiCad .kicad_mod text."""
from dataclasses import dataclass, field
import json
import math
import re

from part_libraries import clean_name

UNIT_MM = 0.254
SILK_AND_DRAWING = {3: 'F.SilkS', 4: 'B.SilkS', 12: 'Cmts.User', 13: 'F.Fab', 14: 'B.Fab', 15: 'Dwgs.User',
                    101: 'F.Fab'}
ATTRIBUTION = ('Source: JLCEDA/EasyEDA Official Library, https://lceda.cn/ and https://easyeda.com. '
               'Copyright JLCEDA/EasyEDA; keep this notice.')
ARC_PATH = re.compile(r'M\s*([-\d.eE]+)[ ,]+([-\d.eE]+)\s*A\s*([-\d.eE]+)[ ,]+([-\d.eE]+)[ ,]+([-\d.eE]+)[ ,]+'
                      r'([01])[ ,]+([01])[ ,]+([-\d.eE]+)[ ,]+([-\d.eE]+)')


class ConversionError(ValueError):
    pass


@dataclass
class Converted:
    name: str
    text: str
    pad_count: int
    notes: list[str] = field(default_factory=list)
    model_uuid: str = ''
    model_offset: tuple[float, float, float] = (0.0, 0.0, 0.0)
    model_rotate: tuple[float, float, float] = (0.0, 0.0, 0.0)


def fmt(value: float) -> str:
    text = f'{value:.4f}'.rstrip('0').rstrip('.')
    return '0' if text in ('', '-0') else text


def quoted(value: str) -> str:
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def number(value: str, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def arc_midpoint(x1: float, y1: float, radius: float, large: int, sweep: int, x2: float, y2: float):
    """The point halfway along a circular SVG arc, so KiCad can draw it from start, mid and end."""
    half_x, half_y = (x1 - x2) / 2, (y1 - y2) / 2
    chord = half_x ** 2 + half_y ** 2
    if chord == 0:
        return x1, y1
    radius = max(radius, math.sqrt(chord))
    factor = math.sqrt(max(0.0, (radius ** 2 - chord) / chord)) * (1 if large != sweep else -1)
    cx = factor * half_y + (x1 + x2) / 2
    cy = factor * -half_x + (y1 + y2) / 2
    start, end = math.atan2(y1 - cy, x1 - cx), math.atan2(y2 - cy, x2 - cx)
    delta = end - start
    if sweep and delta < 0:
        delta += 2 * math.pi
    elif not sweep and delta > 0:
        delta -= 2 * math.pi
    middle = start + delta / 2
    return cx + radius * math.cos(middle), cy + radius * math.sin(middle)


class Builder:
    def __init__(self, origin_x: float, origin_y: float):
        self.ox, self.oy = origin_x, origin_y
        self.lines: list[str] = []
        self.pads: list[str] = []
        self.box = [math.inf, math.inf, -math.inf, -math.inf]
        self.notes: list[str] = []
        self.through_hole = False
        self.model: dict = {}

    def point(self, x: float, y: float) -> tuple[float, float]:
        return (x - self.ox) * UNIT_MM, (y - self.oy) * UNIT_MM

    def grow(self, x: float, y: float, half_w: float = 0.0, half_h: float = 0.0) -> None:
        self.box = [min(self.box[0], x - half_w), min(self.box[1], y - half_h),
                    max(self.box[2], x + half_w), max(self.box[3], y + half_h)]

    def stroke(self, width: float) -> str:
        return f'(stroke (width {fmt(max(width * UNIT_MM, 0.1))}) (type default))'

    def line(self, a: tuple[float, float], b: tuple[float, float], width: float, layer: str) -> None:
        self.lines.append(f'(fp_line (start {fmt(a[0])} {fmt(a[1])}) (end {fmt(b[0])} {fmt(b[1])}) '
                          f'{self.stroke(width)} (layer {quoted(layer)}))')

    def track(self, fields: list[str]) -> None:
        layer = SILK_AND_DRAWING.get(int(number(fields[2])))
        values = [number(item) for item in fields[4].split()]
        if layer is None or len(values) < 4:
            return
        points = [self.point(values[i], values[i + 1]) for i in range(0, len(values) - 1, 2)]
        for a, b in zip(points, points[1:]):
            self.line(a, b, number(fields[1], 0.1), layer)
            if layer == 'F.SilkS':
                self.grow(*a)
                self.grow(*b)

    def circle(self, fields: list[str]) -> None:
        layer = SILK_AND_DRAWING.get(int(number(fields[5])))
        if layer is None:
            return
        cx, cy = self.point(number(fields[1]), number(fields[2]))
        radius = number(fields[3]) * UNIT_MM
        self.lines.append(f'(fp_circle (center {fmt(cx)} {fmt(cy)}) (end {fmt(cx + radius)} {fmt(cy)}) '
                          f'{self.stroke(number(fields[4], 0.1))} (fill no) (layer {quoted(layer)}))')

    def arc(self, fields: list[str]) -> None:
        layer = SILK_AND_DRAWING.get(int(number(fields[2])))
        found = ARC_PATH.search(fields[4]) if len(fields) > 4 else None
        if layer is None or not found:
            return
        x1, y1, rx, ry, _, large, sweep, x2, y2 = found.groups()
        mid = arc_midpoint(number(x1), number(y1), max(number(rx), number(ry)), int(large), int(sweep),
                           number(x2), number(y2))
        a, m, b = self.point(number(x1), number(y1)), self.point(*mid), self.point(number(x2), number(y2))
        self.lines.append(f'(fp_arc (start {fmt(a[0])} {fmt(a[1])}) (mid {fmt(m[0])} {fmt(m[1])}) '
                          f'(end {fmt(b[0])} {fmt(b[1])}) {self.stroke(number(fields[1], 0.1))} '
                          f'(layer {quoted(layer)}))')

    def rect(self, fields: list[str]) -> None:
        layer = SILK_AND_DRAWING.get(int(number(fields[5]))) if len(fields) > 5 else None
        if layer is None:
            return
        x, y = self.point(number(fields[1]), number(fields[2]))
        w, h = number(fields[3]) * UNIT_MM, number(fields[4]) * UNIT_MM
        self.lines.append(f'(fp_rect (start {fmt(x)} {fmt(y)}) (end {fmt(x + w)} {fmt(y + h)}) '
                          f'{self.stroke(0.1 / UNIT_MM)} (fill no) (layer {quoted(layer)}))')

    def hole(self, fields: list[str]) -> None:
        x, y = self.point(number(fields[1]), number(fields[2]))
        size = number(fields[3]) * 2 * UNIT_MM
        if size <= 0:
            return
        self.pads.append(f'(pad "" np_thru_hole circle (at {fmt(x)} {fmt(y)}) (size {fmt(size)} {fmt(size)}) '
                         f'(drill {fmt(size)}) (layers "*.Cu" "*.Mask"))')
        self.grow(x, y, size / 2, size / 2)
        self.through_hole = True

    def pad(self, fields: list[str]) -> None:
        if len(fields) < 16:
            return
        shape = fields[1]
        x, y = self.point(number(fields[2]), number(fields[3]))
        width, height = number(fields[4]) * UNIT_MM, number(fields[5]) * UNIT_MM
        layer = int(number(fields[6]))
        label = fields[8].strip()
        hole_radius = number(fields[9]) * UNIT_MM
        angle = -number(fields[11])
        hole_length = number(fields[13]) * UNIT_MM
        plated = fields[15].strip().upper() != 'N'
        if shape == 'POLYGON':
            values = [number(item) for item in fields[10].split()]
            points = [self.point(values[i], values[i + 1]) for i in range(0, len(values) - 1, 2)]
            if len(points) < 3:
                return
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            x, y = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
            width, height, angle, shape = max(xs) - min(xs), max(ys) - min(ys), 0.0, 'RECT'
            self.notes.append(f'polygon pad {label} approximated by its bounding rectangle')
        if width <= 0 or height <= 0:
            return
        kind = {'RECT': 'rect', 'OVAL': 'oval', 'ELLIPSE': 'circle' if abs(width - height) < 1e-6 else 'oval'}.get(shape, 'rect')
        drilled = hole_radius > 0
        if drilled:
            self.through_hole = True
            pad_type = 'thru_hole' if plated else 'np_thru_hole'
            layers = '(layers "*.Cu" "*.Mask")'
            diameter = hole_radius * 2
            drill = (f'(drill oval {fmt(min(diameter, hole_length))} {fmt(max(diameter, hole_length))})'
                     if hole_length > diameter + 1e-6 else f'(drill {fmt(diameter)})')
        else:
            pad_type, drill = 'smd', ''
            layers = ('(layers "B.Cu" "B.Paste" "B.Mask")' if layer == 2 else '(layers "F.Cu" "F.Paste" "F.Mask")')
        at = f'(at {fmt(x)} {fmt(y)}' + (f' {fmt(angle % 360)}' if angle else '') + ')'
        self.pads.append(f'(pad {quoted(label)} {pad_type} {kind} {at} (size {fmt(width)} {fmt(height)}) '
                         + (drill + ' ' if drill else '') + layers + ')')
        half_w, half_h = width / 2, height / 2
        if angle % 180 == 90:
            half_w, half_h = half_h, half_w
        elif angle % 180:
            half_w = half_h = max(width, height) / 2
        self.grow(x, y, half_w, half_h)

    def svgnode(self, text: str) -> None:
        try:
            node = json.loads(text)
        except ValueError:
            return
        attrs = node.get('attrs', {}) if isinstance(node, dict) else {}
        if attrs.get('c_etype') != 'outline3D' or not re.fullmatch(r'[0-9a-f]{32}', str(attrs.get('uuid', ''))):
            return
        origin = [number(item) for item in str(attrs.get('c_origin', '0,0')).split(',')] + [0.0, 0.0]
        rotation = [number(item) for item in str(attrs.get('c_rotation', '0,0,0')).split(',')] + [0.0, 0.0, 0.0]
        self.model = {'uuid': attrs['uuid'], 'origin': origin[:2], 'z': number(attrs.get('z', '0')),
                      'rotation': rotation[:3]}


def convert_footprint(package: dict, lcsc_id: str, title: str) -> Converted:
    """package is packageDetail.dataStr of the component JSON: a head and a list of '~' separated shapes."""
    head = package.get('head') or {}
    shapes = package.get('shape')
    if not isinstance(shapes, list) or not shapes:
        raise ConversionError('The component has no footprint')
    parameters = head.get('c_para') or {}
    name = clean_name(str(parameters.get('package') or title), 'EasyEDA_Footprint')
    builder = Builder(number(head.get('x')), number(head.get('y')))
    handlers = {'PAD': builder.pad, 'TRACK': builder.track, 'CIRCLE': builder.circle, 'ARC': builder.arc,
                'RECT': builder.rect, 'HOLE': builder.hole}
    for shape in shapes:
        if not isinstance(shape, str):
            continue
        kind, _, rest = shape.partition('~')
        if kind == 'SVGNODE':
            builder.svgnode(rest)
        elif kind in handlers:
            try:
                handlers[kind](shape.split('~'))
            except (IndexError, ValueError):
                builder.notes.append(f'one {kind.lower()} could not be read')
    if not builder.pads:
        raise ConversionError('The footprint has no pads')
    left, top, right, bottom = builder.box
    court = [round(left - 0.25, 2), round(top - 0.25, 2), round(right + 0.25, 2), round(bottom + 0.25, 2)]
    text = '\n\t'.join([
        f'(footprint {quoted(name)}',
        '(version 20240108)', '(generator "kicad-agent")', '(generator_version "1")', '(layer "F.Cu")',
        f'(descr {quoted(f"{name}, LCSC {lcsc_id}. {ATTRIBUTION}")})',
        f'(tags {quoted(f"LCSC {lcsc_id} EasyEDA")})',
        f'(property "Reference" "REF**" (at 0 {fmt(court[1] - 1)} 0) (layer "F.SilkS") '
        '(effects (font (size 1 1) (thickness 0.15))))',
        f'(property "Value" {quoted(name)} (at 0 {fmt(court[3] + 1)} 0) (layer "F.Fab") '
        '(effects (font (size 1 1) (thickness 0.15))))',
        f'(attr {"through_hole" if builder.through_hole else "smd"})',
        *builder.lines,
        f'(fp_rect (start {fmt(court[0])} {fmt(court[1])}) (end {fmt(court[2])} {fmt(court[3])}) '
        '(stroke (width 0.05) (type default)) (fill no) (layer "F.CrtYd"))',
        *builder.pads,
    ]) + '\n)\n'
    result = Converted(name, text, len(builder.pads) - sum(1 for pad in builder.pads if pad.startswith('(pad ""')),
                       builder.notes)
    if builder.model:
        model = builder.model
        # EasyEDA keeps y downwards and z in the same units; KiCad wants mm with y up.
        result.model_uuid = model['uuid']
        result.model_offset = (round((model['origin'][0] - builder.ox) * UNIT_MM, 4),
                               round(-(model['origin'][1] - builder.oy) * UNIT_MM, 4),
                               round(model['z'] * UNIT_MM, 4))
        result.model_rotate = tuple(round((-angle) % 360, 2) for angle in model['rotation'])
    return result
