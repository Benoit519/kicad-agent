"""Where footprints, 3D models and symbols come from: the installed KiCad libraries first, EasyEDA / LCSC next."""
from fnmatch import fnmatch
from functools import lru_cache
import json
from pathlib import Path
import re
from urllib.parse import quote as url_quote

from easyeda_import import ATTRIBUTION, ConversionError, convert_footprint
from part_libraries import FOOTPRINT_FOLDER, FOOTPRINT_LIBRARY, SYMBOL_FILE, SYMBOL_LIBRARY
from part_parse import footprint_info, sniff_kind, symbol_info
from part_store import PartError, PartStore
from safe_fetch import MAX_MODEL_BYTES, FetchError, Fetcher
from schematic_actions import Libraries
from symbol_search import find_symbols, score

LCSC_ID = re.compile(r'C\d{3,9}', re.I)
MAX_QUERIES = 3
MAX_STOCK_SYMBOLS = 8
MAX_STOCK_FOOTPRINTS = 6
MAX_DOWNLOADS = 4
EASYEDA_COMPONENT = 'https://easyeda.com/api/products/{}/components?version=6.4.19.5'
EASYEDA_SEARCH = 'https://easyeda.com/api/components/search'
EASYEDA_STEP = 'https://modules.easyeda.com/qAxj6KHrDKw4blvCG8QJPs7Y/{}'
EASYEDA_LIBRARY_UID = '0819f05c4eef4c71ace90d822a990e87'


@lru_cache(maxsize=2)
def stock_footprint_names(footprints_dir: str) -> tuple[tuple[str, str], ...]:
    """Every footprint of the KiCad libraries as (LIB:NAME, lowercase NAME); read once per process."""
    names = []
    for folder in sorted(Path(footprints_dir).glob('*.pretty')):
        names += [(f'{folder.stem}:{path.stem}', path.stem.lower()) for path in folder.glob('*.kicad_mod')]
    return tuple(names)


def property_value(block: str, name: str) -> str:
    found = re.search(r'\(property "' + re.escape(name) + r'" "((?:[^"\\]|\\.)*)"', block)
    return found.group(1) if found else ''


def stock_footprint(libs: Libraries, lib_id: str) -> dict | None:
    library, _, name = lib_id.partition(':')
    path = libs.footprints / f'{library}.pretty' / f'{name}.kicad_mod'
    if not path.is_file():
        return None
    text = path.read_text(encoding='utf-8', errors='replace')
    pads = re.findall(r'\(pad "([^"]*)"', text)
    return {'lib_id': lib_id, 'pads': len(pads), 'pad_numbers': pads, 'has_model': '(model ' in text}


def search_stock(libs: Libraries, queries: list[str], package_hint: str = '') -> dict:
    """Symbols whose name matches, then the footprints their own filters (and the package hint) point to."""
    symbols, footprints, seen = [], [], set()
    names = stock_footprint_names(str(libs.footprints))
    for query in queries[:MAX_QUERIES]:
        for lib_id, block in find_symbols(libs.symbols, query.lower(), MAX_STOCK_SYMBOLS):
            if lib_id in seen or query.lower().replace(' ', '') not in lib_id.lower():
                continue
            seen.add(lib_id)
            info = symbol_info(block)
            symbols.append({'lib_id': lib_id, 'pin_count': info['pin_count'], 'pins': info['pins'],
                            'description': property_value(block, 'Description')[:160]})
            filters = [item for item in property_value(block, 'ki_fp_filters').split() if item]
            default = property_value(block, 'Footprint')
            wanted = [default] if default and ':' in default else []
            wanted += [lib for lib, name in names if any(fnmatch(name, pattern.lower()) for pattern in filters)]
            for footprint_id in dict.fromkeys(wanted):
                found = stock_footprint(libs, footprint_id)
                if found and not any(item['lib_id'] == footprint_id for item in footprints):
                    footprints.append({**found, 'for_symbol': lib_id})
    if package_hint:
        term = package_hint.lower()
        ranked = sorted(((score(term, name), lib_id) for lib_id, name in names), reverse=True)[:MAX_STOCK_FOOTPRINTS]
        for points, footprint_id in ranked:
            found = stock_footprint(libs, footprint_id) if points > 0 else None
            if found and not any(item['lib_id'] == footprint_id for item in footprints):
                footprints.append({**found, 'for_symbol': ''})
    return {'symbols': symbols, 'footprints': footprints[:MAX_STOCK_FOOTPRINTS * 2]}


def lcsc_results(fetcher: Fetcher, query: str) -> list[dict]:
    """(LCSC number, manufacturer part, package) of the parts EasyEDA lists for a type number."""
    if LCSC_ID.fullmatch(query.strip()):
        return [{'lcsc': query.strip().upper(), 'title': query.strip().upper()}]
    body = fetcher.post_form(EASYEDA_SEARCH, {'type': 3, 'doctype[]': 2, 'version': '6.5.51', 'wd': query,
                                              'uid': EASYEDA_LIBRARY_UID})
    try:
        lists = json.loads(body)['result']['lists']['lcsc']
    except (ValueError, KeyError, TypeError):
        return []
    found = []
    for item in lists:
        supplier = item.get('szlcsc')
        number = supplier.get('number') if isinstance(supplier, dict) else item.get('lcsc')
        if isinstance(number, str) and LCSC_ID.fullmatch(number):
            parameters = ((item.get('dataStr') or {}).get('head') or {}).get('c_para') or {}
            found.append({'lcsc': number.upper(), 'title': str(item.get('title') or number),
                          'package': str(parameters.get('package') or '')})
    return found


def download_component(fetcher: Fetcher, store: PartStore, lcsc_id: str, title: str) -> tuple[list[dict], list[str]]:
    """Fetch one EasyEDA component and stage its footprint and 3D model (when it has one)."""
    body = fetcher.get(EASYEDA_COMPONENT.format(url_quote(lcsc_id)))
    try:
        result = json.loads(body)['result']
        converted = convert_footprint(result['packageDetail']['dataStr'], lcsc_id, title)
    except (ValueError, KeyError, TypeError, ConversionError) as error:
        raise PartError(f'{lcsc_id}: no usable footprint ({error})')
    source = f'EasyEDA / LCSC {lcsc_id} ({title})'
    info = footprint_info(converted.text)
    notes = [f'{lcsc_id}: {note}' for note in converted.notes]
    model_part = ''
    if converted.model_uuid:
        try:
            data = fetcher.get(EASYEDA_STEP.format(converted.model_uuid), MAX_MODEL_BYTES)
            if sniff_kind(data) != 'step':
                raise PartError('not a STEP file')
            model_part = store.save(data, 'model', converted.name, extension='step', source=source,
                                    attribution=ATTRIBUTION, offset=list(converted.model_offset),
                                    rotate=list(converted.model_rotate),
                                    summary=f'3D model (STEP, {len(data) // 1024} kB)')
        except (FetchError, PartError) as error:
            notes.append(f'{lcsc_id}: no 3D model ({error})')
    part_id = store.save(converted.text.encode('utf-8'), 'footprint', converted.name, source=source,
                         attribution=ATTRIBUTION, model_part=model_part, **{k: v for k, v in info.items()
                                                                            if k != 'summary'},
                         summary=info['summary'])
    staged = [{'part_id': part_id, **store.meta(part_id)}]
    if model_part:
        staged.append({'part_id': model_part, **store.meta(model_part)})
    return staged, notes


def search_easyeda(fetcher: Fetcher, store: PartStore, queries: list[str]) -> tuple[list[dict], list[str]]:
    parts, notes, seen = [], [], set()
    for query in queries[:MAX_QUERIES]:
        try:
            found = lcsc_results(fetcher, query)
        except FetchError as error:
            notes.append(f'EasyEDA search for {query!r} failed: {error}')
            continue
        if not found:
            notes.append(f'EasyEDA has nothing for {query!r}')
        for item in found:
            if item['lcsc'] in seen or len(seen) >= MAX_DOWNLOADS:
                continue
            seen.add(item['lcsc'])
            try:
                staged, more = download_component(fetcher, store, item['lcsc'], item['title'])
            except (FetchError, PartError) as error:
                notes.append(f'{item["lcsc"]}: {error}')
                continue
            parts += staged
            notes += more
    return parts, notes


def format_parts(stock: dict | None, parts: list[dict], notes: list[str] | None = None) -> str:
    """The candidate tables the planner sees; staged parts get short refs (p1, p2...) it can use in commands."""
    lines = []
    if stock and stock['symbols']:
        lines.append('KiCad library symbols that match (use LIB:SYMBOL in add_component; they cannot be imported):')
        lines += [f"- {item['lib_id']} ({item['pin_count']} pins) {item['description']}" for item in stock['symbols']]
    if stock and stock['footprints']:
        lines.append('KiCad library footprints that match (use LIB:FOOTPRINT in add_component or set_footprint; '
                     'those marked 3D already carry their 3D model):')
        lines += [f"- {item['lib_id']} ({item['pads']} pads{', 3D' if item['has_model'] else ''})"
                  + (f" fits {item['for_symbol']}" if item['for_symbol'] else '') for item in stock['footprints']]
    if parts:
        lines.append('Staged parts (downloaded or imported by the user; nothing is in the project until the matching '
                     'import command is approved):')
        by_id = {part['part_id']: part for part in parts}
        for part in parts:
            extra = ''
            linked = by_id.get(part.get('model_part') or '')
            if linked:
                extra = f', with its 3D model {linked["ref"]}'
            lines.append(f"- {part['ref']} {part['kind']} {part['name']} from {part.get('source', 'upload')}: "
                         f"{part.get('summary', '')}{extra}")
    lines += [f'Note: {note}' for note in (notes or [])]
    return '\n'.join(lines)


def project_library_help(project_dir: Path) -> str:
    """What earlier imports already put in the project's own libraries, so later requests can use it."""
    lines = []
    folder = project_dir / FOOTPRINT_FOLDER
    names = sorted(path.stem for path in folder.glob('*.kicad_mod'))[:30] if folder.is_dir() else []
    if names:
        lines.append(f'Footprints already imported in this project (use as {FOOTPRINT_LIBRARY}:NAME): '
                     + ', '.join(names))
    symbols = project_dir / SYMBOL_FILE
    if symbols.is_file():
        found = re.findall(r'^\t\(symbol "([^"]+)"', symbols.read_text(encoding='utf-8', errors='replace'), re.M)
        if found:
            lines.append(f'Symbols already imported in this project (use as {SYMBOL_LIBRARY}:NAME): '
                         + ', '.join(found[:30]))
    return '\n'.join(lines)


def assign_refs(parts: list[dict]) -> list[dict]:
    return [{**part, 'ref': f'p{number}'} for number, part in enumerate(parts, start=1)]


def clean_queries(values: list[str]) -> list[str]:
    queries = []
    for value in values:
        query = re.sub(r'[^A-Za-z0-9_.+\-/ ]+', '', value).strip()[:60]
        if len(query) >= 3 and query.lower() not in (item.lower() for item in queries):
            queries.append(query)
    return queries[:MAX_QUERIES]
