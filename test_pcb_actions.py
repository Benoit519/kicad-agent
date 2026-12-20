from pcb_actions import MAX_ACTIONS, PcbActionError, Rules, build_pcb
from pcb_checks import Netlist
from pcb_model import read_board
from test_pcb_fixtures import BLANK, EditorCase, action, comp, netlist, node

SYNC = action('sync_from_schematic')


def add(ref, x, y, lib='Test:R2', **extra):
    return action('add_footprint', reference=ref, lib_id=lib, x=str(x), y=str(y), **extra)


def place(ref, x, y, **extra):
    return action('place_footprint', reference=ref, x=str(x), y=str(y), **extra)


def outline(x=100, y=100, w=40, h=30, **extra):
    return action('set_outline', x=str(x), y=str(y), width=str(w), height=str(h), **extra)


class SyncTest(EditorCase):
    def test_adds_the_footprints_the_schematic_assigns_with_nets_and_links(self):
        editor = self.placed(SYNC)
        board = editor.board

        self.assertEqual(sorted(fp.reference for fp in board.footprints), ['C1', 'R1', 'R2'])
        r1 = board.footprint('R1')
        self.assertEqual([(p.number, p.net) for p in r1.pads], [('1', 'GND'), ('2', '+3V3')])
        self.assertEqual(r1.path, '/r1-id')
        self.assertEqual(r1.value, '10k')
        self.assertEqual(board.footprint('R2').pads[1].net, 'unconnected-(R2-Pad2)')

    def test_reports_parts_without_a_footprint_instead_of_guessing(self):
        editor = self.placed(SYNC)

        self.assertIn('Skipped: U1 has no footprint assigned in the schematic', editor.changes)

    def test_new_footprints_form_a_grid_beside_the_board_without_overlapping(self):
        editor = self.placed(outline(), SYNC)
        boxes = [fp.box for fp in editor.board.footprints]

        self.assertTrue(all(box[0] > 140 for box in boxes))
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                self.assertTrue(a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], (a, b))
        self.assertEqual({fp.reference: (fp.rotation, fp.side) for fp in editor.board.footprints}['R1'], (0, 'front'))

    def test_a_second_sync_has_nothing_to_do(self):
        first = self.placed(SYNC)
        second = self.run_actions(self.editor(first.text), SYNC)

        self.assertIn('Skipped: U1 has no footprint assigned in the schematic', second.changes)
        self.assertEqual(second.text, first.text)

    def test_existing_footprints_get_their_nets_and_value_updated(self):
        free = self.run_actions(self.editor(nets=Netlist()), add('R1', 10, 10))
        self.assertEqual([p.net for p in free.board.footprint('R1').pads], ['', ''])

        editor = self.run_actions(self.editor(free.text), SYNC)
        r1 = editor.board.footprint('R1')

        self.assertEqual([p.net for p in r1.pads], ['GND', '+3V3'])
        self.assertEqual((r1.path, r1.value), ('/r1-id', '10k'))
        self.assertTrue(any(line.startswith('Update nets') for line in editor.changes), editor.changes)

    def test_stale_nets_are_replaced_and_removed(self):
        editor = self.placed(SYNC)
        changed = netlist()
        changed.nets = {'GND': [node('R1', '1')], 'NEW': [node('R1', '2')]}
        again = self.run_actions(self.editor(editor.text, changed), SYNC)
        r1 = again.board.footprint('R1')

        self.assertEqual([p.net for p in r1.pads], ['GND', 'NEW'])
        self.assertEqual([p.net for p in again.board.footprint('C1').pads], ['', ''])

    def test_a_different_footprint_in_the_schematic_is_only_reported(self):
        editor = self.placed(add('R1', 10, 10, lib='Test:Q3'), SYNC)

        self.assertTrue(any('uses Test:Q3 but the schematic says Test:R2' in line for line in editor.changes))
        self.assertEqual(editor.board.footprint('R1').lib_id, 'Test:Q3')

    def test_without_a_schematic_there_is_nothing_to_sync_with(self):
        editor = self.editor(nets=Netlist())
        editor.netlist = None

        with self.assertRaises(PcbActionError):
            editor.apply(SYNC)

    def test_an_unknown_library_footprint_is_skipped_not_fatal(self):
        nets = netlist()
        nets.components['R2'] = comp('R2', 'Test:Missing')

        editor = self.placed(SYNC, nets=nets)

        self.assertTrue(any(line.startswith('Skipped: R2') for line in editor.changes))
        self.assertIsNone(editor.board.footprint('R2'))


class AddFootprintTest(EditorCase):
    def test_a_free_part_has_no_nets(self):
        editor = self.placed(add('MH1', 5, 5, lib='Test:Q3'))

        fp = editor.board.footprint('MH1')
        self.assertEqual((fp.x, fp.y, fp.side), (5, 5, 'front'))
        self.assertEqual([p.net for p in fp.pads], ['', '', ''])

    def test_a_part_with_a_schematic_symbol_is_linked_and_wired(self):
        editor = self.placed(add('R1', 5, 5, angle='90', side='back'))

        fp = editor.board.footprint('R1')
        self.assertEqual([p.net for p in fp.pads], ['GND', '+3V3'])
        self.assertEqual((fp.rotation, fp.side, fp.path), (90, 'back', '/r1-id'))
        self.assertTrue(any('linked to the schematic symbol' in line for line in editor.changes))

    def test_the_value_can_be_overridden(self):
        editor = self.placed(add('R1', 5, 5, text='22k'))

        self.assertEqual(editor.board.footprint('R1').value, '22k')

    def test_refuses_duplicates_unknown_footprints_and_bad_input(self):
        editor = self.placed(add('R1', 5, 5))
        for bad in (add('R1', 9, 9), add('R9', 1, 1, lib='Test:Nope'), add('R9', 1, 1, lib='../x:y'),
                    add('9R', 1, 1), add('R9', 'x', 1), add('R9', 1e9, 1), add('R9', 1, 1, side='top'),
                    add('R9', 1, 1, text='a"b')):
            with self.subTest(bad=bad), self.assertRaises(PcbActionError):
                editor.apply(bad)


class MoveTest(EditorCase):
    def setUp(self):
        super().setUp()
        self.base = self.placed(add('R1', 50, 40), add('C1', 60, 40, lib='Test:Q3'))

    def moved(self, *actions):
        return self.run_actions(self.editor(self.base.text), *actions)

    def test_place_moves_the_origin_and_the_pads_with_it(self):
        editor = self.moved(place('R1', 70, 30))

        fp = editor.board.footprint('R1')
        self.assertEqual((fp.x, fp.y), (70, 30))
        self.assertEqual([(p.x, p.y) for p in fp.pads], [(69, 30), (71, 30)])
        self.assertEqual(editor.expected['R1'], {'x': 70, 'y': 30, 'rotation': 0, 'side': 'front'})

    def test_place_with_an_angle_turns_pads_and_their_stored_angle(self):
        editor = self.moved(place('R1', 70, 30, angle='90'))

        fp = editor.board.footprint('R1')
        self.assertEqual([(p.x, p.y, p.angle) for p in fp.pads], [(70, 31, 90), (70, 29, 90)])

    def test_place_keeps_the_orientation_when_none_is_given(self):
        editor = self.moved(place('R1', 70, 30, angle='90'), place('R1', 80, 30))

        self.assertEqual(editor.board.footprint('R1').rotation, 90)

    def test_shift_and_rotate_are_relative(self):
        editor = self.moved(action('shift_footprint', reference='R1', x='2.5', y='-1'),
                            action('rotate_footprint', reference='R1', angle='90'),
                            action('rotate_footprint', reference='R1', angle='90'))

        fp = editor.board.footprint('R1')
        self.assertEqual((fp.x, fp.y, fp.rotation), (52.5, 39, 180))
        self.assertEqual([(p.x, p.y) for p in fp.pads], [(53.5, 39), (51.5, 39)])

    def test_a_full_turn_changes_nothing_visible(self):
        editor = self.moved(action('rotate_footprint', reference='R1', angle='90'),
                            action('rotate_footprint', reference='R1', angle='-90'))

        self.assertEqual([(p.x, p.y, p.angle) for p in editor.board.footprint('R1').pads], [(49, 40, 0), (51, 40, 0)])

    def test_flip_mirrors_top_to_bottom_and_back_again(self):
        flipped = self.moved(action('flip_footprint', reference='C1'))
        fp = flipped.board.footprint('C1')

        self.assertEqual(fp.side, 'back')
        self.assertEqual([(p.x, p.y) for p in fp.pads], [(59, 40.95), (59, 39.05), (61, 40)])
        self.assertEqual(flipped.expected['C1']['side'], 'back')
        again = self.run_actions(self.editor(flipped.text), action('flip_footprint', reference='C1'))
        self.assertEqual([(p.x, p.y) for p in again.board.footprint('C1').pads], [(59, 39.05), (59, 40.95), (61, 40)])

    def test_place_on_the_other_side_keeps_the_requested_orientation(self):
        editor = self.moved(place('R1', 70, 30, angle='90', side='back'))

        fp = editor.board.footprint('R1')
        self.assertEqual((fp.side, fp.rotation), ('back', 90))
        self.assertEqual(editor.expected['R1'], {'x': 70, 'y': 30, 'rotation': 90, 'side': 'back'})

    def test_a_locked_footprint_does_not_move_until_unlocked(self):
        locked = self.moved(action('lock_footprint', reference='R1'))
        self.assertTrue(locked.board.footprint('R1').locked)
        for kind, fields in (('place_footprint', dict(x='1', y='1')), ('shift_footprint', dict(x='1', y='1')),
                             ('rotate_footprint', dict(angle='90')), ('flip_footprint', {}),
                             ('delete_footprint', {})):
            with self.subTest(kind=kind), self.assertRaisesRegex(PcbActionError, 'locked'):
                locked.apply(action(kind, reference='R1', **fields))

        unlocked = self.run_actions(self.editor(locked.text), action('unlock_footprint', reference='R1'), place('R1', 1, 1))
        self.assertFalse(unlocked.board.footprint('R1').locked)
        self.assertEqual(unlocked.board.footprint('R1').x, 1)

    def test_delete_removes_exactly_one_footprint(self):
        editor = self.moved(action('delete_footprint', reference='R1'))

        self.assertEqual([fp.reference for fp in editor.board.footprints], ['C1'])
        self.assertEqual(editor.deleted, {'R1'})
        self.assertNotIn('R1', editor.expected)

    def test_change_footprint_keeps_place_side_and_nets(self):
        base = self.placed(add('R1', 50, 40, angle='90', side='back'))
        editor = self.run_actions(self.editor(base.text), action('change_footprint', reference='R1', lib_id='Test:Q3'))

        fp = editor.board.footprint('R1')
        self.assertEqual((fp.lib_id, fp.x, fp.y, fp.rotation, fp.side, fp.value), ('Test:Q3', 50, 40, 90, 'back', '10k'))
        self.assertEqual([p.net for p in fp.pads], ['GND', '+3V3', ''])
        self.assertTrue(any('Note: the schematic assigns Test:R2 to R1' in line for line in editor.changes))

    def test_change_footprint_reports_nets_it_cannot_keep(self):
        nets = netlist()
        nets.nets['X'] = [node('R1', '3')]
        base = self.placed(add('R1', 50, 40, lib='Test:Q3'), nets=nets)
        self.assertEqual(base.board.footprint('R1').pads[2].net, 'X')
        both = self.run_actions(self.editor(base.text, nets), action('change_footprint', reference='R1', lib_id='Test:R2'))

        self.assertEqual([p.net for p in both.board.footprint('R1').pads], ['GND', '+3V3'])
        self.assertTrue(any('pads 3 do not exist in the new footprint' in line for line in both.changes), both.changes)

    def test_unknown_or_invalid_targets_are_refused(self):
        editor = self.editor(self.base.text)
        for bad in (place('R9', 1, 1), place('R1', 1, 1, angle='400'), place('R1', 1, 1, side='left'),
                    action('rotate_footprint', reference='R1', angle='x'), action('shift_footprint', reference='bad', x='1', y='1')):
            with self.subTest(bad=bad), self.assertRaises(PcbActionError):
                editor.apply(bad)


class OutlineAndTextTest(EditorCase):
    def test_the_outline_is_a_rectangle_and_replaces_the_previous_one(self):
        editor = self.placed(outline(10, 20, 30, 40), outline(0, 0, 50, 60))

        self.assertEqual(editor.board.bounds, (0, 0, 50, 60))
        self.assertEqual(len(editor.board.edges), 1)

    def test_rounded_corners_keep_the_same_bounds(self):
        editor = self.placed(outline(0, 0, 50, 60, size='5'))

        self.assertEqual(len(editor.board.edges), 8)
        for value, expected in zip(editor.board.bounds, (0, 0, 50, 60)):
            self.assertAlmostEqual(value, expected, places=4)

    def test_the_radius_cannot_exceed_half_the_short_side(self):
        with self.assertRaises(PcbActionError):
            self.placed(outline(0, 0, 50, 20, size='11'))

    def test_a_degenerate_outline_is_refused(self):
        with self.assertRaises(PcbActionError):
            self.placed(outline(0, 0, 0, 20))

    def test_text_goes_on_a_text_layer(self):
        editor = self.placed(action('add_text', text='REV A', x='5', y='6', size='1.5'))

        self.assertIn('(gr_text "REV A"', editor.text)
        self.assertIn('(layer "F.SilkS")', editor.text)

    def test_text_on_a_copper_layer_or_with_quotes_is_refused(self):
        editor = self.editor()
        for bad in (action('add_text', text='x', x='1', y='1', layer='F.Cu'), action('add_text', text='a"b', x='1', y='1'),
                    action('add_text', text='', x='1', y='1')):
            with self.subTest(bad=bad), self.assertRaises(PcbActionError):
                editor.apply(bad)


class CopperTest(EditorCase):
    def setUp(self):
        super().setUp()
        self.base = self.placed(outline(), add('R1', 110, 110), add('C1', 110, 120), add('R2', 120, 115))

    def more(self, *actions):
        return self.run_actions(self.editor(self.base.text), *actions)

    def test_a_straight_route_joins_the_two_pad_centres(self):
        editor = self.more(action('route', points=['R1.1', 'C1.1'], layer='F.Cu'))

        (seg,) = editor.board.segments
        self.assertEqual((seg.x1, seg.y1, seg.x2, seg.y2, seg.net, seg.layer, seg.width), (109, 110, 109, 120, 'GND', 'F.Cu', 0.2))
        self.assertEqual(editor.connections, [('R1.1', 'C1.1', 'GND')])

    def test_an_off_axis_route_uses_45_degree_corners(self):
        editor = self.more(place('C1', 115, 118), action('route', points=['R1.1', 'C1.1'], layer='F.Cu', width='0.3'))

        segments = editor.board.segments
        self.assertEqual(len(segments), 2)
        self.assertEqual((segments[0].x1, segments[0].y1), (109, 110))
        self.assertEqual((segments[-1].x2, segments[-1].y2), (114, 118))
        for seg in segments:
            dx, dy = abs(seg.x2 - seg.x1), abs(seg.y2 - seg.y1)
            self.assertTrue(dx < 1e-6 or dy < 1e-6 or abs(dx - dy) < 1e-6, seg)
            self.assertEqual(seg.width, 0.3)

    def test_a_route_that_would_touch_another_net_is_refused_with_the_reason(self):
        editor = self.more(place('R2', 109, 115, angle='90'))

        with self.assertRaisesRegex(PcbActionError, r'no clean route.*pad R2\.\d'):
            editor.apply(action('route', points=['R1.1', 'C1.1'], layer='F.Cu'))
        self.assertEqual(editor.board.segments, [])

    def test_the_route_layer_must_have_the_pad_copper(self):
        with self.assertRaisesRegex(PcbActionError, 'not on B.Cu'):
            self.more(action('route', points=['R1.1', 'C1.1'], layer='B.Cu'))

    def test_the_two_ends_must_share_a_net(self):
        with self.assertRaisesRegex(PcbActionError, r'R1\.2 is on net \+3V3, not GND'):
            self.more(action('route', points=['R1.1', 'R1.2'], net='GND', layer='F.Cu'))

    def test_a_route_between_a_pad_and_a_free_point_takes_the_pad_net(self):
        editor = self.more(action('route', points=['R1.1', '109,105'], layer='F.Cu'))

        self.assertEqual(editor.board.segments[0].net, 'GND')
        self.assertEqual(editor.connections, [])

    def test_a_route_needs_a_net_from_somewhere(self):
        with self.assertRaisesRegex(PcbActionError, 'neither end is a pad'):
            self.more(action('route', points=['105,105', '106,106'], layer='F.Cu'))

    def test_a_track_follows_the_given_points_and_checks_every_segment(self):
        editor = self.more(action('add_track', net='GND', layer='F.Cu', width='0.4', points=['R1.1', '109,115', '109,120']))

        self.assertEqual(len(editor.board.segments), 2)
        with self.assertRaisesRegex(PcbActionError, '45 degrees'):
            self.more(action('add_track', net='GND', layer='F.Cu', width='', points=['R1.1', '112,115']))

    def test_a_track_cannot_cross_another_net(self):
        editor = self.more(action('add_track', net='GND', layer='F.Cu', width='', points=['R1.1', '109,115', '109,120']))
        with self.assertRaisesRegex(PcbActionError, 'track of net GND'):
            self.run_actions(self.editor(editor.text), action('add_track', net='+3V3', layer='F.Cu', width='',
                                                              points=['R1.2', '109.1,111.9', '109.1,119']))

    def test_unknown_nets_come_with_suggestions(self):
        with self.assertRaisesRegex(PcbActionError, 'did you mean .*3V3'):
            self.more(action('add_track', net='3V3', layer='F.Cu', width='', points=['R1.1', '109,115']))
        with self.assertRaisesRegex(PcbActionError, 'unknown net'):
            self.more(action('ripup', net='NOPE'))

    def test_tracks_must_stay_inside_the_outline(self):
        with self.assertRaisesRegex(PcbActionError, 'leaves the board outline'):
            self.more(action('add_track', net='GND', layer='F.Cu', width='', points=['R1.1', '109,100.1']))

    def test_vias_join_the_outer_layers_and_keep_clear_of_other_nets(self):
        editor = self.more(action('add_via', net='GND', x='105', y='105'))

        (via,) = editor.board.vias
        self.assertEqual((via.x, via.y, via.size, via.drill, via.layers, via.net), (105, 105, 0.6, 0.3, ['F.Cu', 'B.Cu'], 'GND'))
        with self.assertRaisesRegex(PcbActionError, 'via refused'):
            self.more(action('add_via', net='GND', x='110.5', y='110'))
        with self.assertRaisesRegex(PcbActionError, 'outside the board outline'):
            self.more(action('add_via', net='GND', x='100.2', y='105'))
        with self.assertRaisesRegex(PcbActionError, 'drill'):
            self.more(action('add_via', net='GND', x='105', y='105', size='0.5', drill='0.45'))

    def test_ripup_removes_only_the_nets_copper(self):
        editor = self.more(action('route', points=['R1.1', 'C1.1'], layer='F.Cu'), action('add_via', net='GND', x='105', y='105'),
                           action('add_via', net='+3V3', x='130', y='105'), action('ripup', net='GND'))

        self.assertEqual(editor.board.segments, [])
        self.assertEqual([v.net for v in editor.board.vias], ['+3V3'])
        with self.assertRaises(PcbActionError):
            editor.apply(action('ripup', net='GND'))

    def test_ripup_can_be_limited_to_a_layer_and_spares_the_vias(self):
        editor = self.more(action('route', points=['R1.1', 'C1.1'], layer='F.Cu'), action('add_via', net='GND', x='105', y='105'),
                           action('ripup', net='GND', layer='F.Cu'))

        self.assertEqual((editor.board.segments, len(editor.board.vias)), ([], 1))

    def test_track_width_changes_every_segment_of_the_net(self):
        editor = self.more(action('route', points=['R1.1', 'C1.1'], layer='F.Cu'), action('set_track_width', net='GND', width='0.5'))

        self.assertEqual([s.width for s in editor.board.segments], [0.5])
        with self.assertRaises(PcbActionError):
            editor.apply(action('set_track_width', net='GND', width='0.5'))

    def test_a_zone_covers_the_outline_inset_by_the_edge_clearance(self):
        editor = self.more(action('add_zone', net='GND', layer='B.Cu'))

        (zone,) = editor.board.zones
        self.assertEqual((zone.net, zone.layers, zone.points[0], zone.points[2]), ('GND', ['B.Cu'], (100.3, 100.3), (139.7, 129.7)))
        self.assertTrue(editor.fill)

    def test_a_zone_without_an_outline_needs_a_rectangle(self):
        editor = self.placed(add('R1', 10, 10))
        with self.assertRaisesRegex(PcbActionError, 'no board outline'):
            editor.apply(action('add_zone', net='GND', layer='F.Cu'))
        editor.apply(action('add_zone', net='GND', layer='F.Cu', x='0', y='0', width='20', height='20'))
        self.assertEqual(len(editor.board.zones), 1)

    def test_fill_zones_needs_a_zone(self):
        with self.assertRaises(PcbActionError):
            self.more(action('fill_zones'))
        editor = self.more(action('add_zone', net='GND', layer='B.Cu'), action('fill_zones'))
        self.assertTrue(editor.fill)

    def test_other_copper_layers_are_refused(self):
        with self.assertRaisesRegex(PcbActionError, 'copper layer'):
            self.more(action('add_zone', net='GND', layer='In1.Cu'))


class BuildTest(EditorCase):
    def build(self, actions, text=BLANK):
        return build_pcb(actions, text, self.libs, self.folder, Rules(), netlist(), 'demo.kicad_sch')

    def test_collects_the_changes_and_expectations(self):
        built = self.build([outline(), add('R1', 110, 110), action('delete_footprint', reference='R1')])

        self.assertEqual(built.errors, [])
        self.assertEqual(len(built.changes), 3)
        self.assertEqual(built.deleted, {'R1'})
        self.assertFalse(built.fill)
        self.assertIsNotNone(read_board(built.text))

    def test_the_first_failure_stops_the_plan_and_names_the_command(self):
        built = self.build([add('R1', 1, 1), add('R1', 2, 2), add('R2', 3, 3)])

        self.assertEqual(len(built.errors), 1)
        self.assertTrue(built.errors[0].startswith('command 2 (add_footprint): R1 is already on the board'))

    def test_a_plan_is_limited_in_size(self):
        built = self.build([action('fill_zones')] * (MAX_ACTIONS + 1))

        self.assertIn('too many commands', built.errors[0])

    def test_undo_cannot_be_mixed_with_other_commands(self):
        built = self.build([action('undo_last')])

        self.assertIn('undo cannot be combined', built.errors[0])
