"""Before and after SVG renderings of a proposal, drawn by kicad-cli, for the review page."""
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from pcb_checks import export_preview, run_kicad

MAX_PAGES = 4
MAX_PREVIEW_BYTES = 8 * 1024 * 1024
BOARD_LAYERS = 'B.Cu,F.Cu,B.SilkS,F.SilkS,Edge.Cuts'
TITLE = re.compile(rb'<title>.*?</title>', re.S)
PATH_DATA = re.compile(r'<path\s[^>]*?\bd="([^"]*)"')
PATH_COMMAND = re.compile(r'([MLAZ])([^MLAZ]*)')
NUMBER = re.compile(r'-?\d+(?:\.\d+)?')
TEXT_AT = re.compile(r'<text\s[^>]*?\bx="(-?[\d.]+)"\s+y="(-?[\d.]+)"')
RECT = re.compile(r'<rect\s[^>]*?\bx="(-?[\d.]+)"\s+y="(-?[\d.]+)"\s+width="([\d.]+)"\s+height="([\d.]+)"')
SVG_SIZE = re.compile(r'(<svg\b[^>]*?)\bwidth="[\d.]+mm"\s+height="[\d.]+mm"\s+viewBox="[^"]*"')
CROP_MARGIN = 8.0  # mm; text has no measured extent
PREVIEW_ERRORS = (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, ElementTree.ParseError)

Box = tuple[float, float, float, float]


def content_box(svg: str) -> Box | None:
    """Bounding box, in sheet millimetres, of the paths, texts and rectangles an exported page draws."""
    xs: list[float] = []
    ys: list[float] = []
    for data in PATH_DATA.findall(svg):
        for command, args in PATH_COMMAND.findall(data):
            values = [float(value) for value in NUMBER.findall(args)]
            stride = 7 if command == 'A' else 2
            for start in range(0, len(values) - stride + 1, stride):
                xs.append(values[start + stride - 2])
                ys.append(values[start + stride - 1])
    for x, y in TEXT_AT.findall(svg):
        xs.append(float(x))
        ys.append(float(y))
    for x, y, width, height in RECT.findall(svg):
        xs += [float(x), float(x) + float(width)]
        ys += [float(y), float(y) + float(height)]
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def crop(svg: str, box: Box) -> str:
    x1, y1 = box[0] - CROP_MARGIN, box[1] - CROP_MARGIN
    width, height = box[2] - box[0] + 2 * CROP_MARGIN, box[3] - box[1] + 2 * CROP_MARGIN
    return SVG_SIZE.sub(lambda found: f'{found.group(1)}width="{width:.4f}mm" height="{height:.4f}mm" '
                                      f'viewBox="{x1:.4f} {y1:.4f} {width:.4f} {height:.4f}"', svg, count=1)


def sheet_pages(cli: str, schematic: Path, folder: Path) -> dict[str, Path]:
    """Rendered pages of a design by name: '' for the root page, '-NAME' for the other sheets."""
    run_kicad(cli, 'sch', 'export', 'svg', '--exclude-drawing-sheet', '--no-background-color',
              '--output', str(folder), str(schematic))
    return {path.name.removeprefix(schematic.stem).removesuffix('.svg'): path for path in sorted(folder.glob('*.svg'))}


def content(path: Path) -> bytes:
    return TITLE.sub(b'', path.read_bytes())  # the title holds the export date


def publish(source: Path | None, previews: Path, name: str, box: Box | None = None) -> str | None:
    if source is None or not source.is_file() or source.stat().st_size > MAX_PREVIEW_BYTES:
        return None
    if box is None:
        shutil.copyfile(source, previews / name)
    else:
        (previews / name).write_text(crop(source.read_text(encoding='utf-8'), box), encoding='utf-8')
    return name


def union(first: Box | None, second: Box | None) -> Box | None:
    boxes = [box for box in (first, second) if box]
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)) if boxes else None


def page_box(before: Path | None, after: Path) -> Box | None:
    """One box for both versions of a page, so they line up side by side."""
    return union(content_box(before.read_text(encoding='utf-8')) if before else None,
                 content_box(after.read_text(encoding='utf-8')))


def pages_result(pairs: list[tuple[str, Path | None, Path, Box | None]], previews: Path, proposal: str) -> dict | None:
    pages = []
    for number, (label, before, after, box) in enumerate(pairs[:MAX_PAGES], start=1):
        shown = publish(after, previews, f'{proposal}-after-{number}.svg', box)
        if shown is None:
            continue
        pages.append({'file': label, 'before': publish(before, previews, f'{proposal}-before-{number}.svg', box),
                      'after': shown})
    return {'pages': pages} if pages else None


def schematic_preview(cli: str, before: Path, after: Path, previews: Path | None, proposal: str) -> dict | None:
    """The pages the proposal changes; None when nothing can be drawn."""
    if previews is None:
        return None
    previews.mkdir(parents=True, exist_ok=True)
    try:
        with TemporaryDirectory(prefix='kicad-preview-') as temp:
            drawn_before = sheet_pages(cli, before, Path(temp) / 'before')
            drawn_after = sheet_pages(cli, after, Path(temp) / 'after')
            pairs = [(key[1:] or after.name, drawn_before.get(key), page, page_box(drawn_before.get(key), page))
                     for key, page in drawn_after.items()
                     if key not in drawn_before or content(drawn_before[key]) != content(page)]
            return pages_result(pairs, previews, proposal)
    except PREVIEW_ERRORS:
        return None


def board_preview(cli: str, before: Path, after: Path, previews: Path | None, proposal: str) -> dict | None:
    if previews is None:
        return None
    previews.mkdir(parents=True, exist_ok=True)
    try:
        with TemporaryDirectory(prefix='kicad-preview-') as temp:
            drawn = []
            for board, side in ((before, 'before'), (after, 'after')):
                target = Path(temp) / f'{side}.svg'
                export_preview(cli, board, BOARD_LAYERS, target)
                drawn.append(target)
            return pages_result([(after.name, drawn[0], drawn[1], None)], previews, proposal)
    except PREVIEW_ERRORS:
        return None
