from decimal import Decimal
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase

from kicad_workflow import describe_sheets
from schematic_actions import Action, Libraries, build_edits, parse_instances
from schematic_hierarchy import MAX_SHEETS, Sheet, hierarchy_digest, load_hierarchy, parse_sheet_symbols
from sheet_render import render_sheet, render_sheet_pin
from test_schematic_actions import RESISTOR, inventory
from test_schematic_moves import part, sheet

ROOT = sheet(part('R1', 50.8, 66.04))
INV = inventory(('/SIG', ['R1.1']), ('unconnected-(R1-Pad2)', ['R1.2']))


def sheets_for(text=ROOT):
    return {'/': Sheet('/', 'root.kicad_sch', text, 'root-id')}


class SheetCase(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder = Path(self.temp.name, 'symbols')
        folder.mkdir()
        (folder / 'Device.kicad_sym').write_text('(kicad_symbol_lib\n\t' + RESISTOR.format(name='R') + '\n)\n',
                                                 encoding='utf-8')
        self.libs = Libraries(folder, Path(self.temp.name, 'footprints'))

    def edit(self, *actions, text=ROOT, inv=INV, existing=()):
        return build_edits(list(actions), text, inv, self.libs, 'demo', sheets_for(text), set(existing))


def add_sheet(name='PSU', file='psu.kicad_sch', x='', y=''):
    return Action(kind='add_sheet', reference=name, value=file, x=x, y=y)


def sheet_pin(sheet_name, pin, shape):
    return Action(kind='add_sheet_pin', reference=sheet_name, field_name=pin, value=shape)


def enter(target):
    return Action(kind='select_sheet', value=target)


class AddSheetTest(SheetCase):
    def test_a_sheet_symbol_is_drawn_and_an_empty_page_is_created(self):
        built = self.edit(add_sheet())

        self.assertEqual(built.errors, [])
        self.assertEqual(built.created, ['psu.kicad_sch'])
        self.assertEqual(set(built.files), {'root.kicad_sch', 'psu.kicad_sch'})
        symbols = parse_sheet_symbols(built.files['root.kicad_sch'])
        self.assertEqual([(item['name'], item['file'], item['x'], item['y']) for item in symbols],
                         [('PSU', 'psu.kicad_sch', '25.4', '12.7')])
        self.assertIn('(path "/root-id"\n\t\t\t\t\t(page "2")', built.files['root.kicad_sch'])
        self.assertIn('(project "demo"', built.files['root.kicad_sch'])
        child = built.files['psu.kicad_sch']
        self.assertTrue(child.startswith('(kicad_sch\n\t(version 20261130)'))
        self.assertIn('(lib_symbols)', child)
        self.assertIn('(paper "A4")', child)

    def test_the_new_page_has_its_own_identifier(self):
        built = self.edit(add_sheet(), add_sheet('PSU2', 'psu2.kicad_sch'))

        first = re.search(r'\(uuid "([^"]+)"\)', built.files['psu.kicad_sch']).group(1)
        second = re.search(r'\(uuid "([^"]+)"\)', built.files['psu2.kicad_sch']).group(1)
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, 'root-id')

    def test_sheets_line_up_along_the_top_and_can_be_placed(self):
        built = self.edit(add_sheet(), add_sheet('PSU2', 'psu2.kicad_sch'),
                          add_sheet('PSU3', 'psu3.kicad_sch', '100', '100'))

        positions = {item['name']: (item['x'], item['y']) for item in parse_sheet_symbols(built.files['root.kicad_sch'])}
        self.assertEqual(positions, {'PSU': ('25.4', '12.7'), 'PSU2': ('88.9', '12.7'), 'PSU3': ('100.33', '100.33')})

    def test_names_files_and_places_are_checked(self):
        cases = {
            'bad name': (add_sheet('my sheet'), 'letters, digits'),
            'bad file': (add_sheet('A', '../x.kicad_sch'), 'must look like'),
            'wrong extension': (add_sheet('A', 'x.txt'), 'must look like'),
            'off the page': (add_sheet('A', 'a.kicad_sch', '290', '5'), 'leave the page'),
        }
        for name, (action, message) in cases.items():
            with self.subTest(name):
                self.assertIn(message, self.edit(action).errors[0])
        self.assertIn('already exists on this page', self.edit(add_sheet(), add_sheet(file='other.kicad_sch')).errors[0])
        self.assertIn('already exists; choose', self.edit(add_sheet(), add_sheet('B')).errors[0])
        self.assertIn('already exists; choose', self.edit(add_sheet(), existing=['psu.kicad_sch']).errors[0])

    def test_the_new_page_follows_the_line_endings_of_the_design(self):
        built = self.edit(add_sheet(), text=ROOT.replace('\n', '\r\n'))

        self.assertNotRegex(built.files['psu.kicad_sch'], r'(?<!\r)\n')
        self.assertNotRegex(built.files['root.kicad_sch'], r'(?<!\r)\n')


class SheetPinTest(SheetCase):
    def test_inputs_go_left_and_outputs_right_with_a_matching_label_inside(self):
        built = self.edit(add_sheet(), sheet_pin('PSU', 'VIN', 'input'), sheet_pin('PSU', 'VOUT', 'output'),
                          sheet_pin('PSU', 'EN', 'input'))

        self.assertEqual(built.errors, [])
        pins = {pin['name']: (pin['shape'], pin['x'], pin['y'], pin['angle'])
                for pin in parse_sheet_symbols(built.files['root.kicad_sch'])[0]['pins']}
        self.assertEqual(pins, {'VIN': ('input', '25.4', '15.24', '180'), 'EN': ('input', '25.4', '17.78', '180'),
                                'VOUT': ('output', '55.88', '15.24', '0')})
        child = built.files['psu.kicad_sch']
        self.assertEqual(re.findall(r'\(hierarchical_label "(\w+)"\n\t\t\(shape (\w+)\)', child),
                         [('VIN', 'input'), ('VOUT', 'output'), ('EN', 'input')])

    def test_the_sheet_grows_to_hold_its_pins(self):
        pins = [sheet_pin('PSU', f'P{number}', 'input') for number in range(12)]

        built = self.edit(add_sheet(), *pins)

        self.assertEqual(built.errors, [])
        symbol = parse_sheet_symbols(built.files['root.kicad_sch'])[0]
        self.assertEqual(Decimal(symbol['height']), Decimal('33.02'))
        self.assertEqual(len(symbol['pins']), 12)
        self.assertIn('(at 25.4 46.3046 0)', built.files['root.kicad_sch'].split('Sheetfile')[1])

    def test_pins_are_checked(self):
        cases = {
            'bad type': (sheet_pin('PSU', 'X', 'sideways'), 'pin type must be one of'),
            'bad name': (sheet_pin('PSU', 'my pin', 'input'), 'pin name may only contain'),
            'unknown sheet': (sheet_pin('NOPE', 'X', 'input'), 'no sheet named NOPE'),
        }
        for name, (action, message) in cases.items():
            with self.subTest(name):
                self.assertIn(message, self.edit(add_sheet(), action).errors[0])
        self.assertIn('already has a pin named X',
                      self.edit(add_sheet(), sheet_pin('PSU', 'X', 'input'), sheet_pin('PSU', 'X', 'output')).errors[0])

    def test_a_refused_pin_leaves_no_trace_in_either_file(self):
        built = self.edit(add_sheet(), sheet_pin('PSU', 'X', 'sideways'))

        self.assertEqual(len(built.errors), 1)
        self.assertNotIn('hierarchical_label', built.files['psu.kicad_sch'])
        self.assertEqual(parse_sheet_symbols(built.files['root.kicad_sch'])[0]['pins'], [])


class InsideSheetTest(SheetCase):
    def setUp(self):
        super().setUp()
        self.base = (add_sheet(), sheet_pin('PSU', 'VIN', 'input'), sheet_pin('PSU', 'VOUT', 'output'), enter('PSU'))

    def test_parts_added_inside_a_sheet_live_in_its_file_with_the_full_sheet_path(self):
        built = self.edit(*self.base, Action(kind='add_component', reference='R2', lib_id='Device:R', value='1k'))

        self.assertEqual(built.errors, [])
        sheet_uuid = parse_sheet_symbols(built.files['root.kicad_sch'])[0]['uuid']
        child = built.files['psu.kicad_sch']
        self.assertEqual([item['reference'] for item in parse_instances(child)], ['R2'])
        self.assertIn(f'(path "/root-id/{sheet_uuid}"', child)
        self.assertNotIn('"R2"', built.files['root.kicad_sch'])

    def test_references_are_unique_over_the_whole_design(self):
        built = self.edit(*self.base, Action(kind='add_component', reference='R1', lib_id='Device:R'))

        self.assertIn('R1 already exists', built.errors[0])

    def test_a_part_of_another_sheet_must_be_reached_through_its_sheet(self):
        built = self.edit(*self.base, Action(kind='add_component', reference='R2', lib_id='Device:R'), enter('/'),
                          Action(kind='set_field', reference='R2', field_name='Value', value='2k'))

        self.assertIn('R2 is on sheet /PSU; use "in PSU" first', built.errors[0])

    def test_parts_of_the_top_sheet_are_not_reachable_from_inside(self):
        built = self.edit(*self.base, Action(kind='set_field', reference='R1', field_name='Value', value='2k'))

        self.assertIn('R1 is on sheet /; use "in /" first', built.errors[0])

    def test_new_parts_in_each_sheet_start_their_own_grid(self):
        built = self.edit(*self.base, Action(kind='add_component', reference='R2', lib_id='Device:R'), enter('/'),
                          Action(kind='add_component', reference='R3', lib_id='Device:R'))

        self.assertEqual(built.errors, [])
        child = {item['reference']: item for item in parse_instances(built.files['psu.kicad_sch'])}
        top = {item['reference']: item for item in parse_instances(built.files['root.kicad_sch'])}
        self.assertEqual((child['R2']['x'], child['R2']['y']), (Decimal('76.2'), Decimal('50.8')))
        self.assertEqual((top['R3']['x'], top['R3']['y']), (Decimal('76.2'), Decimal('50.8')))

    def test_a_net_named_like_the_pin_brings_the_hierarchical_label_onto_the_pin(self):
        built = self.edit(*self.base, Action(kind='add_component', reference='R2', lib_id='Device:R'),
                          Action(kind='connect_pins', pin_a='R2.1', net='VIN'),
                          Action(kind='connect_pins', pin_a='R2.2', net='VOUT'))

        self.assertEqual(built.errors, [])
        child = built.files['psu.kicad_sch']
        self.assertEqual(child.count('(hierarchical_label "VIN"'), 1)
        self.assertNotIn('(label "VIN"', child)
        self.assertRegex(child, r'\(hierarchical_label "VIN"\n\t\t\(shape input\)\n\t\t\(at 76.2 46.99 0\)')
        self.assertRegex(child, r'\(hierarchical_label "VOUT"\n\t\t\(shape output\)\n\t\t\(at 76.2 54.61 0\)')

    def test_other_pins_on_the_same_net_get_ordinary_labels(self):
        built = self.edit(*self.base, Action(kind='add_component', reference='R2', lib_id='Device:R'),
                          Action(kind='add_component', reference='R4', lib_id='Device:R'),
                          Action(kind='connect_pins', pin_a='R2.1', net='VIN'),
                          Action(kind='connect_pins', pin_a='R4.1', net='VIN'))

        child = built.files['psu.kicad_sch']
        self.assertEqual(child.count('(hierarchical_label "VIN"'), 1)
        self.assertEqual(child.count('(label "VIN"'), 1)

    def test_pins_of_the_sheet_are_connected_from_the_parent(self):
        built = self.edit(*self.base, enter('/'),
                          Action(kind='connect_pins', pin_a='PSU/VOUT', pin_b='R1.2'))

        self.assertEqual(built.errors, [])
        root = built.files['root.kicad_sch']
        self.assertIn('(label "PSU_VOUT-R1_2"\n\t\t(at 55.88 15.24 0)', root)
        self.assertIn('(label "PSU_VOUT-R1_2"\n\t\t(at 50.8 69.85 0)', root)

    def test_a_sheet_pin_can_be_tied_to_a_named_net(self):
        built = self.edit(*self.base, enter('/'), Action(kind='connect_pins', pin_a='PSU/VIN', net='RAW'))

        self.assertIn('(label "RAW"\n\t\t(at 25.4 15.24 0)', built.files['root.kicad_sch'])

    def test_sheet_pins_are_looked_up_by_name(self):
        built = self.edit(*self.base, enter('/'), Action(kind='connect_pins', pin_a='PSU/NOPE', net='X'))

        self.assertIn('has no pin NOPE; its pins are VIN, VOUT', built.errors[0])

    def test_a_sheet_pin_with_something_on_it_is_left_alone(self):
        built = self.edit(*self.base, enter('/'), Action(kind='connect_pins', pin_a='PSU/VIN', net='A'),
                          Action(kind='connect_pins', pin_a='PSU/VIN', net='B'))

        self.assertEqual(len(built.errors), 1)

    def test_moving_between_sheets_is_checked(self):
        for action, message in ((enter('..'), 'already on the top sheet'), (enter('NOPE'), 'no sheet named NOPE')):
            with self.subTest(target=action.value):
                self.assertIn(message, self.edit(action).errors[0])
        built = self.edit(*self.base, enter('..'), enter('PSU'), enter('/'))
        self.assertEqual(built.errors, [])

    def test_a_shared_sheet_file_cannot_be_entered(self):
        child_text = sheet()
        symbol = ('\t(sheet\n\t\t(at 25.4 12.7)\n\t\t(size 30.48 25.4)\n\t\t(uuid "s1")\n'
                  '\t\t(property "Sheetname" "A"\n\t\t\t(at 0 0 0)\n\t\t)\n'
                  '\t\t(property "Sheetfile" "c.kicad_sch"\n\t\t\t(at 0 0 0)\n\t\t)\n\t)\n')
        sheets = {'/': Sheet('/', 'root.kicad_sch', sheet(symbol), 'root-id'),
                  '/A': Sheet('/A', 'c.kicad_sch', child_text, 'root-id/s1', shared=True)}

        built = build_edits([enter('A')], sheet(symbol), INV, self.libs, 'demo', sheets)

        self.assertIn('shares its file with other sheets', built.errors[0])


def sheet_symbol(name, file, uuid, pins=()):
    block = render_sheet(name, file, '25.4', '12.7', '30.48', '25.4', uuid, 'demo', 'root-id', '2', '12', '40')
    anchor = block.rfind('\n\t\t(instances')
    return block[:anchor + 1] + ''.join(render_sheet_pin(*pin) for pin in pins) + block[anchor + 1:]


class HierarchyLoaderTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def write(self, name, text):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode('utf-8'))
        return path

    def project(self, *symbols):
        return self.write('root.kicad_sch', sheet(*symbols))

    def test_the_whole_design_is_found_with_its_identifier_paths(self):
        root = self.project(sheet_symbol('PSU', 'psu.kicad_sch', 'aaa', [('VIN', 'input', '25.4', '15.24', '180')]))
        self.write('psu.kicad_sch', sheet(sheet_symbol('FILTER', 'filter.kicad_sch', 'bbb')))
        self.write('filter.kicad_sch', sheet())

        sheets = load_hierarchy(root)

        self.assertEqual(list(sheets), ['/', '/PSU', '/PSU/FILTER'])
        self.assertEqual([sheet.uuid_path for sheet in sheets.values()], ['root-id', 'root-id/aaa', 'root-id/aaa/bbb'])
        self.assertEqual(sheets['/'].symbols[0]['pins'][0]['name'], 'VIN')
        self.assertFalse(any(sheet.shared for sheet in sheets.values()))

    def test_a_file_used_by_two_sheets_is_marked_shared(self):
        root = self.project(sheet_symbol('A', 'c.kicad_sch', 'aaa'), sheet_symbol('B', 'c.kicad_sch', 'bbb'))
        self.write('c.kicad_sch', sheet())

        sheets = load_hierarchy(root)

        self.assertTrue(sheets['/A'].shared and sheets['/B'].shared)
        self.assertFalse(sheets['/'].shared)

    def test_files_outside_the_project_or_missing_are_not_followed(self):
        root = self.project(sheet_symbol('UP', '../outside.kicad_sch', 'a1'), sheet_symbol('ABS', '/etc/x.kicad_sch', 'a2'),
                            sheet_symbol('WIN', 'C:\\x.kicad_sch', 'a3'), sheet_symbol('GONE', 'gone.kicad_sch', 'a4'),
                            sheet_symbol('TXT', 'notes.txt', 'a5'), sheet_symbol('HID', '.secret.kicad_sch', 'a6'))
        self.write('../outside.kicad_sch', sheet())
        self.write('notes.txt', 'x')
        self.write('.secret.kicad_sch', sheet())

        self.assertEqual(list(load_hierarchy(root)), ['/'])

    def test_a_sheet_that_includes_itself_cannot_loop_forever(self):
        root = self.project(sheet_symbol('LOOP', 'root.kicad_sch', 'a1'))

        sheets = load_hierarchy(root)

        self.assertLessEqual(len(sheets), MAX_SHEETS)
        self.assertTrue(all(sheet.shared for path, sheet in sheets.items() if path != '/') or len(sheets) > 1)

    def test_the_digest_changes_when_any_sheet_changes(self):
        root = self.project(sheet_symbol('PSU', 'psu.kicad_sch', 'aaa'))
        child = self.write('psu.kicad_sch', sheet())
        before = hierarchy_digest(root)

        self.assertEqual(hierarchy_digest(root), before)
        child.write_bytes(child.read_bytes() + b'\n')
        self.assertNotEqual(hierarchy_digest(root), before)

    def test_crlf_files_are_read_without_losing_their_line_endings(self):
        root = self.project()
        root.write_bytes(root.read_bytes().replace(b'\n', b'\r\n'))

        self.assertIn('\r\n', load_hierarchy(root)['/'].text)

    def test_the_prompt_lists_every_sheet_with_its_pins(self):
        root = self.project(sheet_symbol('PSU', 'psu.kicad_sch', 'aaa',
                                         [('VIN', 'input', '25.4', '15.24', '180'), ('VOUT', 'output', '55.88', '15.24', '0')]))
        self.write('psu.kicad_sch', sheet())

        lines = describe_sheets(load_hierarchy(root))

        self.assertEqual(lines, ['/ (root.kicad_sch, the top sheet)', '/PSU (psu.kicad_sch) pins: VIN input, VOUT output'])
