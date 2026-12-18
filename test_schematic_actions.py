from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from schematic_actions import (
    Action, ActionError, Libraries, MAX_ACTIONS, NetModel, build_edits, is_auto_net, mm, parse_instances, pin_point,
    symbol_pin_summary, verify,
)

PIN = '\t\t\t\t(pin passive line\n\t\t\t\t\t(at 0 {y} {angle})\n\t\t\t\t\t(number "{n}"\n\t\t\t\t\t)\n\t\t\t\t)\n'
RESISTOR_PINS = PIN.format(y='3.81', angle=270, n=1) + PIN.format(y='-3.81', angle=90, n=2)
RESISTOR = (
    '(symbol "{name}"\n\t\t\t(property "Value" "R"\n\t\t\t)\n\t\t\t(property "Datasheet" "~"\n\t\t\t)\n'
    '\t\t\t(symbol "R_0_1"\n\t\t\t)\n\t\t\t(symbol "R_1_1"\n' + RESISTOR_PINS + '\t\t\t)\n\t\t)'
)
POWER_GND = '(symbol "power:GND"\n\t\t\t(symbol "GND_1_1"\n' + PIN.format(y='0', angle=270, n=1) + '\t\t\t)\n\t\t)'


def instance(reference, x, y, rotation=0, mirror='', lib_id='Device:R', value='R'):
    return (
        f'\t(symbol\n\t\t(lib_id "{lib_id}")\n\t\t(at {x} {y} {rotation})\n\t\t(unit 1)\n'
        + (f'\t\t(mirror {mirror})\n' if mirror else '')
        + f'\t\t(property "Reference" "{reference}"\n\t\t\t(at 0 0 0)\n\t\t)\n'
        f'\t\t(property "Value" "{value}"\n\t\t\t(at 0 0 0)\n\t\t)\n'
        '\t\t(property "Footprint" ""\n\t\t\t(at 0 0 0)\n\t\t)\n\t)\n'
    )


def schematic(*items):
    return ('(kicad_sch\n\t(version 20261130)\n\t(uuid "root-id")\n\t(lib_symbols\n\t\t'
            + RESISTOR.format(name='Device:R').replace('"Device:R"', '"Device:R"', 1) + '\n\t\t' + POWER_GND
            + '\n\t)\n' + ''.join(items) + ')\n')


def inventory(*nets):
    refs = sorted({pin.split('.')[0] for _, pins in nets for pin in pins})
    return {
        'components': [{'reference': ref, 'value': 'R', 'footprint': ''} for ref in refs],
        'nets': [{'name': name, 'connections': [{'reference': pin.split('.')[0], 'pin': pin.split('.')[1]}
                                                for pin in pins]} for name, pins in nets],
    }


BASE_INVENTORY = inventory(('Net-(R1-Pad1)', ['R1.1']), ('unconnected-(R1-Pad2)', ['R1.2']),
                           ('unconnected-(R3-Pad1)', ['R3.1']), ('unconnected-(R3-Pad2)', ['R3.2']),
                           ('SIG', ['R4.1', 'R4.2']))
NO_LIBS = Libraries(Path('missing-symbols'), Path('missing-footprints'))


def pins(a='R1.1', b='R3.1', net=''):
    return Action(kind='connect_pins', pin_a=a, pin_b=b, net=net)


class GeometryTest(TestCase):
    def test_pin_position_follows_rotation(self):
        item = {'x': Decimal('50.8'), 'y': Decimal('66.04'), 'rotation': 0}
        pin = (Decimal(0), Decimal('3.81'))

        expected = {0: ('50.8', '62.23'), 90: ('46.99', '66.04'), 180: ('50.8', '69.85'), 270: ('54.61', '66.04')}
        for rotation, point in expected.items():
            with self.subTest(rotation=rotation):
                self.assertEqual(tuple(mm(v) for v in pin_point({**item, 'rotation': rotation}, pin)), point)

    def test_mm_trims_zeros(self):
        self.assertEqual((mm(Decimal('10.0')), mm(Decimal('-0.00001')), mm(Decimal('2.5400'))), ('10', '0', '2.54'))

    def test_is_auto_net(self):
        self.assertTrue(is_auto_net('Net-(R1-Pad1)') and is_auto_net('unconnected-(R1-Pad2)'))
        self.assertFalse(is_auto_net('GND'))


class NetModelTest(TestCase):
    def model(self, *nets, power=('GND',)):
        return NetModel(inventory(*nets), set(power))

    def test_two_anonymous_pins_get_a_new_name_on_both(self):
        model = self.model(('unconnected-(R1-Pad1)', ['R1.1']), ('unconnected-(R2-Pad1)', ['R2.1']))

        name, labelled = model.resolve('R1.1', 'R2.1', '')

        self.assertEqual((name, labelled), ('R1_1-R2_1', ['R1.1', 'R2.1']))

    def test_existing_named_net_is_reused_and_only_the_other_pin_is_labelled(self):
        model = self.model(('SIG', ['R1.1', 'R5.1']), ('unconnected-(R2-Pad1)', ['R2.1']))

        self.assertEqual(model.resolve('R1.1', 'R2.1', ''), ('SIG', ['R2.1']))
        self.assertEqual(model.pin_net['R2.1'], 'SIG')

    def test_refuses_to_merge_two_named_nets(self):
        model = self.model(('A', ['R1.1']), ('B', ['R2.1']))

        with self.assertRaisesRegex(ActionError, 'merging two named nets'):
            model.resolve('R1.1', 'R2.1', '')

    def test_refuses_pins_already_connected_unknown_pins_and_self_connection(self):
        model = self.model(('SIG', ['R1.1', 'R2.1']))

        for args, message in ((('R1.1', 'R2.1', ''), 'already connected'), (('R1.1', 'R9.1', ''), 'does not exist'),
                              (('R1.1', 'R1.1', ''), 'different pins')):
            with self.subTest(args=args), self.assertRaisesRegex(ActionError, message):
                model.resolve(*args)

    def test_requested_name_cannot_clash_with_an_existing_net(self):
        model = self.model(('unconnected-(R1-Pad1)', ['R1.1']), ('unconnected-(R2-Pad1)', ['R2.1']),
                           ('/SIG', ['R3.1']))

        with self.assertRaisesRegex(ActionError, 'already used'):
            model.resolve('R1.1', 'R2.1', 'SIG')

    def test_connecting_a_single_pin_to_a_power_net_is_allowed_only_for_unconnected_pins(self):
        model = self.model(('unconnected-(R1-Pad1)', ['R1.1']), ('Net-(R2-Pad1)', ['R2.1', 'R3.1']))

        self.assertEqual(model.resolve('R1.1', '', 'GND'), ('GND', ['R1.1']))
        self.assertEqual(model.resolve('R2.1', '', 'GND'), ('GND', ['R2.1']))
        self.assertEqual(model.pin_net['R3.1'], 'GND')


class BuildEditsTest(TestCase):
    def setUp(self):
        self.text = schematic(
            instance('R1', 50.8, 66.04), instance('R3', 90, 66.04, rotation=90),
            instance('R4', 10, 10, mirror='x'), instance('#PWR01', 5, 5, lib_id='power:GND', value='GND'))

    def edit(self, *actions, text=None):
        return build_edits(list(actions), text or self.text, BASE_INVENTORY, NO_LIBS)

    def test_parses_instances_with_rotation_and_mirror(self):
        items = {item['reference']: item for item in parse_instances(self.text)}

        self.assertEqual((items['R3']['rotation'], items['R4']['mirror']), (90, 'x'))

    def test_connect_adds_one_label_per_pin_at_the_pin_position(self):
        built = self.edit(pins('R1.1', 'R3.1'))

        self.assertEqual(built.errors, [])
        self.assertIn('(label "R1_1-R3_1"\n\t\t(at 50.8 62.23 0)', built.text)
        self.assertIn('(label "R1_1-R3_1"\n\t\t(at 86.19 66.04 0)', built.text)

    def test_connect_to_a_power_net_adds_a_power_symbol_instead_of_a_label(self):
        built = self.edit(pins('R3.2', '', 'GND'))

        self.assertEqual(built.errors, [])
        self.assertIn('(lib_id "power:GND")\n\t\t(at 93.81 66.04 0)', built.text)
        self.assertIn('"#PWR02"', built.text)
        self.assertNotIn('(label', built.text)

    def test_mirrored_symbols_are_supported(self):
        built = self.edit(pins('R1.1', 'R4.1'))

        self.assertEqual(built.errors, [])
        self.assertIn('(label "SIG"\n\t\t(at 50.8 62.23 0)', built.text)

    def test_unknown_references_and_pins_are_refused(self):
        self.assertIn('not a component', self.edit(pins('R9.1', 'R1.1')).errors[0])
        self.assertIn('no pin 7', self.edit(pins('R1.7', 'R3.1')).errors[0])

    def test_text_fields_cannot_break_out_of_the_file_format(self):
        for value in ('10k") (evil', 'a\\b', 'line\nbreak', ''):
            with self.subTest(value=value):
                built = self.edit(Action(kind='set_field', reference='R1', field_name='Value', value=value))
                self.assertEqual(len(built.errors), 1)
                self.assertEqual(built.text, self.text)

    def test_set_field_changes_only_the_target_symbol(self):
        built = self.edit(Action(kind='set_field', reference='R1', field_name='Value', value='4.7k'))

        self.assertEqual(built.errors, [])
        values = {item['reference']: item['value'] for item in parse_instances(built.text)}
        self.assertEqual((values['R1'], values['R3']), ('4.7k', 'R'))

    def test_power_symbols_cannot_be_edited_and_net_names_are_checked(self):
        self.assertIn('power symbols', self.edit(
            Action(kind='set_field', reference='#PWR01', field_name='Value', value='x')).errors[0])
        self.assertIn('letters, digits', self.edit(pins('R1.1', 'R3.1', 'bad name')).errors[0])

    def test_too_many_actions_are_refused(self):
        built = self.edit(*[pins('R1.1', 'R3.1')] * (MAX_ACTIONS + 1))

        self.assertIn('too many', built.errors[0])

    def test_failed_actions_do_not_stop_the_other_errors_from_being_reported(self):
        built = self.edit(pins('R9.1', 'R1.1'), pins('R1.7', 'R3.1'))

        self.assertEqual(len(built.errors), 2)


class AddComponentTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / 'symbols').mkdir()
        (root / 'symbols' / 'Device.kicad_sym').write_text(
            '(kicad_symbol_lib\n\t' + RESISTOR.format(name='R') + '\n\t(symbol "Q"\n\t\t(extends "R")\n\t)\n)\n',
            encoding='utf-8')
        footprint = root / 'footprints' / 'Resistor_SMD.pretty'
        footprint.mkdir(parents=True)
        (footprint / 'R_0603.kicad_mod').write_text('(footprint "R_0603")', encoding='utf-8')
        self.libs = Libraries(root / 'symbols', root / 'footprints')
        self.text = schematic(instance('R1', 50.8, 66.04))

    def edit(self, **fields):
        return build_edits([Action(kind='add_component', **fields)], self.text, BASE_INVENTORY, self.libs)

    def test_adds_the_symbol_definition_once_and_a_fresh_instance(self):
        built = build_edits(
            [Action(kind='add_component', reference='R2', lib_id='Device:R', value='10k',
                    footprint='Resistor_SMD:R_0603'),
             Action(kind='add_component', reference='R5', lib_id='Device:R')],
            self.text, BASE_INVENTORY, self.libs)

        self.assertEqual(built.errors, [])
        self.assertEqual(built.text.count('(symbol "Device:R"'), 1)
        items = {item['reference']: item for item in parse_instances(built.text)}
        self.assertEqual((items['R2']['value'], items['R5']['value']), ('10k', 'R'))
        self.assertIn('(property "Footprint" "Resistor_SMD:R_0603"', built.text)
        self.assertGreater(items['R2']['x'], items['R1']['x'])
        self.assertNotEqual(items['R2']['y'], items['R5']['y'])

    def test_a_new_empty_schematic_has_an_unquoted_uuid_and_no_project_name(self):
        blank = ('(kicad_sch\n\t(version 20261130)\n\t(generator "eeschema")\n\t(uuid b22aeab3-a4dd-4a26-b94a-f896c4f96a51)\n'
                 '\t(paper "A4")\n\t(lib_symbols)\n\t(sheet_instances\n\t\t(path "/"\n\t\t\t(page "1")\n\t\t)\n\t)\n'
                 '\t(embedded_fonts no)\n)\n')

        built = build_edits([Action(kind='add_component', reference='R1', lib_id='Device:R', value='10k')],
                            blank, inventory(), self.libs, 'test2')

        self.assertEqual(built.errors, [])
        self.assertIn('(path "/b22aeab3-a4dd-4a26-b94a-f896c4f96a51"\n', built.text)
        self.assertIn('(project "test2"', built.text)
        self.assertEqual(built.text.count('(symbol "Device:R"'), 1)

    def test_new_components_can_be_connected_in_the_same_plan(self):
        built = build_edits(
            [Action(kind='add_component', reference='R2', lib_id='Device:R'), pins('R2.1', 'R1.1')],
            self.text, BASE_INVENTORY, self.libs)

        self.assertEqual(built.errors, [])
        self.assertIn('(label "R2_1-R1_1"', built.text)

    def test_refuses_bad_references_libraries_and_footprints(self):
        cases = {
            'duplicate reference': ({'reference': 'R1', 'lib_id': 'Device:R'}, 'already exists'),
            'bad reference': ({'reference': 'r 2', 'lib_id': 'Device:R'}, 'look like'),
            'power symbol': ({'reference': 'R2', 'lib_id': 'power:GND'}, 'not a power symbol'),
            'unknown library': ({'reference': 'R2', 'lib_id': 'Nope:R'}, 'not found'),
            'unknown symbol': ({'reference': 'R2', 'lib_id': 'Device:Zzz'}, 'not found'),
            'derived symbol': ({'reference': 'R2', 'lib_id': 'Device:Q'}, 'derives'),
            'unknown footprint': ({'reference': 'R2', 'lib_id': 'Device:R', 'footprint': 'A:b'}, 'footprint'),
            'bad value': ({'reference': 'R2', 'lib_id': 'Device:R', 'value': 'a"b'}, 'quotes'),
        }
        for name, (fields, message) in cases.items():
            with self.subTest(name):
                built = self.edit(**fields)
                self.assertEqual(len(built.errors), 1, built.errors)
                self.assertIn(message, built.errors[0])
                self.assertEqual(built.text, self.text)


class VerifyTest(TestCase):
    def after(self, *nets):
        return inventory(*nets)

    def test_reports_pins_that_kicad_does_not_see_connected(self):
        after = self.after(('A', ['R1.1']), ('B', ['R3.1']))

        problems = verify(inventory(('A', ['R1.1']), ('B', ['R3.1'])), after, [pins('R1.1', 'R3.1')])

        self.assertIn('KiCad does not see R1.1 connected to R3.1', problems)

    def test_accepts_connected_pins_and_flags_lost_named_nets_and_components(self):
        before = inventory(('SIG', ['R1.1']), ('GND', ['R3.1']))

        self.assertEqual(verify(before, inventory(('SIG', ['R1.1', 'R3.1']), ('GND', ['R3.2'])),
                                [pins('R1.1', 'R3.1')]), [])
        problems = verify(before, inventory(('SIG', ['R1.1', 'R3.1'])), [])

        self.assertTrue(any('named nets disappeared' in problem and 'GND' in problem for problem in problems))

    def test_reports_components_that_disappear(self):
        before = {'components': [{'reference': 'R3', 'value': 'R', 'footprint': ''}], 'nets': []}

        self.assertEqual(verify(before, {'components': [], 'nets': []}, []), ['component R3 disappeared'])

    def test_checks_added_components_and_updated_fields(self):
        after = {'components': [{'reference': 'R2', 'value': '1k', 'footprint': ''}], 'nets': []}
        actions = [Action(kind='add_component', reference='R2', lib_id='Device:R', value='10k'),
                   Action(kind='set_field', reference='R2', field_name='Footprint', value='A:b')]

        problems = verify({'components': [], 'nets': []}, after, actions)

        self.assertEqual(len(problems), 2)


LED_PINS = ('\t\t\t\t(pin passive line\n\t\t\t\t\t(at -3.81 0 0)\n\t\t\t\t\t(name "K"\n\t\t\t\t\t)\n\t\t\t\t\t(number "1"\n\t\t\t\t\t)\n\t\t\t\t)\n'
            '\t\t\t\t(pin passive line\n\t\t\t\t\t(at 3.81 0 180)\n\t\t\t\t\t(name "A"\n\t\t\t\t\t)\n\t\t\t\t\t(number "2"\n\t\t\t\t\t)\n\t\t\t\t)\n')
LED = ('(symbol "LED"\n\t\t\t(property "Value" "LED"\n\t\t\t)\n\t\t\t(symbol "LED_0_1"\n\t\t\t)\n'
       '\t\t\t(symbol "LED_1_1"\n' + LED_PINS + '\t\t\t)\n\t\t)')


class PinNamesAndLayoutTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / 'symbols').mkdir()
        (root / 'symbols' / 'Device.kicad_sym').write_text(
            '(kicad_symbol_lib\n\t' + RESISTOR.format(name='R') + '\n\t' + LED + '\n)\n', encoding='utf-8')
        self.libs = Libraries(root / 'symbols', root / 'footprints')

    def test_pin_numbers_and_names_are_summarized_for_the_model(self):
        self.assertEqual(symbol_pin_summary('Device:LED', self.libs.symbols), 'Device:LED: 1 (K), 2 (A)')
        self.assertEqual(symbol_pin_summary('Device:R', self.libs.symbols), 'Device:R: 1, 2')
        self.assertEqual(symbol_pin_summary('Device:Nope', self.libs.symbols), '')
        self.assertEqual(symbol_pin_summary('Nope:R', self.libs.symbols), '')

    def test_an_unknown_pin_error_lists_the_real_pins(self):
        text = schematic(instance('R1', 50.8, 66.04))
        add = Action(kind='add_component', reference='D1', lib_id='Device:LED')
        connect = Action(kind='connect_pins', pin_a='D1.A', pin_b='R1.1')

        built = build_edits([add, connect], text, BASE_INVENTORY, self.libs)

        self.assertIn('no pin A; its pins are 1 (K), 2 (A)', ' '.join(built.errors))

    def test_many_new_parts_fill_columns_of_six_and_stay_on_the_sheet(self):
        text = schematic(instance('R1', 50.8, 66.04))
        actions = [Action(kind='add_component', reference=f'R{number}', lib_id='Device:R') for number in range(10, 24)]

        built = build_edits(actions, text, BASE_INVENTORY, self.libs)

        self.assertEqual(built.errors, [])
        added = {item['reference']: item for item in parse_instances(built.text) if item['reference'] != 'R1'}
        columns = sorted({item['x'] for item in added.values()})
        self.assertEqual(len(columns), 3)
        self.assertLessEqual(max(item['y'] for item in added.values()), Decimal('180'))
        self.assertEqual(len({(item['x'], item['y']) for item in added.values()}), len(added))

    def test_connections_in_the_same_plan_do_not_move_later_parts(self):
        text = schematic(instance('R1', 50.8, 66.04))
        actions = [Action(kind='add_component', reference='R2', lib_id='Device:R'),
                   Action(kind='connect_pins', pin_a='R2.1', net='SIGX'),
                   Action(kind='add_component', reference='R3', lib_id='Device:R')]

        built = build_edits(actions, text, BASE_INVENTORY, self.libs)

        items = {item['reference']: item for item in parse_instances(built.text)}
        self.assertEqual(items['R2']['x'], items['R3']['x'])