from unittest import TestCase

from pcb_geometry import (is_routable_angle, point_rect, point_segment, segment_rect, segment_segment, segments_cross)
from pcb_library import instantiate
from pcb_model import read_board, render_segment, render_via, render_zone, rotate
from test_pcb_fixtures import BLANK, THREE_PADS, TWO_PADS


class RotateTest(TestCase):
    def test_right_angles_are_exact_and_counter_clockwise_on_screen(self):
        self.assertEqual(rotate(-1, 0, 90), (0, 1))
        self.assertEqual(rotate(-1, 0, 180), (1, 0))
        self.assertEqual(rotate(-1, 0, 270), (0, -1))
        self.assertEqual(rotate(2, 3, -90), (-3, 2))

    def test_other_angles_use_the_same_convention(self):
        x, y = rotate(1, 0, 45)

        self.assertAlmostEqual(x, 0.707107, places=5)
        self.assertAlmostEqual(y, -0.707107, places=5)


class ReadBoardTest(TestCase):
    def board(self, rotation=0, side='front'):
        block = instantiate(TWO_PADS, 'Test:R2', 'R1', '10k', 100, 50, rotation, side,
                            path='/abc', pads={'1': {'net': 'GND'}, '2': {'net': '/SIG'}})
        return read_board(BLANK[:-2] + '\t' + block + '\n)\n')

    def test_reads_position_orientation_side_and_nets(self):
        fp = self.board(90).footprints[0]

        self.assertEqual((fp.reference, fp.value, fp.lib_id, fp.x, fp.y, fp.rotation, fp.side),
                         ('R1', '10k', 'Test:R2', 100, 50, 90, 'front'))
        self.assertEqual(fp.path, '/abc')
        self.assertEqual([(p.number, p.net) for p in fp.pads], [('1', 'GND'), ('2', '/SIG')])

    def test_pad_positions_follow_the_footprint_rotation(self):
        pads = {p.number: (p.x, p.y) for p in self.board(90).footprints[0].pads}

        self.assertEqual(pads, {'1': (100, 51), '2': (100, 49)})

    def test_pad_size_swaps_with_a_quarter_turn(self):
        pad = self.board(90).footprints[0].pads[0]

        self.assertEqual((pad.width, pad.height), (1.2, 1.0))

    def test_the_footprint_box_comes_from_the_courtyard_and_rotates(self):
        self.assertEqual(self.board(0).footprints[0].box, (98.2, 49.2, 101.8, 50.8))
        self.assertEqual(self.board(90).footprints[0].box, (99.2, 48.2, 100.8, 51.8))

    def test_the_back_side_is_detected_and_pads_are_on_the_bottom_copper(self):
        board = self.board(0, 'back')

        self.assertEqual(board.footprints[0].side, 'back')
        self.assertEqual(board.footprints[0].pads[0].copper(board.copper_layers), ['B.Cu'])

    def test_reads_tracks_vias_zones_and_the_outline(self):
        text = (BLANK[:-2] + '\t' + render_segment(1, 2, 3, 2, 0.25, 'F.Cu', 'GND') + '\n\t'
                + render_via(5, 5, 0.6, 0.3, ('F.Cu', 'B.Cu'), 'GND') + '\n\t'
                + render_zone('GND', 'B.Cu', [(0, 0), (10, 0), (10, 10), (0, 10)], 0.2, 0.25) + '\n'
                + '\t(gr_rect (start 0 0) (end 20 10) (stroke (width 0.05) (type solid)) (fill no) (layer "Edge.Cuts"))\n)\n')

        board = read_board(text)

        self.assertEqual([(s.x1, s.y1, s.x2, s.width, s.layer, s.net) for s in board.segments], [(1, 2, 3, 0.25, 'F.Cu', 'GND')])
        self.assertEqual([(v.x, v.size, v.drill, v.net) for v in board.vias], [(5, 0.6, 0.3, 'GND')])
        self.assertEqual([(z.net, z.layers, len(z.points), z.filled) for z in board.zones], [('GND', ['B.Cu'], 4, False)])
        self.assertEqual(board.bounds, (0, 0, 20, 10))

    def test_a_header_only_board_is_empty(self):
        board = read_board(BLANK)

        self.assertEqual((board.footprints, board.bounds, board.copper_layers), ([], None, ['F.Cu', 'B.Cu']))

    def test_copper_layers_come_from_the_layers_section(self):
        text = BLANK[:-2] + '\t(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\n)\n'

        self.assertEqual(read_board(text).copper_layers, ['F.Cu', 'In1.Cu', 'B.Cu'])

    def test_nets_list_the_pads_that_carry_them(self):
        self.assertEqual(self.board().nets(), {'GND': [('R1', '1')], '/SIG': [('R1', '2')]})


class GeometryTest(TestCase):
    def test_point_and_segment_distances(self):
        self.assertAlmostEqual(point_segment((0, 1), (-1, 0), (1, 0)), 1)
        self.assertAlmostEqual(point_segment((3, 0), (-1, 0), (1, 0)), 2)
        self.assertEqual(segment_segment((0, 0), (2, 2), (0, 2), (2, 0)), 0)
        self.assertAlmostEqual(segment_segment((0, 0), (2, 0), (0, 1), (2, 1)), 1)
        self.assertTrue(segments_cross((0, 0), (2, 2), (0, 2), (2, 0)))

    def test_segment_to_pad_rectangle(self):
        self.assertAlmostEqual(segment_rect((-5, 1), (5, 1), (0, 0), 2, 1, 0), 0.5)
        self.assertEqual(segment_rect((-5, 0), (5, 0), (0, 0), 2, 1, 0), 0)
        self.assertAlmostEqual(point_rect((3, 0), (0, 0), 2, 2, 0), 2)

    def test_routable_angles(self):
        self.assertTrue(all(is_routable_angle((0, 0), end) for end in ((5, 0), (0, 5), (3, 3), (-4, 4))))
        self.assertFalse(is_routable_angle((0, 0), (5, 2)))
