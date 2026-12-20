"""Plane geometry for the board editor: distances between segments, pads and points (millimetres)."""
import math

Point = tuple[float, float]
EPSILON = 1e-6


def dist(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def point_segment(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    if length < EPSILON:
        return dist(p, a)
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length))
    return dist(p, (a[0] + t * dx, a[1] + t * dy))


def orientation(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def segments_cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    o1, o2, o3, o4 = orientation(a, b, c), orientation(a, b, d), orientation(c, d, a), orientation(c, d, b)
    return o1 * o2 < 0 and o3 * o4 < 0


def segment_segment(a: Point, b: Point, c: Point, d: Point) -> float:
    if segments_cross(a, b, c, d):
        return 0.0
    return min(point_segment(a, c, d), point_segment(b, c, d), point_segment(c, a, b), point_segment(d, a, b))


def rect_point(p: Point, half_w: float, half_h: float) -> float:
    """Distance from a point to the rectangle centred on the origin (0 inside)."""
    return math.hypot(max(abs(p[0]) - half_w, 0.0), max(abs(p[1]) - half_h, 0.0))


def to_pad_frame(p: Point, center: Point, angle: float) -> Point:
    """Express a board point in the frame of a pad turned counter-clockwise by angle (y down)."""
    radians = math.radians(angle)
    x, y = p[0] - center[0], p[1] - center[1]
    return (x * math.cos(radians) - y * math.sin(radians), x * math.sin(radians) + y * math.cos(radians))


def segment_rect(a: Point, b: Point, center: Point, width: float, height: float, angle: float) -> float:
    """Distance between a segment and a pad rectangle; exact for convex shapes."""
    half_w, half_h = width / 2, height / 2
    la, lb = to_pad_frame(a, center, angle), to_pad_frame(b, center, angle)
    corners = [(sx * half_w, sy * half_h) for sx in (-1, 1) for sy in (-1, 1)]
    edges = [(corners[0], corners[1]), (corners[1], corners[3]), (corners[3], corners[2]), (corners[2], corners[0])]
    if rect_point(la, half_w, half_h) == 0 or rect_point(lb, half_w, half_h) == 0:
        return 0.0
    if any(segments_cross(la, lb, c, d) for c, d in edges):
        return 0.0
    near = [rect_point(la, half_w, half_h), rect_point(lb, half_w, half_h)]
    near += [point_segment(corner, la, lb) for corner in corners]
    return min(near)


def point_rect(p: Point, center: Point, width: float, height: float, angle: float) -> float:
    return rect_point(to_pad_frame(p, center, angle), width / 2, height / 2)


def is_routable_angle(a: Point, b: Point) -> bool:
    """True for horizontal, vertical and 45 degree segments."""
    dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
    return dx < 1e-3 or dy < 1e-3 or abs(dx - dy) < 1e-3
