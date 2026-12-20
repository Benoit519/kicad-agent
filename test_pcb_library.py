from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pcb_library import (LibraryError, flip_text, footprint_file, instantiate, normalized, split_lib_id, swap_layer)
from pcb_model import read_board
from pcb_sexp import parse_node
from test_pcb_fixtures import BLANK, THREE_PADS, TWO_PADS


def board_with(block: str) -> str:
    return BLANK[:-2] + '\t' + block + '\n)\n'


class SplitTest(TestCase):
    def test_accepts_library_and_name(self):
        self.assertEqual(split_lib_id('Resistor_SMD:R_0603_1608Metric'), ('Resistor_SMD', 'R_0603_1608Metric'))
        self.assertEqual(split_lib_id('Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical')[0], 'Connector_PinHeader_2.54mm')

    def test_rejects_anything_that_could_leave_the_library_folder(self):
        for bad in ('R', ':R', 'A:', '..:R', 'A:..\\x', 'A:../../x', 'A:B/C', 'A B:C', 'A:B"'):
            with self.subTest(bad=bad), self.assertRaises(LibraryError):
                split_lib_id(bad)


class LookupTest(TestCase):
    def test_finds_global_and_project_footprints_and_refuses_escapes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'global' / 'Test.pretty').mkdir(parents=True)
            (root / 'global' / 'Test.pretty' / 'R2.kicad_mod').write_text(TWO_PADS, encoding='utf-8')
            (root / 'proj' / 'mine.pretty').mkdir(parents=True)
            (root / 'proj' / 'mine.pretty' / 'X.kicad_mod').write_text(THREE_PADS, encoding='utf-8')
            (root / 'proj' / 'fp-lib-table').write_text(
                '(fp_lib_table (lib (name "Mine") (type "KiCad") (uri "${KIPRJMOD}/mine.pretty") (options "")))\n'
                '(lib (name "Evil") (type "KiCad") (uri "${KIPRJMOD}/../global/Test.pretty"))', encoding='utf-8')

            self.assertEqual(footprint_file('Test:R2', root / 'global', root / 'proj').name, 'R2.kicad_mod')
            self.assertEqual(footprint_file('Mine:X', root / 'global', root / 'proj').name, 'X.kicad_mod')
            with self.assertRaises(LibraryError):
                footprint_file('Evil:R2', root / 'global', root / 'proj')
            with self.assertRaises(LibraryError):
                footprint_file('Test:Missing', root / 'global', root / 'proj')


class InstantiateTest(TestCase):
    def build(self, rotation=0, side='front', mod=TWO_PADS, **extra):
        return instantiate(mod, 'Test:R2', 'R7', '4k7', 10, 20, rotation, side, **extra)

    def test_the_footprint_is_placed_named_and_given_identifiers(self):
        node = parse_node(self.build(path='/p1', sheetname='demo', sheetfile='demo.kicad_sch'))

        self.assertEqual(node.atom(), 'Test:R2')
        self.assertEqual(node.first('transform').first('translate').atoms(), ['10', '20'])
        self.assertEqual(node.first('path').atom(), '/p1')
        props = {p.atom(0): p.atom(1) for p in node.nodes('property')}
        self.assertEqual((props['Reference'], props['Value']), ('R7', '4k7'))
        self.assertIn('Datasheet', props)
        for child in node.nodes():
            if child.head in ('pad', 'property', 'fp_rect', 'fp_text'):
                self.assertIsNotNone(child.first('uuid'), child.head)

    def test_two_instances_never_share_an_identifier(self):
        self.assertNotEqual(parse_node(self.build()).first('uuid').atom(), parse_node(self.build()).first('uuid').atom())

    def test_pad_nets_functions_and_types_are_written(self):
        node = parse_node(self.build(pads={'1': {'net': 'GND', 'function': 'A', 'type': 'passive'}, '2': {'net': '/S"IG'}}))

        pads = {p.atom(): p for p in node.nodes('pad')}

        self.assertEqual(pads['1'].first('net').atom(), 'GND')
        self.assertEqual(pads['1'].first('pinfunction').atom(), 'A')
        self.assertEqual(pads['1'].first('pintype').atom(), 'passive')
        self.assertEqual(pads['2'].first('net').atom(), '/S\\"IG')
        self.assertIsNone(pads['2'].first('pinfunction'))

    def test_a_rotated_footprint_carries_the_angle_in_its_pads_and_texts(self):
        node = parse_node(self.build(rotation=90))

        self.assertEqual(node.first('transform').first('rotate').atom(), '90')
        self.assertTrue(all(p.first('at').atoms()[2] == '90' for p in node.nodes('pad')))
        self.assertTrue(all(p.first('at').atoms()[2] == '90' for p in node.nodes('property')))

    def test_a_locked_footprint_is_marked(self):
        self.assertEqual(parse_node(self.build(locked=True)).first('locked').atom(), 'yes')

    def test_the_back_side_swaps_layers_and_mirrors_top_to_bottom(self):
        board = read_board(board_with(self.build(side='back', mod=THREE_PADS)))
        fp = board.footprints[0]

        self.assertEqual(fp.side, 'back')
        pads = {p.number: (round(p.x - fp.x, 3), round(p.y - fp.y, 3), p.copper(board.copper_layers)) for p in fp.pads}
        self.assertEqual(pads['1'], (-1, 0.95, ['B.Cu']))
        self.assertEqual(pads['2'], (-1, -0.95, ['B.Cu']))
        self.assertEqual(pads['3'], (1, 0, ['B.Cu']))
        text = self.build(side='back', mod=THREE_PADS)
        self.assertNotIn('"F.', text)
        self.assertIn('(justify mirror)', text)

    def test_the_back_side_keeps_the_requested_stored_orientation(self):
        fp = read_board(board_with(self.build(rotation=30, side='back'))).footprints[0]

        self.assertEqual((fp.side, fp.rotation), ('back', 30))

    def test_an_unknown_file_is_refused(self):
        with self.assertRaises(LibraryError):
            instantiate('(symbol "x")', 'Test:R2', 'R1', '', 0, 0, 0, 'front')


class FlipTest(TestCase):
    def test_flipping_twice_gives_the_original_footprint(self):
        block = instantiate(THREE_PADS, 'Test:Q3', 'Q1', 'x', 5, 6, 40, 'front')

        twice = flip_text(flip_text(block))

        self.assertEqual(read_board(board_with(twice)).footprints[0].pads[0].y,
                         read_board(board_with(block)).footprints[0].pads[0].y)
        self.assertEqual(parse_node(twice).first('transform').first('rotate').atom(), '40')

    def test_flipping_mirrors_pads_about_the_horizontal_axis_and_negates_the_rotation(self):
        before = read_board(board_with(instantiate(THREE_PADS, 'Test:Q3', 'Q1', 'x', 5, 6, 0, 'front'))).footprints[0]
        after = read_board(board_with(flip_text(instantiate(THREE_PADS, 'Test:Q3', 'Q1', 'x', 5, 6, 0, 'front')))).footprints[0]

        self.assertEqual(after.side, 'back')
        for first, second in zip(before.pads, after.pads):
            self.assertAlmostEqual(first.x, second.x)
            self.assertAlmostEqual(first.y - 6, -(second.y - 6))

    def test_a_flip_of_a_turned_footprint_is_a_true_mirror(self):
        block = instantiate(THREE_PADS, 'Test:Q3', 'Q1', 'x', 5, 6, 90, 'front')
        before = read_board(board_with(block)).footprints[0]
        after = read_board(board_with(flip_text(block))).footprints[0]

        self.assertEqual(after.rotation, -90)
        for first, second in zip(before.pads, after.pads):
            self.assertAlmostEqual(first.x, second.x, places=5)
            self.assertAlmostEqual(first.y - 6, -(second.y - 6), places=5)


class SmallHelpersTest(TestCase):
    def test_layers_swap_sides(self):
        self.assertEqual([swap_layer(l) for l in ('F.Cu', 'B.SilkS', 'F.Fab', 'Edge.Cuts', '*.Cu', 'F.CrtYd')],
                         ['B.Cu', 'F.SilkS', 'B.Fab', 'Edge.Cuts', '*.Cu', 'B.CrtYd'])

    def test_angles_are_kept_in_minus_180_to_180(self):
        self.assertEqual([normalized(a) for a in (0, 90, 180, 270, -270, 360, 450)], [0, 90, 180, -90, 90, 0, 90])
