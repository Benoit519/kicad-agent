"""S-expression reader and writer for KiCad board and footprint files.

Parsed nodes remember their text span, so an edit can replace exactly one node of a large board and leave
every other byte (filled zones included) untouched.
"""
from dataclasses import dataclass, field
from decimal import Decimal
import re
from typing import Iterator

TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([()])|([^\s()"]+)')


class Str(str):
    """A quoted string; the value is the raw text between the quotes, escapes untouched."""
    __slots__ = ()


@dataclass
class Node:
    head: str = ''
    items: list = field(default_factory=list)
    start: int = 0
    end: int = 0

    def nodes(self, head: str | None = None) -> Iterator['Node']:
        for item in self.items:
            if isinstance(item, Node) and (head is None or item.head == head):
                yield item

    def first(self, head: str) -> 'Node | None':
        return next(self.nodes(head), None)

    def atoms(self) -> list[str]:
        return [item for item in self.items if not isinstance(item, Node)]

    def atom(self, index: int = 0, default: str = '') -> str:
        atoms = self.atoms()
        return str(atoms[index]) if index < len(atoms) else default

    def remove(self, head: str) -> None:
        self.items = [item for item in self.items if not (isinstance(item, Node) and item.head == head)]


def N(head: str, *items) -> Node:
    return Node(head, [item for item in items if item is not None])


def quote(value: str) -> Str:
    return Str(value.replace('\\', '\\\\').replace('"', '\\"'))


def unquote(value: str) -> str:
    return re.sub(r'\\(.)', r'\1', value)


def parse_node(text: str, start: int = 0, end: int | None = None) -> Node:
    """Parse the one list that begins at text[start] (a '(')."""
    stack: list[Node] = []
    for found in TOKEN.finditer(text, start, len(text) if end is None else end):
        quoted, paren, atom = found.groups()
        if paren == '(':
            stack.append(Node('', [], found.start(), 0))
            continue
        if paren == ')':
            if not stack:
                raise ValueError('unbalanced parenthesis')
            node = stack.pop()
            node.end = found.end()
            if not stack:
                return node
            stack[-1].items.append(node)
            continue
        if not stack:
            raise ValueError('text outside any list')
        token = Str(quoted) if quoted is not None else atom
        top = stack[-1]
        if not top.head and not top.items and quoted is None:
            top.head = token
        else:
            top.items.append(token)
    raise ValueError('unterminated list')


def top_blocks(text: str) -> list[tuple[str, int, int]]:
    """(head, start, end) of every list directly inside the root list of a board file."""
    blocks: list[tuple[str, int, int]] = []
    depth = 0
    start = -1
    wait_head = False
    head = ''
    for found in TOKEN.finditer(text):
        quoted, paren, atom = found.groups()
        if paren == '(':
            depth += 1
            if depth == 2:
                start, wait_head, head = found.start(), True, ''
        elif paren == ')':
            depth -= 1
            if depth == 1:
                blocks.append((head, start, found.end()))
            elif depth < 1:
                break
        elif wait_head and depth == 2:
            head, wait_head = quoted if quoted is not None else atom, False
    if depth > 1:
        raise ValueError('unterminated board file')
    return blocks


def dump_atom(item) -> str:
    return f'"{item}"' if isinstance(item, Str) else str(item)


def dump(node: Node, indent: int = 0) -> str:
    """KiCad-like layout: leading atoms on the head line, every sub-list on its own indented line."""
    atoms_only = not any(isinstance(item, Node) for item in node.items)
    if atoms_only or node.head == 'pts':
        body = ' '.join(dump(item) if isinstance(item, Node) else dump_atom(item) for item in node.items)
        return f'({node.head}{" " + body if body else ""})'
    pad = '\t' * (indent + 1)
    lines = [f'({node.head}']
    inline = True
    for item in node.items:
        if isinstance(item, Node):
            inline = False
            lines.append('\n' + pad + dump(item, indent + 1))
        elif inline:
            lines[0] += ' ' + dump_atom(item)
        else:
            lines.append('\n' + pad + dump_atom(item))
    return ''.join(lines) + '\n' + '\t' * indent + ')'


def num(value) -> str:
    """A millimetre or angle value with at most six decimals and no trailing zeros."""
    text = format(Decimal(str(value)).quantize(Decimal('0.000001')), 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return '0' if text in ('', '-0') else text


def splice(text: str, edits: list[tuple[int, int, str]]) -> str:
    """Apply (start, end, replacement) edits that do not overlap."""
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text
