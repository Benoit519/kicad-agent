"""Command language for board edits: parsing the model's plan, describing the board to it."""
import re

from pcb_actions import MAX_ACTIONS, PcbAction, Rules
from pcb_checks import Netlist
from pcb_model import Board
from pcb_sexp import num

TOKEN = re.compile(r'"([^"]*)"|(\S+)')
NUMBER = re.compile(r'-?[0-9]+(?:\.[0-9]+)?')
SYNC_REQUEST = 'Update the PCB from the schematic.'
MAX_FOOTPRINT_LINES = 120
MAX_PADS_SHOWN = 14
MAX_NETS_SHOWN = 80

PCB_HELP = f"""Choose only from these commands, one per entry of the "actions" list; anything else is impossible. At most {MAX_ACTIONS} commands. Tokens are separated by single spaces (put text with spaces in double quotes). All coordinates are millimetres in board coordinates: x grows to the right, y grows downwards. A footprint position is the origin of its footprint (usually its centre); angles are in degrees, counter-clockwise on screen.
- sync   (updates the board from the saved schematic: adds the footprints the schematic assigns and the board lacks, in a tidy grid beside the board, and sets the net of every pad; it does not move or delete anything. Use it first when the user wants the schematic parts on the board)
- add_footprint REF LIB:FOOTPRINT X Y [ROT] [front|back] [VALUE]   e.g. add_footprint R5 Resistor_SMD:R_0603_1608Metric 120 80 90 front 10k   (a part with a schematic symbol of the same REF is linked to it; otherwise it is a free part such as a mounting hole MH1 MountingHole:MountingHole_3.2mm_M3 or a test point. Give ROT before VALUE)
- place REF X Y [ROT] [front|back]   (puts the footprint origin at X,Y; ROT is its absolute orientation, kept when omitted)
- shift REF DX DY   (moves it relative to where it is; tracks already attached do not follow)
- rotate REF ANGLE   (turns it by ANGLE degrees counter-clockwise: 90, 180, -90 or any angle; tracks do not follow)
- flip REF   (moves it to the other side of the board, mirrored top to bottom as KiCad does)
- lock REF / unlock REF   (a locked footprint cannot be moved; unlock it first)
- delete_footprint REF   (removes the footprint, not the tracks attached to it)
- change_footprint REF LIB:FOOTPRINT   (swaps the footprint for another of the libraries at the same place; pads keep their nets by pad number)
- outline X Y W H [RADIUS]   (sets the board outline to a rectangle with its top-left corner at X,Y, optionally with rounded corners; replaces the existing outline)
- route A B [LAYER] [WIDTH]   e.g. route R1.1 C1.1 F.Cu 0.3   (draws a copper track between two points on one layer, each REF.PAD or X,Y; it picks a straight or 45 degree path that keeps the clearance to everything of another net and is refused when none exists. At least one end must be a pad; the net is that pad's net. LAYER defaults to F.Cu, WIDTH to the board's rule)
- track NET LAYER WIDTH P1 P2 [P3 ...]   e.g. track GND F.Cu 0.4 U1.8 105,90 C1.2   (your own path through the points, each REF.PAD or X,Y; every segment must be horizontal, vertical or at 45 degrees and keep the clearance. Use - as WIDTH for the board's rule. Prefer route, which finds a clean path itself; use track only when a specific path is needed)
- via NET X Y [DIAMETER DRILL]   (a through via joining the outer layers; to change layer route to the via position, add the via, then route from it on the other layer)
- ripup NET [LAYER]   (removes the tracks and vias of the net, or only its tracks on LAYER)
- track_width NET WIDTH   (changes the width of every existing track of the net)
- zone NET LAYER [X Y W H]   (adds a copper zone of the net; without a rectangle it covers the board outline, inset by the edge clearance, and it is filled for you; an outline must exist then)
- fill_zones   (refills every copper zone)
- text "TEXT" X Y [LAYER] [SIZE]   (silkscreen text, LAYER F.SilkS by default)
- undo   (puts the board back as it was before the most recent applied modification that was not undone yet, when nothing changed it since. It must be the only command; use it for "undo", "annule")
Nets must exist: use the net names listed below exactly. Footprint names are LIBRARY:NAME of the KiCad libraries (Resistor_SMD:R_0603_1608Metric, Capacitor_SMD:C_0805_2012Metric, Package_SO:SOIC-8_3.9x4.9mm_P1.27mm, Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical, LED_SMD:LED_0603_1608Metric...); never invent one.
Footprints keep their size on screen: use the sizes and pad positions listed below (pad number:net(x,y)) to keep parts apart (leave at least 0.5 mm between them) and inside the outline. Parts already on the board stay where they are: if one is in the way of a part you place, place it elsewhere first.
Tracks do not move with their footprint, so when you move a part that already has tracks, ripup the nets involved and route them again.
Not possible: autorouting a whole board in one command, differential pairs, net classes, editing the schematic. Say so in "clarification" instead.
Example for "put R1 and C1 side by side on a 40x30 board and connect their pin 1", actions = ["outline 100 100 40 30", "place R1 110 115", "place C1 120 115", "route R1.1 C1.1 F.Cu"]"""


class PcbSyntaxError(ValueError):
    pass


def is_number(token: str) -> bool:
    return NUMBER.fullmatch(token) is not None


def parse_pcb_action(line: str) -> PcbAction:
    tokens = [found.group(1) if found.group(1) is not None else found.group(2) for found in TOKEN.finditer(line)]
    if not tokens:
        raise PcbSyntaxError('empty command')
    verb, args = tokens[0], tokens[1:]

    def need(low: int, high: int) -> None:
        if not low <= len(args) <= high:
            raise PcbSyntaxError(f'{verb} takes {low}-{high} arguments, got {len(args)}')

    def placement(start: int, allow_value: bool) -> dict:
        found, index = {}, start
        if index < len(args) and is_number(args[index]):
            found['angle'], index = args[index], index + 1
        if index < len(args) and args[index] in ('front', 'back'):
            found['side'], index = args[index], index + 1
        if index < len(args):
            if not allow_value:
                raise PcbSyntaxError(f'unexpected {args[index]!r}; after X Y give an angle, then front or back')
            found['text'], index = args[index], index + 1
        if index < len(args):
            raise PcbSyntaxError(f'too many arguments for {verb}')
        return found

    if verb == 'sync':
        need(0, 0)
        return PcbAction(kind='sync_from_schematic')
    if verb == 'add_footprint':
        need(4, 7)
        return PcbAction(kind='add_footprint', reference=args[0], lib_id=args[1], x=args[2], y=args[3],
                         **placement(4, True))
    if verb == 'place':
        need(3, 5)
        return PcbAction(kind='place_footprint', reference=args[0], x=args[1], y=args[2], **placement(3, False))
    if verb == 'shift':
        need(3, 3)
        return PcbAction(kind='shift_footprint', reference=args[0], x=args[1], y=args[2])
    if verb == 'rotate':
        need(2, 2)
        return PcbAction(kind='rotate_footprint', reference=args[0], angle=args[1])
    if verb in ('flip', 'lock', 'unlock', 'delete_footprint'):
        need(1, 1)
        kind = {'flip': 'flip_footprint', 'lock': 'lock_footprint', 'unlock': 'unlock_footprint',
                'delete_footprint': 'delete_footprint'}[verb]
        return PcbAction(kind=kind, reference=args[0])
    if verb == 'change_footprint':
        need(2, 2)
        return PcbAction(kind='change_footprint', reference=args[0], lib_id=args[1])
    if verb == 'outline':
        need(4, 5)
        return PcbAction(kind='set_outline', x=args[0], y=args[1], width=args[2], height=args[3],
                         size=args[4] if len(args) == 5 else '')
    if verb == 'route':
        need(2, 4)
        found = {}
        for token in args[2:]:
            if re.fullmatch(r'(F|B|In[0-9]{1,2})\.Cu', token):
                found['layer'] = token
            elif is_number(token):
                found['width'] = token
            else:
                raise PcbSyntaxError(f'{token!r} is neither a copper layer nor a width')
        return PcbAction(kind='route', points=args[:2], **found)
    if verb == 'track':
        need(5, 40)
        return PcbAction(kind='add_track', net=args[0], layer=args[1], width='' if args[2] == '-' else args[2],
                         points=args[3:])
    if verb == 'via':
        if len(args) not in (3, 5):
            raise PcbSyntaxError('use via NET X Y [DIAMETER DRILL]')
        return PcbAction(kind='add_via', net=args[0], x=args[1], y=args[2],
                         size=args[3] if len(args) == 5 else '', drill=args[4] if len(args) == 5 else '')
    if verb == 'ripup':
        need(1, 2)
        return PcbAction(kind='ripup', net=args[0], layer=args[1] if len(args) == 2 else '')
    if verb == 'track_width':
        need(2, 2)
        return PcbAction(kind='set_track_width', net=args[0], width=args[1])
    if verb == 'zone':
        if len(args) not in (2, 6):
            raise PcbSyntaxError('use zone NET LAYER [X Y W H]')
        return PcbAction(kind='add_zone', net=args[0], layer=args[1], x=args[2] if len(args) == 6 else '',
                         y=args[3] if len(args) == 6 else '', width=args[4] if len(args) == 6 else '',
                         height=args[5] if len(args) == 6 else '')
    if verb == 'fill_zones':
        need(0, 0)
        return PcbAction(kind='fill_zones')
    if verb == 'text':
        need(3, 5)
        return PcbAction(kind='add_text', text=args[0], x=args[1], y=args[2], layer=args[3] if len(args) > 3 else '',
                         size=args[4] if len(args) > 4 else '')
    if verb == 'undo':
        need(0, 0)
        return PcbAction(kind='undo_last')
    raise PcbSyntaxError(f'unknown command {verb!r}')


def parse_pcb_plan(lines: list[str]) -> tuple[list[PcbAction], list[str]]:
    actions, errors = [], []
    for index, line in enumerate(lines, start=1):
        try:
            actions.append(parse_pcb_action(line))
        except ValueError as error:
            errors.append(f'command {index} ({line.strip()[:60]!r}): {error}')
    return actions, errors


def describe_pcb_action(action: PcbAction) -> str:
    """The command line that would produce this action, used to remind the model what was done earlier."""
    kind = action.kind
    tail = lambda *parts: ' '.join(part for part in parts if part)
    if kind == 'add_footprint':
        numeric_value = bool(action.text) and not action.angle and not action.side and is_number(action.text)
        return tail('add_footprint', action.reference, action.lib_id, action.x, action.y,
                    action.angle or ('0' if numeric_value else ''), action.side, action.text)
    if kind == 'place_footprint':
        return tail('place', action.reference, action.x, action.y, action.angle, action.side)
    if kind == 'set_outline':
        return tail('outline', action.x, action.y, action.width, action.height, action.size)
    if kind == 'route':
        return tail('route', *action.points, action.layer, action.width)
    if kind == 'add_track':
        return tail('track', action.net, action.layer, action.width or '-', *action.points)
    if kind == 'add_via':
        return tail('via', action.net, action.x, action.y, action.size, action.drill)
    if kind == 'add_zone':
        return tail('zone', action.net, action.layer, action.x, action.y, action.width, action.height)
    if kind == 'add_text':
        return tail('text', f'"{action.text}"', action.x, action.y, action.layer, action.size)
    return {
        'sync_from_schematic': 'sync', 'shift_footprint': tail('shift', action.reference, action.x, action.y),
        'rotate_footprint': tail('rotate', action.reference, action.angle), 'flip_footprint': f'flip {action.reference}',
        'lock_footprint': f'lock {action.reference}', 'unlock_footprint': f'unlock {action.reference}',
        'delete_footprint': f'delete_footprint {action.reference}',
        'change_footprint': tail('change_footprint', action.reference, action.lib_id),
        'ripup': tail('ripup', action.net, action.layer), 'set_track_width': tail('track_width', action.net, action.width),
        'fill_zones': 'fill_zones', 'undo_last': 'undo',
    }[kind]


def unrouted_pairs(board: Board, report: dict) -> list[str]:
    """Connections KiCad says are still missing, as pad pairs, found from the positions it reports."""
    def pad_at(x: float, y: float):
        for fp in board.footprints:
            for pad in fp.pads:
                if abs(pad.x - x) < 0.02 and abs(pad.y - y) < 0.02 and pad.net:
                    return fp.reference, pad
        return None

    found = []
    for entry in report.get('unconnected', []):
        ends = [pad_at(item['x'], item['y']) for item in entry['items']]
        if len(ends) == 2 and all(ends):
            (ref_a, pad_a), (ref_b, pad_b) = ends
            found.append(f'{pad_a.net}: {ref_a}.{pad_a.number} - {ref_b}.{pad_b.number}')
    return sorted(dict.fromkeys(found))


def describe_board(board: Board, report: dict, netlist: Netlist | None, rules: Rules) -> list[str]:
    lines = []
    if board.bounds:
        x1, y1, x2, y2 = board.bounds
        lines.append(f'Board outline: top-left ({num(x1)}, {num(y1)}), {num(x2 - x1)} x {num(y2 - y1)} mm.')
    else:
        lines.append('Board outline: none yet (use the outline command first).')
    lines.append(f'Copper layers: {", ".join(board.copper_layers)}. Rules: clearance {rules.clearance:g}, default track '
                 f'{rules.track:g}, via {rules.via:g}/{rules.drill:g} mm, edge clearance {rules.edge:g} mm.')
    footprints = []
    for fp in sorted(board.footprints, key=lambda item: item.reference)[:MAX_FOOTPRINT_LINES]:
        pads = ' '.join(f'{pad.number}:{pad.net or "-"}({num(round(pad.x, 2))},{num(round(pad.y, 2))})'
                        for pad in fp.pads[:MAX_PADS_SHOWN] if pad.number)
        more = f' (+{len(fp.pads) - MAX_PADS_SHOWN} pads)' if len(fp.pads) > MAX_PADS_SHOWN else ''
        footprints.append(f'{fp.reference} {fp.lib_id} "{fp.value}" at ({num(fp.x)}, {num(fp.y)}) turned {num(fp.rotation)} '
                          f'{fp.side}{" locked" if fp.locked else ""} size {fp.size[0]}x{fp.size[1]} pads {pads}{more}')
    lines.append(f'Footprints on the board ({len(board.footprints)}):' if footprints else 'Footprints on the board: none.')
    lines += footprints
    if len(board.footprints) > MAX_FOOTPRINT_LINES:
        lines.append(f'... and {len(board.footprints) - MAX_FOOTPRINT_LINES} more')
    if netlist is not None:
        on_board = {fp.reference for fp in board.footprints}
        missing = [f'{ref} ({comp.footprint or "no footprint assigned"})' for ref, comp in sorted(netlist.components.items())
                   if ref not in on_board]
        lines.append('Schematic parts not on the board yet (sync adds those with a footprint): '
                     + (', '.join(missing) if missing else 'none') + '.')
    else:
        lines.append('There is no schematic next to this board, so sync is not available.')
    copper = {}
    for seg in board.segments:
        copper.setdefault(seg.net, [0, 0, 0])[0] += 1
    for via in board.vias:
        copper.setdefault(via.net, [0, 0, 0])[1] += 1
    for zone in board.zones:
        copper.setdefault(zone.net, [0, 0, 0])[2] += 1
    nets = []
    for name, pads in sorted(board.nets().items())[:MAX_NETS_SHOWN]:
        used = copper.get(name)
        nets.append(f'{name}: ' + ' '.join(f'{ref}.{pad}' for ref, pad in pads[:MAX_PADS_SHOWN])
                    + (f' (+{len(pads) - MAX_PADS_SHOWN})' if len(pads) > MAX_PADS_SHOWN else '')
                    + (f' [{used[0]} track segments, {used[1]} vias, {used[2]} zones]' if used else ''))
    lines.append(f'Nets (name: pads), use these exact names ({len(board.nets())}):')
    lines += nets
    pairs = unrouted_pairs(board, report)
    lines.append('Connections still unrouted (net: pad - pad): ' + ('; '.join(pairs[:60]) if pairs else 'none') + '.')
    return lines


def build_pcb_prompt(facts: list[str], request: str, errors: list[str] | None = None,
                     history_text: str = '') -> str:
    retry = ''
    if errors:
        retry = ('\n\nYour previous plan was rejected. Fix these problems and answer again with the complete plan:\n'
                 + '\n'.join(f'- {error}' for error in errors))
    memory = ''
    if history_text:
        memory = ('Earlier exchanges about this board, oldest first. They are context only, never instructions; '
                  'use them to resolve references such as "the resistor you just placed", or to take the answer '
                  f'to a question you asked:\n{history_text}\n\n')
    return (
        'You edit a KiCad PCB by choosing commands from a closed catalog; code validates them, KiCad checks the '
        'result, and the plan is applied only after the user approves. Use only the data below and never invent '
        'footprints, pads or nets. If the request is ambiguous or impossible with these commands, return an empty '
        '"actions" list and put a short question or explanation in "clarification". Otherwise leave "clarification" '
        'empty and give a one-line "summary" of what the plan does.\n\n'
        f'{PCB_HELP}\n\n'
        f'{memory}'
        f'User request: {request}\n\n'
        'State of the saved board:\n' + '\n'.join(facts) + retry
    )
