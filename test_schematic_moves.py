import re
from decimal import Decimal
from unittest import TestCase

from schematic_actions import (
    Action, MIRRORS, ROTATIONS, ActionError, build_edits, canonical_orientation, describe_components, matmul,
    orientation, parse_instances, pin_point,
)
from test_schematic_actions import NO_LIBS, RESISTOR, POWER_GND, inventory
from test_schematic_actions_more import label, power, wire

PAPER = '\t(paper "A4")\n'


def part(reference, x, y, rotation=0, mirror='', ref_at=None, lib_id='Device:R'):
    rx, ry = ref_at or (Decimal(str(x)) + Decimal('2.54'), Decimal(str(y)) - Decimal('1.27'))
    return (
        f'\t(symbol\n\t\t(lib_id "{lib_id}")\n\t\t(at {x} {y} {rotation})\n'
        + (f'\t\t(mirror {mirror})\n' if mirror else '')
        + '\t\t(unit 1)\n'
        f'\t\t(property "Reference" "{reference}"\n\t\t\t(at {rx} {ry} 0)\n\t\t)\n'
        f'\t\t(property "Value" "R"\n\t\t\t(at {x} {y} 0)\n\t\t)\n'
        '\t\t(pin "1"\n\t\t\t(uuid "p1")\n\t\t)\n\t\t(pin "2"\n\t\t\t(uuid "p2")\n\t\t)\n'
        f'\t\t(instances\n\t\t\t(project "demo"\n\t\t\t\t(path "/root-id"\n\t\t\t\t\t(reference "{reference}")\n'
        '\t\t\t\t\t(unit 1)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n'
    )


def sheet(*items, paper=PAPER):
    return ('(kicad_sch\n\t(version 20261130)\n\t(uuid "root-id")\n' + paper + '\t(lib_symbols\n\t\t'
            + RESISTOR.format(name='Device:R') + '\n\t\t' + POWER_GND + '\n\t)\n' + ''.join(items) + ')\n')


# R1 at (50.8, 66.04): pin 1 (50.8, 62.23), pin 2 (50.8, 69.85).
INV = inventory(('SIG', ['R1.1']), ('GND', ['R1.2']), ('unconnected-(R3-Pad1)', ['R3.1']),
                ('unconnected-(R3-Pad2)', ['R3.2']))


def edit(text, *actions, inv=INV):
    return build_edits(list(actions), text, inv, NO_LIBS)


def move(reference, x, y):
    return Action(kind='move_component', reference=reference, x=str(x), y=str(y))


def shift(reference, dx, dy):
    return Action(kind='shift_component', reference=reference, x=str(dx), y=str(dy))


def rotate(reference, angle):
    return Action(kind='rotate_component', reference=reference, value=str(angle))


def mirror(reference, axis):
    return Action(kind='mirror_component', reference=reference, value=axis)


def by_reference(text):
    return {item['reference']: item for item in parse_instances(text)}


class OrientationMathTest(TestCase):
    def test_every_orientation_has_a_canonical_form_with_the_same_effect(self):
        for rotation in ROTATIONS:
            for flip in MIRRORS:
                with self.subTest(rotation=rotation, mirror=flip):
                    matrix = orientation(rotation, flip)
                    self.assertEqual(orientation(*canonical_orientation(matrix)), matrix)

    def test_the_canonical_form_prefers_no_mirror(self):
        self.assertEqual(canonical_orientation(orientation(180, 'x')), (0, 'y'))
        self.assertEqual(canonical_orientation(orientation(90, 'x')), (90, 'x'))
        self.assertEqual(canonical_orientation(matmul(MIRRORS['x'], MIRRORS['y'])), (180, ''))

    def test_there_are_exactly_eight_distinct_orientations(self):
        self.assertEqual(len({orientation(r, m) for r in ROTATIONS for m in MIRRORS}), 8)

    def test_turning_a_mirrored_symbol_keeps_the_mirror_in_screen_terms(self):
        mirrored_x = orientation(0, 'x')

        self.assertEqual(canonical_orientation(matmul(ROTATIONS[180], mirrored_x)), (0, 'y'))
        self.assertEqual(canonical_orientation(matmul(MIRRORS['x'], mirrored_x)), (0, ''))

    def test_mirror_follows_what_kicad_does_for_an_asymmetric_part(self):
        # Probed with KiCad 11 on a transistor: the symbol is turned first, then mirrored on screen.
        base = {'x': Decimal(100), 'y': Decimal(100), 'rotation': 90, 'mirror': 'y'}

        point = pin_point(base, (Decimal('2.54'), Decimal('5.08')))

        self.assertEqual(point, (Decimal('105.08'), Decimal('97.46')))


class MoveTest(TestCase):
    def setUp(self):
        self.text = sheet(part('R1', 50.8, 66.04), part('R3', 90, 66.04), label('SIG', 50.8, 62.23),
                          power('#PWR01', 50.8, 69.85))

    def test_a_move_carries_the_label_and_power_symbol_on_its_pins(self):
        built = edit(self.text, move('R1', '76.2', '66.04'))

        self.assertEqual(built.errors, [])
        self.assertIn('(label "SIG"\n\t\t(at 76.2 62.23 0)', built.text)
        self.assertNotIn('(at 50.8 62.23', built.text)
        items = by_reference(built.text)
        self.assertEqual((items['R1']['x'], items['R1']['y']), (Decimal('76.2'), Decimal('66.04')))
        self.assertEqual((items['#PWR01']['x'], items['#PWR01']['y']), (Decimal('76.2'), Decimal('69.85')))
        self.assertIn('carrying 2', built.lines[0])

    def test_the_reference_and_value_texts_follow_the_part(self):
        built = edit(self.text, shift('R1', '25.4', '-12.7'))

        self.assertEqual(built.errors, [])
        self.assertIn('(property "Reference" "R1"\n\t\t\t(at 78.74 52.07 0)', built.text)
        self.assertIn('(property "Value" "R"\n\t\t\t(at 76.2 53.34 0)', built.text)

    def test_positions_snap_to_the_schematic_grid(self):
        built = edit(self.text, move('R1', '100', '100'))

        self.assertEqual(built.errors, [])
        self.assertEqual(by_reference(built.text)['R1']['x'], Decimal('100.33'))

    def test_a_shift_is_relative(self):
        built = edit(self.text, shift('R3', '10.16', '-5.08'))

        self.assertEqual(built.errors, [])
        item = by_reference(built.text)['R3']
        self.assertEqual((item['x'], item['y']), (Decimal('100.16'), Decimal('60.96')))

    def test_a_part_cannot_be_moved_where_it_would_touch_something(self):
        built = edit(self.text, move('R3', '50.8', '66.04'))

        self.assertIn('would land on something else', built.errors[0])
        self.assertEqual(built.text, self.text)

    def test_a_label_of_another_part_blocks_the_destination(self):
        text = sheet(part('R1', 50.8, 66.04), part('R3', 90, 66.04), label('OTHER', 76.2, 62.23))

        built = edit(text, move('R1', '76.2', '66.04'))

        self.assertIn('would land on something else', built.errors[0])

    def test_pins_touching_another_part_are_not_moved(self):
        text = sheet(part('R1', 50.8, 66.04), part('R3', 50.8, 73.66))

        built = edit(text, move('R1', '76.2', '66.04'))

        self.assertIn('touches another pin', built.errors[0])

    def test_leaving_the_sheet_is_refused(self):
        for x, y in (('400', '50'), ('-10', '50'), ('50', '300')):
            with self.subTest(x=x, y=y):
                self.assertIn('would leave the sheet', edit(self.text, move('R1', x, y)).errors[0])

    def test_the_paper_size_in_the_file_sets_the_limits(self):
        text = sheet(part('R1', 50.8, 66.04), paper='\t(paper "A3")\n')

        self.assertEqual(edit(text, move('R1', '400', '280')).errors, [])

    def test_bad_numbers_and_unknown_parts_are_refused(self):
        self.assertIn('millimetres', edit(self.text, move('R1', 'abc', '5')).errors[0])
        self.assertIn('out of range', edit(self.text, move('R1', '1e9', '5')).errors[0])
        self.assertIn('not a component', edit(self.text, move('R9', '5', '5')).errors[0])
        self.assertIn('cannot be moved', edit(self.text, move('#PWR01', '5', '5')).errors[0])
        self.assertIn('already there', edit(self.text, move('R1', '50.8', '66.04')).errors[0])

    def test_crlf_files_stay_crlf(self):
        built = edit(self.text.replace('\n', '\r\n'), move('R1', '76.2', '66.04'))

        self.assertEqual(built.errors, [])
        self.assertNotRegex(built.text, r'(?<!\r)\n')

    def test_the_net_model_still_knows_the_pins_after_a_move(self):
        built = edit(self.text, move('R3', '120', '66.04'),
                     Action(kind='connect_pins', pin_a='R3.1', net='SIG'))

        self.assertEqual(built.errors, [])
        self.assertIn('(label "SIG"\n\t\t(at 119.38 62.23 0)', built.text)


class RotateAndMirrorTest(TestCase):
    def setUp(self):
        self.text = sheet(part('R1', 50.8, 66.04), label('SIG', 50.8, 62.23), power('#PWR01', 50.8, 69.85))

    def test_a_quarter_turn_moves_the_pins_and_what_is_attached_to_them(self):
        built = edit(self.text, rotate('R1', 90))

        self.assertEqual(built.errors, [])
        self.assertIn('(at 50.8 66.04 90)', built.text)
        self.assertIn('(label "SIG"\n\t\t(at 46.99 66.04 0)', built.text)
        self.assertEqual((by_reference(built.text)['#PWR01']['x'], by_reference(built.text)['#PWR01']['y']),
                         (Decimal('54.61'), Decimal('66.04')))

    def test_the_reference_text_turns_around_the_symbol_origin(self):
        built = edit(self.text, rotate('R1', 90))

        self.assertIn('(property "Reference" "R1"\n\t\t\t(at 49.53 63.5 0)', built.text)

    def test_negative_and_large_angles_are_turns_counter_clockwise_or_clockwise(self):
        for angle, expected in ((-90, 270), (270, 270), (180, 180), (450, 90)):
            with self.subTest(angle=angle):
                built = edit(self.text, rotate('R1', angle))
                self.assertEqual(built.errors, [])
                self.assertEqual(by_reference(built.text)['R1']['rotation'], expected)

    def test_a_turn_is_cumulative(self):
        built = edit(self.text, rotate('R1', 90), rotate('R1', 90), rotate('R1', 90), rotate('R1', 90))

        self.assertEqual(built.errors, [])
        self.assertEqual(built.text, edit(self.text).text)
        self.assertIn('(at 50.8 66.04 0)', built.text)
        self.assertIn('(label "SIG"\n\t\t(at 50.8 62.23 0)', built.text)

    def test_bad_angles_are_refused(self):
        for angle in (0, 45, 360, 'abc', ''):
            with self.subTest(angle=angle):
                self.assertIn('90, 180 or 270', edit(self.text, rotate('R1', angle)).errors[0])

    def test_mirror_swaps_the_pins_and_their_labels(self):
        built = edit(self.text, mirror('R1', 'x'))

        self.assertEqual(built.errors, [])
        self.assertIn('(at 50.8 66.04 0)\n\t\t(mirror x)', built.text)
        self.assertIn('(label "SIG"\n\t\t(at 50.8 69.85 0)', built.text)
        self.assertEqual(by_reference(built.text)['#PWR01']['y'], Decimal('62.23'))
        self.assertEqual(by_reference(built.text)['R1']['mirror'], 'x')

    def test_mirroring_twice_restores_the_symbol(self):
        built = edit(self.text, mirror('R1', 'x'), mirror('R1', 'x'))

        self.assertEqual(built.errors, [])
        self.assertNotIn('(mirror', built.text)
        self.assertEqual(built.text, self.text)

    def test_a_half_turn_of_a_mirrored_symbol_is_the_other_mirror(self):
        built = edit(self.text, mirror('R1', 'x'), rotate('R1', 180))

        item = by_reference(built.text)['R1']
        self.assertEqual((item['rotation'], item['mirror']), (0, 'y'))

    def test_only_the_two_axes_exist(self):
        self.assertIn('x (flip top to bottom) or y', edit(self.text, mirror('R1', 'z')).errors[0])
        self.assertIn('x (flip top to bottom) or y', edit(self.text, mirror('R1', '')).errors[0])

    def test_connections_made_after_a_turn_use_the_new_pin_positions(self):
        text = sheet(part('R1', 50.8, 66.04), part('R3', 90, 66.04))

        built = edit(text, rotate('R1', 90), Action(kind='connect_pins', pin_a='R1.1', net='NEW'),
                     inv=inventory(('unconnected-(R1-Pad1)', ['R1.1']), ('unconnected-(R1-Pad2)', ['R1.2']),
                                   ('unconnected-(R3-Pad1)', ['R3.1']), ('unconnected-(R3-Pad2)', ['R3.2'])))

        self.assertEqual(built.errors, [])
        self.assertIn('(label "NEW"\n\t\t(at 46.99 66.04 0)', built.text)

    def test_connections_on_a_mirrored_symbol_use_the_mirrored_pin_positions(self):
        text = sheet(part('R4', 10, 10, mirror='x'))

        built = edit(text, Action(kind='connect_pins', pin_a='R4.1', net='NEW'),
                     inv=inventory(('unconnected-(R4-Pad1)', ['R4.1']), ('unconnected-(R4-Pad2)', ['R4.2'])))

        self.assertEqual(built.errors, [])
        self.assertIn('(label "NEW"\n\t\t(at 10 13.81 0)', built.text)

    def test_deleting_a_mirrored_part_removes_what_is_on_its_pins(self):
        text = sheet(part('R4', 10, 10, mirror='x'), label('NEW', 10, 13.81))

        built = edit(text, Action(kind='delete_component', reference='R4'),
                     inv=inventory(('NEW', ['R4.1']), ('unconnected-(R4-Pad2)', ['R4.2'])))

        self.assertEqual(built.errors, [])
        self.assertNotIn('(label "NEW"', built.text)


class NoteAndRenameTest(TestCase):
    def setUp(self):
        self.text = sheet(part('R1', 50.8, 66.04), part('R3', 90, 66.04), label('SIG', 50.8, 62.23),
                          label('SIG', 90, 62.23), label('OTHER', 90, 69.85), power('#PWR01', 50.8, 69.85))
        self.inv = inventory(('/SIG', ['R1.1', 'R3.1']), ('GND', ['R1.2']), ('/OTHER', ['R3.2']))

    def rename(self, old, new):
        return edit(self.text, Action(kind='rename_net', net=old, value=new), inv=self.inv)

    def test_a_note_goes_bottom_left_then_stacks_upwards(self):
        built = edit(self.text, Action(kind='add_note', value='Power section'),
                     Action(kind='add_note', value='Second'))

        self.assertEqual(built.errors, [])
        self.assertIn('(text "Power section"\n\t\t(exclude_from_sim no)\n\t\t(at 25.4 196.85 0)', built.text)
        self.assertIn('(text "Second"\n\t\t(exclude_from_sim no)\n\t\t(at 25.4 189.23 0)', built.text)

    def test_a_note_can_be_placed_and_is_validated(self):
        built = edit(self.text, Action(kind='add_note', value='Here', x='100', y='50'))

        self.assertIn('(at 100.33 49.53 0)', built.text)
        for value in ('', 'say "hi"', 'back\\slash', 'x' * 201, 'line\nbreak'):
            with self.subTest(value=value):
                self.assertIn('1-200 characters', edit(self.text, Action(kind='add_note', value=value)).errors[0])
        self.assertIn('leave the sheet', edit(self.text, Action(kind='add_note', value='x', x='999', y='5')).errors[0])

    def test_a_net_is_renamed_on_every_label_and_in_the_model(self):
        built = self.rename('SIG', 'CLK')

        self.assertEqual(built.errors, [])
        self.assertEqual(built.text.count('(label "CLK"'), 2)
        self.assertNotIn('(label "SIG"', built.text)
        self.assertIn('2 label(s)', built.lines[0])

    def test_a_renamed_net_can_be_used_by_later_commands(self):
        text = sheet(part('R1', 50.8, 66.04), part('R5', 90, 66.04), label('SIG', 50.8, 62.23))
        inv = inventory(('/SIG', ['R1.1']), ('unconnected-(R5-Pad1)', ['R5.1']))

        built = edit(text, Action(kind='rename_net', net='SIG', value='CLK'),
                     Action(kind='connect_pins', pin_a='R5.1', net='CLK'), inv=inv)

        self.assertEqual(built.errors, [])
        self.assertIn('(label "CLK"\n\t\t(at 90 62.23 0)', built.text)

    def test_renaming_checks_the_names(self):
        self.assertIn('no net named NOPE', self.rename('NOPE', 'X').errors[0])
        self.assertIn('already used', self.rename('SIG', 'OTHER').errors[0])
        self.assertIn('power symbols', self.rename('SIG', 'GND').errors[0])
        self.assertIn('power symbols', self.rename('GND', 'X').errors[0])
        self.assertIn('different net names', self.rename('SIG', 'SIG').errors[0])
        self.assertIn('different net names', self.rename('SIG', 'bad name').errors[0])

    def test_a_net_without_a_label_here_cannot_be_renamed(self):
        text = sheet(part('R1', 50.8, 66.04))

        built = edit(text, Action(kind='rename_net', net='SIG', value='CLK'), inv=inventory(('/SIG', ['R1.1'])))

        self.assertIn('no net label', built.errors[0])


class DescribeTest(TestCase):
    def test_the_component_list_tells_the_model_where_parts_are(self):
        text = sheet(part('R1', 50.8, 66.04, rotation=90, mirror='y'))

        described = describe_components(text)[0]

        self.assertEqual((described['x'], described['y'], described['rotation'], described['mirror']),
                         ('50.8', '66.04', 90, 'y'))


def pts(text):
    return re.findall(r'\(xy (\S+) (\S+)\) \(xy (\S+) (\S+)\)', text)


class WireFollowTest(TestCase):
    """Wires attached to a pin follow the part, with a bend when they would turn diagonal."""

    def setUp(self):
        self.text = sheet(part('R1', 50.8, 66.04), wire(50.8, 62.23, 70, 62.23))

    def test_a_straight_wire_follows_a_move_along_its_axis(self):
        built = edit(self.text, move('R1', '76.2', '66.04'))

        self.assertEqual(built.errors, [])
        self.assertEqual(pts(built.text), [('76.2', '62.23', '70', '62.23')])
        self.assertIn('dragging 1 wire', built.lines[0])

    def test_a_move_across_the_axis_adds_a_bend_that_keeps_the_wire_orthogonal(self):
        built = edit(self.text, shift('R1', '0', '12.7'))

        self.assertEqual(built.errors, [])
        self.assertEqual(pts(built.text), [('50.8', '74.93', '70', '74.93'), ('70', '74.93', '70', '62.23')])
        self.assertEqual(len(set(re.findall(r'\(uuid "([^"]+)"\)', built.text.split('(wire')[1]))), 1)

    def test_a_vertical_wire_bends_the_other_way(self):
        text = sheet(part('R1', 50.8, 66.04), wire(50.8, 62.23, 50.8, 40.64))

        built = edit(text, shift('R1', '12.7', '0'))

        self.assertEqual(pts(built.text), [('63.5', '62.23', '63.5', '40.64'), ('63.5', '40.64', '50.8', '40.64')])

    def test_a_turn_drags_the_wires_too(self):
        built = edit(self.text, rotate('R1', 90))

        self.assertEqual(built.errors, [])
        self.assertEqual(pts(built.text), [('46.99', '66.04', '46.99', '62.23'), ('46.99', '62.23', '70', '62.23')])

    def test_a_wire_that_would_shrink_to_nothing_is_removed(self):
        text = sheet(part('R1', 50.8, 66.04), wire(50.8, 62.23, 63.5, 62.23))

        built = edit(text, move('R1', '63.5', '66.04'))

        self.assertEqual(built.errors, [])
        self.assertNotIn('(wire', built.text)
        self.assertNotRegex(built.text, r'\n[ \t]+\n')

    def test_a_wire_passing_through_a_pin_blocks_the_move(self):
        text = sheet(part('R1', 50.8, 66.04), wire(40, 62.23, 60, 62.23))

        built = edit(text, move('R1', '76.2', '66.04'))

        self.assertIn('passes through R1.1', built.errors[0])

    def test_landing_on_somebody_elses_wire_is_refused(self):
        text = sheet(part('R1', 50.8, 66.04), wire(88.9, 50, 88.9, 80))

        built = edit(text, move('R1', '88.9', '66.04'))

        self.assertIn('would land on a wire', built.errors[0])

    def test_a_junction_on_a_pin_travels_with_it(self):
        text = sheet(part('R1', 50.8, 66.04), wire(50.8, 62.23, 70, 62.23),
                     '\t(junction\n\t\t(at 50.8 62.23)\n\t\t(diameter 0)\n\t\t(uuid "j")\n\t)\n')

        built = edit(text, move('R1', '76.2', '66.04'))

        self.assertIn('(junction\n\t\t(at 76.2 62.23)', built.text)

    def test_the_wire_keeps_the_file_line_endings(self):
        built = edit(self.text.replace('\n', '\r\n'), shift('R1', '0', '12.7'))

        self.assertNotRegex(built.text, r'(?<!\r)\n')


class DrawWireTest(TestCase):
    def setUp(self):
        self.text = sheet(part('R1', 50.8, 66.04), part('R3', 90, 66.04), part('R5', 120, 100.33))
        self.inv = inventory(('unconnected-(R1-Pad1)', ['R1.1']), ('unconnected-(R1-Pad2)', ['R1.2']),
                             ('unconnected-(R3-Pad1)', ['R3.1']), ('unconnected-(R3-Pad2)', ['R3.2']),
                             ('unconnected-(R5-Pad1)', ['R5.1']), ('unconnected-(R5-Pad2)', ['R5.2']))

    def wire_between(self, a, b, text=None, inv=None):
        return edit(text or self.text, Action(kind='connect_pins', pin_a=a, pin_b=b, field_name='wire'),
                    inv=inv or self.inv)

    def test_pins_on_the_same_line_get_one_straight_wire(self):
        built = self.wire_between('R1.1', 'R3.1')

        self.assertEqual(built.errors, [])
        self.assertEqual(pts(built.text), [('50.8', '62.23', '90', '62.23')])
        self.assertNotIn('(label', built.text)
        self.assertIn('1 segment', built.lines[0])

    def test_other_pins_get_an_l_shaped_wire_with_a_free_corner(self):
        built = self.wire_between('R1.2', 'R5.1')

        self.assertEqual(built.errors, [])
        self.assertEqual(pts(built.text), [('50.8', '69.85', '50.8', '96.52'), ('50.8', '96.52', '120', '96.52')])
        self.assertIn('2 segment', built.lines[0])

    def test_a_route_through_another_pin_is_refused(self):
        text = sheet(part('R1', 50.8, 66.04), part('R3', 90, 66.04))

        built = edit(text, Action(kind='connect_pins', pin_a='R1.2', pin_b='R3.1', field_name='wire'),
                     inv=self.inv)

        self.assertIn('no clean wire route', built.errors[0])

    def test_wired_pins_join_the_same_net_for_later_commands(self):
        built = edit(self.text, Action(kind='connect_pins', pin_a='R1.1', pin_b='R3.1', field_name='wire'),
                     Action(kind='connect_pins', pin_a='R1.1', pin_b='R3.1', field_name='wire'), inv=self.inv)

        self.assertIn('already connected', built.errors[0])

    def test_a_named_net_passes_its_name_through_the_wire(self):
        inv = inventory(('/SIG', ['R1.1']), ('unconnected-(R1-Pad2)', ['R1.2']), ('unconnected-(R3-Pad1)', ['R3.1']),
                        ('unconnected-(R3-Pad2)', ['R3.2']), ('unconnected-(R5-Pad1)', ['R5.1']),
                        ('unconnected-(R5-Pad2)', ['R5.2']))

        built = edit(self.text, Action(kind='connect_pins', pin_a='R1.1', pin_b='R3.1', field_name='wire'),
                     Action(kind='connect_pins', pin_a='R3.1', pin_b='R5.1', field_name='wire'), inv=inv)

        self.assertEqual(built.errors, [])

    def test_two_named_nets_are_not_merged_by_a_wire(self):
        inv = inventory(('/A', ['R1.1']), ('/B', ['R3.1']), ('unconnected-(R1-Pad2)', ['R1.2']),
                        ('unconnected-(R3-Pad2)', ['R3.2']))

        built = edit(self.text, Action(kind='connect_pins', pin_a='R1.1', pin_b='R3.1', field_name='wire'), inv=inv)

        self.assertIn('merging two named nets', built.errors[0])

    def test_a_wire_needs_two_pins_and_no_net_name(self):
        for fields in ({'pin_a': 'R1.1', 'net': 'X'}, {'pin_a': 'R1.1', 'pin_b': 'R3.1', 'net': 'X'}):
            with self.subTest(fields=fields):
                built = edit(self.text, Action(kind='connect_pins', field_name='wire', **fields), inv=self.inv)
                self.assertIn('wire joins two pins', built.errors[0])


class GlobalLabelTest(TestCase):
    def setUp(self):
        self.text = sheet(part('R1', 50.8, 66.04), part('R3', 90, 66.04))
        self.inv = inventory(('unconnected-(R1-Pad1)', ['R1.1']), ('unconnected-(R1-Pad2)', ['R1.2']),
                             ('unconnected-(R3-Pad1)', ['R3.1']), ('unconnected-(R3-Pad2)', ['R3.2']))

    def connect(self, *actions, inv=None):
        return edit(self.text, *actions, inv=inv or self.inv)

    def test_a_global_label_is_placed_on_the_pin(self):
        built = self.connect(Action(kind='connect_pins', pin_a='R1.1', net='CLK', field_name='global'))

        self.assertEqual(built.errors, [])
        self.assertIn('(global_label "CLK"\n\t\t(shape bidirectional)\n\t\t(at 50.8 62.23 0)', built.text)
        self.assertNotIn('(label "CLK"', built.text)
        self.assertIn('global label CLK on R1.1', built.lines[0])

    def test_later_connections_to_the_same_name_use_global_labels_too(self):
        built = self.connect(Action(kind='connect_pins', pin_a='R1.1', net='CLK', field_name='global'),
                             Action(kind='connect_pins', pin_a='R3.1', net='CLK'))

        self.assertEqual(built.errors, [])
        self.assertEqual(built.text.count('(global_label "CLK"'), 2)

    def test_a_global_name_cannot_clash_with_a_local_net_or_a_power_net(self):
        inv = inventory(('/CLK', ['R1.1']), ('unconnected-(R1-Pad2)', ['R1.2']), ('unconnected-(R3-Pad1)', ['R3.1']),
                        ('unconnected-(R3-Pad2)', ['R3.2']))

        built = self.connect(Action(kind='connect_pins', pin_a='R3.1', net='CLK', field_name='global'), inv=inv)

        self.assertIn('already exists as a local net', built.errors[0])

    def test_global_needs_a_net_name_and_a_single_pin(self):
        built = self.connect(Action(kind='connect_pins', pin_a='R1.1', pin_b='R3.1', field_name='global'))

        self.assertIn('global applies to', built.errors[0])

    def test_unknown_options_are_refused(self):
        built = self.connect(Action(kind='connect_pins', pin_a='R1.1', net='X', field_name='bold'))

        self.assertIn('no option other than', built.errors[0])


class FlagTest(TestCase):
    def setUp(self):
        self.text = sheet(part('R1', 50.8, 66.04).replace(
            '\t\t(unit 1)\n', '\t\t(unit 1)\n\t\t(in_bom yes)\n\t\t(on_board yes)\n\t\t(dnp no)\n', 1))

    def flag(self, name, value, reference='R1'):
        return edit(self.text, Action(kind='set_flag', reference=reference, field_name=name, value=value))

    def test_do_not_populate_and_bom_flags_are_toggled(self):
        for name, value in (('dnp', 'yes'), ('in_bom', 'no'), ('on_board', 'no')):
            with self.subTest(name=name):
                built = self.flag(name, value)
                self.assertEqual(built.errors, [])
                self.assertIn(f'({name} {value})', built.text)

    def test_other_values_and_names_are_refused(self):
        self.assertIn('use set_flag', self.flag('dnp', 'maybe').errors[0])
        self.assertIn('use set_flag', self.flag('color', 'yes').errors[0])
        self.assertIn('no exclude_from_sim setting', self.flag('exclude_from_sim', 'yes').errors[0])
        self.assertIn('not a component', self.flag('dnp', 'yes', 'R9').errors[0])
