"""Recognise, split and validate imported footprints, symbols and 3D models; KiCad itself must be able to load them."""
from dataclasses import dataclass, field
import io
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory
import zipfile

from part_libraries import clean_name
from part_store import MAX_PART_BYTES, PartError
from pcb_sexp import parse_node, unquote
from schematic_fix import block_end

MAX_ZIP_ENTRIES = 60
MAX_ZIP_BYTES = 60 * 1024 * 1024
MODEL_EXTENSIONS = {'step': 'step', 'stp': 'step', 'wrl': 'wrl'}
SYMBOL_HEAD = re.compile(r'\(symbol\s+"([^"]+)"')
FOOTPRINT_HEAD = re.compile(r'\A\((?:footprint|module)\s+("(?:[^"\\]|\\.)*"|[^\s()]+)')
CLI_TIMEOUT = 90


@dataclass
class Draft:
    kind: str
    name: str
    data: bytes
    meta: dict = field(default_factory=dict)


def sniff_kind(data: bytes) -> str:
    """The kind from the bytes themselves; a file name or declared type is never trusted."""
    head = data[:2048].lstrip(b'\xef\xbb\xbf \t\r\n')
    if data.startswith(b'PK\x03\x04'):
        return 'zip'
    if head.startswith(b'ISO-10303-21'):
        return 'step'
    if head.startswith(b'#VRML V2.0'):
        return 'wrl'
    if re.match(rb'\((?:footprint|module)\s', head):
        return 'footprint'
    if re.match(rb'\(kicad_symbol_lib\b', head):
        return 'symbol'
    raise PartError('Unsupported file: expected .kicad_mod, .kicad_sym, .step/.stp, .wrl or a .zip of them')


def text_of(data: bytes) -> str:
    if b'\x00' in data:
        raise PartError('The file is not text')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise PartError('The file is not valid UTF-8 text')


def zip_members(data: bytes) -> list[tuple[str, bytes]]:
    """The footprint, symbol and model files of an archive; paths inside it are never used, only the file names."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise PartError('The archive is damaged')
    infos = [info for info in archive.infolist() if not info.is_dir()]
    if len(infos) > MAX_ZIP_ENTRIES or sum(info.file_size for info in infos) > MAX_ZIP_BYTES:
        raise PartError('The archive is too large')
    found = []
    for info in infos:
        name = PurePosixPath(info.filename.replace('\\', '/')).name
        extension = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        if info.flag_bits & 0x1 or (extension not in ('kicad_mod', 'kicad_sym', *MODEL_EXTENSIONS)):
            continue
        if info.file_size > MAX_PART_BYTES:
            raise PartError(f'{name} is larger than {MAX_PART_BYTES // (1024 * 1024)} MB')
        with archive.open(info) as handle:
            content = handle.read(MAX_PART_BYTES + 1)
        if len(content) > MAX_PART_BYTES:
            raise PartError(f'{name} is larger than {MAX_PART_BYTES // (1024 * 1024)} MB')
        found.append((name, content))
    return found


def run_cli(cli: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([cli, *args], capture_output=True, text=True, timeout=CLI_TIMEOUT, check=False)


def footprint_name(text: str) -> str:
    found = FOOTPRINT_HEAD.match(text.lstrip())
    if not found:
        raise PartError('Not a footprint file')
    return unquote(found.group(1).strip('"'))


def rename_footprint(text: str, name: str) -> str:
    leading = len(text) - len(text.lstrip())
    found = FOOTPRINT_HEAD.match(text, leading)
    if not found:
        raise PartError('Not a footprint file')
    return text[:found.start(1)] + f'"{name}"' + text[found.end(1):]


def drop_models(text: str, keep_kicad_paths: bool = True) -> str:
    """The footprint without its 3D model references; the KiCad stock ones can stay."""
    offset = len(text) - len(text.lstrip())
    root = parse_node(text.lstrip())
    for node in reversed(list(root.nodes('model'))):
        path = unquote(node.atom())
        if keep_kicad_paths and path.startswith(('${KICAD', '${KIPRJMOD}')):
            continue
        start, end = node.start + offset, node.end + offset
        while start > 0 and text[start - 1] in ' \t':
            start -= 1
        if start > 0 and text[start - 1] == '\n':
            start -= 1
        text = text[:start] + text[end:]
    return text


def set_model(text: str, uri: str, offset: list[float] | None, rotate: list[float] | None) -> str:
    """The footprint with exactly one 3D model: the given file, placed with its offset and rotation."""
    text = drop_models(text, keep_kicad_paths=False)
    x, y, z = (offset or [0, 0, 0])[:3]
    rx, ry, rz = (rotate or [0, 0, 0])[:3]
    block = (f'\t(model "{uri}"\n\t\t(offset (xyz {x:g} {y:g} {z:g}))\n\t\t(scale (xyz 1 1 1))\n'
             f'\t\t(rotate (xyz {rx:g} {ry:g} {rz:g}))\n\t)\n')
    end = text.rstrip().rfind(')')
    return text[:end].rstrip('\n') + '\n' + block + text[end:]


def footprint_info(text: str) -> dict:
    node = parse_node(text.lstrip())
    pads = [item for item in node.nodes('pad')]
    numbers = [unquote(pad.atom()) for pad in pads]
    xs, ys = [], []
    for pad in pads:
        at, size = pad.first('at'), pad.first('size')
        if at is not None and size is not None and len(at.atoms()) >= 2 and len(size.atoms()) >= 2:
            x, y, w, h = (float(value) for value in (*at.atoms()[:2], *size.atoms()[:2]))
            xs += [x - w / 2, x + w / 2]
            ys += [y - h / 2, y + h / 2]
    width, height = (max(xs) - min(xs), max(ys) - min(ys)) if xs else (0.0, 0.0)
    return {'pads': numbers, 'pad_count': len(numbers), 'width': round(width, 2), 'height': round(height, 2),
            'summary': f'{len(numbers)} pads, {width:.1f} x {height:.1f} mm'}


def symbol_info(block: str) -> dict:
    numbers = re.findall(r'\(pin \w+ \w+.*?\(number "([^"]*)"', block, re.S)
    units = {int(unit) for unit in re.findall(r'\(symbol "[^"]+_(\d+)_\d+"', block)} - {0}
    return {'pins': numbers, 'pin_count': len(numbers), 'extends': '(extends' in block, 'units': len(units),
            'summary': f'{len(numbers)} pins' + (f', {len(units)} units' if len(units) > 1 else '')}


def split_symbols(text: str) -> list[tuple[str, str]]:
    """Each top-level symbol of a library as (name, a library text holding only that symbol)."""
    version = re.search(r'\(version (\d+)\)', text)
    root = parse_node(text.lstrip())
    if root.head != 'kicad_symbol_lib':
        raise PartError('Not a symbol library')
    offset = len(text) - len(text.lstrip())
    found = []
    for node in root.nodes('symbol'):
        name = unquote(node.atom())
        block = text[node.start + offset:node.end + offset]
        found.append((name, symbol_library_text(block, version.group(1) if version else '20241209')))
    return found


def symbol_library_text(block: str, version: str) -> str:
    return (f'(kicad_symbol_lib\n\t(version {version})\n\t(generator "kicad-agent")\n\t(generator_version "1")\n\t'
            + block.strip() + '\n)\n')


def symbol_block(library_text: str, name: str) -> str | None:
    for match in SYMBOL_HEAD.finditer(library_text):
        if match.group(1) == name:
            return library_text[match.start():block_end(library_text, match.start())]
    return None


def footprint_svg(cli: str, text: str, name: str) -> bytes | None:
    """KiCad's own drawing of the footprint, or None when KiCad cannot load it."""
    with TemporaryDirectory(prefix='kicad-part-') as temp:
        library, out = Path(temp) / 'Check.pretty', Path(temp) / 'out'
        library.mkdir()
        out.mkdir()
        (library / f'{name}.kicad_mod').write_text(text, encoding='utf-8', newline='\n')
        done = run_cli(cli, 'fp', 'export', 'svg', '--footprint', name, '-o', str(out), str(library))
        files = sorted(out.glob('*.svg'))
        return files[0].read_bytes() if done.returncode == 0 and files else None


def footprint_loads(cli: str, text: str, name: str) -> str | None:
    return None if footprint_svg(cli, text, name) else 'KiCad cannot load this footprint'


def symbol_loads(cli: str, library_text: str, name: str) -> str | None:
    with TemporaryDirectory(prefix='kicad-part-') as temp:
        path, out = Path(temp) / 'Check.kicad_sym', Path(temp) / 'out'
        out.mkdir()
        path.write_text(library_text, encoding='utf-8', newline='\n')
        done = run_cli(cli, 'sym', 'export', 'svg', '--symbol', name, '-o', str(out), str(path))
        if done.returncode != 0 or not list(out.glob('*.svg')):
            return 'KiCad cannot load this symbol'
    return None


def drafts_from_upload(data: bytes, filename: str, cli: str) -> list[Draft]:
    """Every part found in an uploaded file, already checked; a ZIP gives several."""
    kind = sniff_kind(data)
    if kind == 'zip':
        drafts = []
        for name, content in zip_members(data):
            try:
                drafts += drafts_from_upload(content, name, cli)
            except PartError as error:
                raise PartError(f'{name}: {error}')
        if not drafts:
            raise PartError('The archive holds no footprint, symbol or 3D model')
        return drafts
    stem = clean_name(Path(filename.replace('\\', '/')).stem, 'Part')
    if kind in ('step', 'wrl'):
        return [Draft('model', stem, data, {'extension': kind, 'summary': f'3D model ({kind.upper()}, '
                                                                             f'{len(data) // 1024} kB)',
                                            'source': 'upload'})]
    text = text_of(data)
    if kind == 'footprint':
        name = clean_name(footprint_name(text), stem)
        problem = footprint_loads(cli, text, name)
        if problem:
            raise PartError(problem)
        info = footprint_info(text)
        return [Draft('footprint', name, text.encode('utf-8'), {**info, 'source': 'upload'})]
    drafts = []
    for name, library_text in split_symbols(text):
        block = symbol_block(library_text, name) or ''
        info = symbol_info(block)
        problem = symbol_loads(cli, library_text, name)
        if problem:
            raise PartError(f'{name}: {problem}')
        drafts.append(Draft('symbol', clean_name(name, stem), library_text.encode('utf-8'), {**info, 'source': 'upload',
                                                                                         'original_name': name}))
    if not drafts:
        raise PartError('The symbol library is empty')
    return drafts
