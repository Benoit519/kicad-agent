"""The project-local libraries that receive imported footprints, 3D models and symbols, and their library tables."""
from pathlib import Path
import re

FOOTPRINT_LIBRARY = 'Agent_Footprints'
SYMBOL_LIBRARY = 'Agent_Symbols'
FOOTPRINT_FOLDER = f'{FOOTPRINT_LIBRARY}.pretty'
MODELS_FOLDER = f'{FOOTPRINT_LIBRARY}.3dshapes'
SYMBOL_FILE = f'{SYMBOL_LIBRARY}.kicad_sym'
FOOTPRINT_TABLE = 'fp-lib-table'
SYMBOL_TABLE = 'sym-lib-table'
TABLE_ROOTS = {FOOTPRINT_TABLE: 'fp_lib_table', SYMBOL_TABLE: 'sym_lib_table'}
PART_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.+\-]{0,99}')
LIB_ENTRY = re.compile(r'\(lib\s*\(name "([^"]+)"\).*?\(uri "([^"]+)"\)', re.S)
PROJECT_VAR = '${KIPRJMOD}/'


def clean_name(value: str, fallback: str = 'Part') -> str:
    """A library item name that is safe as a file name: letters, digits and _.+- only."""
    name = re.sub(r'[^A-Za-z0-9_.+\-]+', '_', value.strip()).strip('._-')[:100]
    return name if PART_NAME.fullmatch(name) else fallback


def library_entry(name: str, uri: str) -> str:
    return f'  (lib (name "{name}")(type "KiCad")(uri "{uri}")(options "")(descr ""))\n'


def with_library(table_text: str, table: str, name: str, uri: str) -> str:
    """The table text with the library registered; unchanged when it already is. An empty text starts a new table."""
    if not table_text.strip():
        return f'({TABLE_ROOTS[table]}\n  (version 7)\n{library_entry(name, uri)})\n'
    if any(found == name for found, _ in LIB_ENTRY.findall(table_text)):
        return table_text
    end = table_text.rstrip().rfind(')')
    newline = '\r\n' if '\r\n' in table_text else '\n'
    return (table_text[:end].rstrip() + newline + library_entry(name, uri).rstrip('\n').replace('\n', newline)
            + newline + table_text[end:])


def project_library_path(project_dir: Path, table: str, library: str) -> Path | None:
    """Where a library of the project's own table lives, only when it stays inside the project folder."""
    path = project_dir / table
    if not path.is_file():
        return None
    root = project_dir.resolve()
    for name, uri in LIB_ENTRY.findall(path.read_text(encoding='utf-8', errors='replace')):
        if name == library and uri.startswith(PROJECT_VAR):
            target = (project_dir / uri[len(PROJECT_VAR):]).resolve()
            return target if target.is_relative_to(root) else None
    return None


def footprint_uri() -> str:
    return PROJECT_VAR + FOOTPRINT_FOLDER


def symbol_uri() -> str:
    return PROJECT_VAR + SYMBOL_FILE


def model_uri(name: str, extension: str) -> str:
    return f'{PROJECT_VAR}{MODELS_FOLDER}/{name}.{extension}'
