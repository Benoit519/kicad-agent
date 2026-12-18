from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
import re

from schematic_actions import ActionError, describe_pins, library_symbol

MAX_CANDIDATES = 4
MAX_PINS_SHOWN = 64
PLAIN_VALUE = re.compile(r'[0-9.,]+\s*[pnu\u00b5mkKMG]?[FH\u03a9RrVvAa]?(?:/[0-9.,]+\s*[A-Za-z]*)?')
NAME_START = re.compile(r'^\t\(symbol "([^"]+)"', re.MULTILINE)


@lru_cache(maxsize=2)
def symbol_names(symbols_dir: str) -> tuple[tuple[str, str], ...]:
    """Every top-level symbol of the KiCad libraries as (LIB:NAME, lowercase NAME); read once per process."""
    names = []
    for path in sorted(Path(symbols_dir).glob('*.kicad_sym')):
        text = path.read_text(encoding='utf-8')
        names += [(f'{path.stem}:{name}', name.lower()) for name in NAME_START.findall(text)]
    return tuple(names)


def search_terms(component: dict) -> list[str]:
    """What identifies a part in a library: its printed value (a type number), or a type number in its description."""
    terms = []
    value = component['value'].strip()
    if value not in ('', '-') and not PLAIN_VALUE.fullmatch(value) and len(value) >= 3:
        terms.append(value.lower())
    for word in re.findall(r'[A-Za-z0-9][A-Za-z0-9+._-]{2,}', component['kind']):
        if any(char.isdigit() for char in word) and word.lower() not in terms:
            terms.append(word.lower())
    return terms[:3]


def score(term: str, name: str) -> int:
    if name == term:
        return 1000
    if name.startswith(term):
        return 900 - (len(name) - len(term))
    if term in name:
        return 800 - (len(name) - len(term))
    if len(name) >= 4 and name in term:
        return 700 - (len(term) - len(name))
    size = SequenceMatcher(None, term, name, autojunk=False).find_longest_match(0, len(term), 0, len(name)).size
    return 400 + size if size >= 4 and size >= 0.6 * len(term) else 0


def usable(lib_id: str, symbols_dir: Path) -> str | None:
    """The symbol's block when add_component can place it (single unit, not derived, with pins)."""
    try:
        block = library_symbol(lib_id, symbols_dir)
    except (ActionError, OSError):
        return None
    units = {int(unit) for unit in re.findall(r'\(symbol "[^"]+_(\d+)_\d+"', block)} - {0}
    return None if '(extends' in block or len(units) > 1 or not describe_pins(block) else block


def find_symbols(symbols_dir: Path, term: str, limit: int = MAX_CANDIDATES) -> list[tuple[str, str]]:
    ranked = sorted(((score(term, name), lib_id) for lib_id, name in symbol_names(str(symbols_dir))), reverse=True)
    found = []
    for points, lib_id in ranked[:40]:
        if points <= 0 or len(found) >= limit:
            break
        block = usable(lib_id, symbols_dir)
        if block:
            found.append((lib_id, block))
    return found


def candidate_help(symbols_dir: Path, components: list[dict]) -> str:
    """Library symbols that match the parts of a photo, with their pins, so the planner never invents an id."""
    lines, seen = [], set()
    for component in components:
        for term in search_terms(component):
            for lib_id, block in find_symbols(symbols_dir, term):
                if lib_id in seen:
                    continue
                seen.add(lib_id)
                pins = describe_pins(block)
                if len(pins.split(', ')) > MAX_PINS_SHOWN:
                    pins = ', '.join(pins.split(', ')[:MAX_PINS_SHOWN]) + ', ...'
                lines.append(f'{lib_id}: {pins}   [candidate for {component["reference"]}]')
    return '\n'.join(lines)
