from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re

from schematic_fix import ROOT_UUID, block_end

MAX_SHEETS = 64
MAX_DEPTH = 8
SHEET_NAME = re.compile(r'[A-Za-z0-9_\-]{1,32}')
SHEET_FILE = re.compile(r'[A-Za-z0-9_\-]{1,40}\.kicad_sch')
SHEET_PIN_NAME = re.compile(r'[A-Za-z0-9_\-+.]{1,32}')
SHEET_PIN_REFERENCE = re.compile(r'([A-Za-z0-9_\-]{1,32})/([A-Za-z0-9_\-+.]{1,32})')
SHEET_SHAPES = ('input', 'output', 'bidirectional', 'passive')
UUID_TOKEN = r'"?([0-9A-Za-z-]+)"?'
STRING = r'"((?:[^"\\]|\\.)*)"'


@dataclass
class Sheet:
    path: str
    file: str
    text: str
    uuid_path: str
    shared: bool = False
    symbols: list[dict] = field(default_factory=list)


def parse_sheet_symbols(text: str) -> list[dict]:
    """The sheet symbols (hierarchical sheets) drawn on one schematic page, with their pins."""
    found = []
    for match in re.finditer(r'\(sheet(?=\s)', text):
        end = block_end(text, match.start())
        block = text[match.start():end]
        name = re.search(r'\(property "Sheet ?name" ' + STRING, block)
        file = re.search(r'\(property "Sheet ?file" ' + STRING, block)
        at = re.search(r'\(at (\S+) (\S+)\)', block)
        size = re.search(r'\(size (\S+) (\S+)\)', block)
        uuid = re.search(r'\(uuid ' + UUID_TOKEN + r'\)', block)
        if not (name and file and at and size and uuid):
            continue
        pins = [{'name': pin.group(1), 'shape': pin.group(2), 'x': pin.group(3), 'y': pin.group(4),
                 'angle': pin.group(5)}
                for pin in re.finditer(r'\(pin ' + STRING + r' (\w+)\s*\(at (\S+) (\S+) (\S+)\)', block)]
        found.append({'name': name.group(1), 'file': file.group(1), 'uuid': uuid.group(1), 'x': at.group(1),
                      'y': at.group(2), 'width': size.group(1), 'height': size.group(2), 'pins': pins,
                      'start': match.start(), 'end': end})
    return found


def safe_child(project_dir: Path, name: str) -> Path | None:
    """A sheet file that lives inside the project folder; anything else is not followed."""
    if not name or '\\' in name or name.startswith(('/', '.')) or any(part == '..' for part in name.split('/')):
        return None
    path = (project_dir / name).resolve()
    if path.suffix.lower() != '.kicad_sch' or not path.is_relative_to(project_dir.resolve()) or not path.is_file():
        return None
    return path


def load_hierarchy(root: Path) -> dict[str, Sheet]:
    """Every sheet of the design reachable from the root file, keyed by its path ('/', '/PSU', '/PSU/SUB')."""
    root = root.resolve()
    text = root.read_bytes().decode('utf-8')
    root_uuid = ROOT_UUID.search(text)
    sheets = {'/': Sheet('/', root.name, text, root_uuid.group(1) if root_uuid else '')}
    queue = [('/', 1)]
    used: dict[str, int] = {root.name: 1}
    while queue:
        path, depth = queue.pop(0)
        sheet = sheets[path]
        sheet.symbols = parse_sheet_symbols(sheet.text)
        for symbol in sheet.symbols:
            child = safe_child(root.parent, symbol['file'])
            used[symbol['file']] = used.get(symbol['file'], 0) + 1
            child_path = f"{'' if path == '/' else path}/{symbol['name']}"
            if child is None or child_path in sheets or len(sheets) >= MAX_SHEETS or depth >= MAX_DEPTH:
                continue
            child_text = child.read_bytes().decode('utf-8')
            sheets[child_path] = Sheet(child_path, symbol['file'], child_text,
                                       f'{sheet.uuid_path}/{symbol["uuid"]}')
            queue.append((child_path, depth + 1))
    for sheet in sheets.values():
        sheet.shared = used.get(sheet.file, 0) > 1
    return sheets


def hierarchy_digest(root: Path) -> str:
    """One hash over every file of the design, so a proposal is refused when any sheet changed meanwhile."""
    digest = hashlib.sha256()
    for sheet in sorted(load_hierarchy(root).values(), key=lambda item: item.file):
        digest.update(sheet.file.encode() + b'\0')
        digest.update((root.parent / sheet.file).read_bytes() + b'\0')
    return digest.hexdigest()
