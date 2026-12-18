import re
from uuid import uuid4

EFFECTS = '(effects\n{i}\t(font\n{i}\t\t(size 1.27 1.27)\n{i}\t)\n{i}\t(justify {justify})\n{i})'


def effects(indent: str, justify: str) -> str:
    return EFFECTS.format(i=indent, justify=justify)


def new_sheet_text(root_text: str) -> str:
    """An empty page written the way the design's own root page is, so KiCad reads it without upgrading."""
    version = re.search(r'\(version (\d+)\)', root_text)
    generator_version = re.search(r'\(generator_version "([^"]*)"\)', root_text)
    paper = re.search(r'\(paper [^\n]*\)', root_text)
    return (
        '(kicad_sch\n'
        f'\t(version {version.group(1) if version else "20261130"})\n'
        '\t(generator "eeschema")\n'
        f'\t(generator_version "{generator_version.group(1) if generator_version else "11.0"}")\n'
        f'\t(uuid "{uuid4()}")\n'
        f'\t{paper.group(0) if paper else "(paper \"A4\")"}\n'
        '\t(lib_symbols)\n'
        '\t(sheet_instances\n\t\t(path "/"\n\t\t\t(page "1")\n\t\t)\n\t)\n'
        '\t(embedded_fonts no)\n)\n'
    )


def render_sheet(name: str, file: str, x: str, y: str, width: str, height: str, sheet_uuid: str, project: str,
                 parent_path: str, page: str, above: str, below: str) -> str:
    return (
        f'\t(sheet\n\t\t(at {x} {y})\n\t\t(size {width} {height})\n\t\t(exclude_from_sim no)\n\t\t(in_bom yes)\n'
        '\t\t(on_board yes)\n\t\t(dnp no)\n\t\t(fields_autoplaced yes)\n'
        '\t\t(stroke\n\t\t\t(width 0.1524)\n\t\t\t(type solid)\n\t\t)\n'
        '\t\t(fill\n\t\t\t(color 0 0 0 0.0000)\n\t\t)\n'
        f'\t\t(uuid "{sheet_uuid}")\n'
        f'\t\t(property "Sheetname" "{name}"\n\t\t\t(at {x} {above} 0)\n\t\t\t{effects(chr(9) * 3, "left bottom")}\n\t\t)\n'
        f'\t\t(property "Sheetfile" "{file}"\n\t\t\t(at {x} {below} 0)\n\t\t\t{effects(chr(9) * 3, "left top")}\n\t\t)\n'
        f'\t\t(instances\n\t\t\t(project "{project}"\n\t\t\t\t(path "/{parent_path}"\n'
        f'\t\t\t\t\t(page "{page}")\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n'
    )


def render_sheet_pin(name: str, shape: str, x: str, y: str, angle: str) -> str:
    justify = 'left' if angle == '180' else 'right'
    return (
        f'\t\t(pin "{name}" {shape}\n\t\t\t(at {x} {y} {angle})\n\t\t\t(uuid "{uuid4()}")\n'
        f'\t\t\t{effects(chr(9) * 3, justify)}\n\t\t)\n'
    )


def render_hierarchical_label(name: str, shape: str, x: str, y: str, angle: str) -> str:
    justify = 'right' if angle == '180' else 'left'
    return (
        f'\t(hierarchical_label "{name}"\n\t\t(shape {shape})\n\t\t(at {x} {y} {angle})\n'
        f'\t\t{effects(chr(9) * 2, justify)}\n\t\t(uuid "{uuid4()}")\n\t)\n'
    )
