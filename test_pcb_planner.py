from unittest import TestCase

from pcb_actions import PcbAction, Rules
from pcb_model import read_board
from pcb_planner import (PCB_HELP, SYNC_REQUEST, PcbSyntaxError, build_pcb_prompt, describe_board, describe_pcb_action,
                         parse_pcb_action, parse_pcb_plan, unrouted_pairs)
from test_pcb_fixtures import BLANK, EditorCase, action, netlist
from test_pcb_actions import add, outline

LINES = [
    'sync',
    'add_footprint R5 Resistor_SMD:R_0603_1608Metric 120 80',
    'add_footprint R5 Resistor_SMD:R_0603_1608Metric 120 80 90',
    'add_footprint R5 Resistor_SMD:R_0603_1608Metric 120 80 90 back',
    'add_footprint R5 Resistor_SMD:R_0603_1608Metric 120 80 90 front 10k',
    'add_footprint R5 Resistor_SMD:R_0603_1608Metric 120 80 back 10k',
    'add_footprint MH1 MountingHole:MountingHole_3.2mm_M3 5 5',
    'place R1 10 20',
    'place R1 10 20 90',
    'place R1 10 20 back',
    'place R1 10 20 -90 back',
    'shift R1 2 -3.5',
    'rotate R1 90',
    'flip R1',
    'lock R1',
    'unlock R1',
    'delete_footprint R1',
    'change_footprint R1 Resistor_SMD:R_0805_2012Metric',
    'outline 100 100 60 40',
    'outline 100 100 60 40 3',
    'route R1.1 C1.1',
    'route R1.1 C1.1 B.Cu',
    'route R1.1 105,90 0.3',
    'route R1.1 C1.1 F.Cu 0.25',
    'track GND F.Cu 0.4 R1.1 105,90 C1.1',
    'track /SIG B.Cu - R1.1 C1.1',
    'via GND 105 90',
    'via GND 105 90 0.8 0.4',
    'ripup GND',
    'ripup GND F.Cu',
    'track_width GND 0.5',
    'zone GND B.Cu',
    'zone GND B.Cu 100 100 60 40',
    'fill_zones',
    'text "REV A" 150 135',
    'text "REV A" 150 135 B.SilkS 1.5',
    'undo',
]


class ParseTest(TestCase):
    def test_every_command_round_trips_through_describe(self):
        for line in LINES:
            with self.subTest(line=line):
                parsed = parse_pcb_action(line)
                self.assertEqual(parse_pcb_action(describe_pcb_action(parsed)), parsed)

    def test_the_footprint_placement_options_are_read_in_order(self):
        found = parse_pcb_action('add_footprint R5 A:B 1 2 90 back 10k')

        self.assertEqual((found.angle, found.side, found.text), ('90', 'back', '10k'))
        found = parse_pcb_action('add_footprint R5 A:B 1 2 22k')
        self.assertEqual((found.angle, found.side, found.text), ('', '', '22k'))
        found = parse_pcb_action('place R1 1 2 -45 back')
        self.assertEqual((found.kind, found.angle, found.side), ('place_footprint', '-45', 'back'))

    def test_route_takes_a_layer_and_a_width_in_any_order(self):
        found = parse_pcb_action('route R1.1 C1.1 0.3 B.Cu')

        self.assertEqual((found.points, found.layer, found.width), (['R1.1', 'C1.1'], 'B.Cu', '0.3'))

    def test_a_track_takes_a_dash_for_the_default_width(self):
        found = parse_pcb_action('track GND F.Cu - R1.1 105,90 C1.1')

        self.assertEqual((found.net, found.layer, found.width, found.points), ('GND', 'F.Cu', '', ['R1.1', '105,90', 'C1.1']))

    def test_quoted_text_keeps_its_spaces(self):
        self.assertEqual(parse_pcb_action('text "Made in KiCad" 1 2').text, 'Made in KiCad')

    def test_bad_commands_are_rejected_with_the_reason(self):
        for bad, reason in (('', 'empty'), ('fly R1', 'unknown command'), ('place R1 1', 'takes 3-5'),
                            ('place R1 1 2 90 front extra', 'takes 3-5'), ('place R1 1 2 up', 'unexpected'),
                            ('sync now', 'takes 0-0'), ('route R1.1', 'takes 2-4'), ('route R1.1 C1.1 sideways', 'neither a copper layer'),
                            ('via GND 1 2 3', 'via NET X Y'), ('zone GND B.Cu 1 2', 'zone NET LAYER'),
                            ('track GND F.Cu 0.2 R1.1', 'takes 5-40'), ('outline 1 2 3', 'takes 4-5'),
                            ('add_footprint R5 A:B 1', 'takes 4-7')):
            with self.subTest(bad=bad), self.assertRaisesRegex(PcbSyntaxError, reason):
                parse_pcb_action(bad)

    def test_a_plan_reports_each_bad_line_by_number(self):
        actions, errors = parse_pcb_plan(['sync', 'fly', 'place R1 1 2', 'rotate'])

        self.assertEqual([a.kind for a in actions], ['sync_from_schematic', 'place_footprint'])
        self.assertEqual(len(errors), 2)
        self.assertTrue(errors[0].startswith("command 2 ('fly')"))
        self.assertTrue(errors[1].startswith("command 4 ('rotate')"))

    def test_the_help_lists_every_verb_the_parser_knows(self):
        for verb in ('sync', 'add_footprint', 'place', 'shift', 'rotate', 'flip', 'lock', 'delete_footprint',
                     'change_footprint', 'outline', 'route', 'track', 'via', 'ripup', 'track_width', 'zone',
                     'fill_zones', 'text', 'undo'):
            self.assertIn(f'- {verb}', PCB_HELP)
        self.assertIn('unlock REF', PCB_HELP)


class DescribeBoardTest(EditorCase):
    def facts(self, editor, report=None, nets=None):
        return describe_board(read_board(editor.text), report or {'unconnected': []}, netlist() if nets is None else nets, Rules())

    def test_lists_the_outline_rules_footprints_and_nets(self):
        editor = self.placed(outline(), add('R1', 110, 110), add('C1', 110, 120, side='back'))

        text = '\n'.join(self.facts(editor))

        self.assertIn('Board outline: top-left (100, 100), 40 x 30 mm.', text)
        self.assertIn('clearance 0.2', text)
        self.assertIn('R1 Test:R2 "10k" at (110, 110) turned 0 front size 3.6x1.6 pads 1:GND(109,110) 2:+3V3(111,110)', text)
        self.assertIn('C1 Test:R2 "100n" at (110, 120) turned 0 back', text)
        self.assertIn('GND: R1.1 C1.1', text)

    def test_says_what_is_missing_from_the_board_and_when_there_is_no_outline(self):
        editor = self.placed(add('R1', 110, 110))

        text = '\n'.join(self.facts(editor))

        self.assertIn('Board outline: none yet', text)
        self.assertIn('not on the board yet (sync adds those with a footprint): C1 (Test:R2), R2 (Test:R2), U1 (no footprint assigned)', text)

    def test_without_a_schematic_it_says_sync_is_unavailable(self):
        lines = describe_board(read_board(BLANK), {'unconnected': []}, None, Rules())

        self.assertIn('There is no schematic next to this board, so sync is not available.', lines)

    def test_summarises_the_copper_already_drawn(self):
        editor = self.placed(outline(), add('R1', 110, 110), add('C1', 110, 120),
                             action('route', points=['R1.1', 'C1.1'], layer='F.Cu'), action('add_via', net='GND', x='105', y='105'))

        text = '\n'.join(self.facts(editor))

        self.assertIn('[1 track segments, 1 vias, 0 zones]', text)

    def test_unrouted_connections_are_found_from_the_positions_kicad_reports(self):
        editor = self.placed(add('R1', 110, 110), add('C1', 110, 120))
        report = {'unconnected': [{'type': 'unconnected_items', 'severity': 'error',
                                   'items': [{'description': 'Pad', 'x': 109.0, 'y': 110.0}, {'description': 'Pad', 'x': 109.0, 'y': 120.0}]},
                                  {'type': 'unconnected_items', 'severity': 'error',
                                   'items': [{'description': 'Track end', 'x': 1.0, 'y': 1.0}, {'description': 'Pad', 'x': 109.0, 'y': 120.0}]}]}

        self.assertEqual(unrouted_pairs(read_board(editor.text), report), ['GND: R1.1 - C1.1'])
        self.assertIn('Connections still unrouted (net: pad - pad): GND: R1.1 - C1.1.', '\n'.join(self.facts(editor, report)))


class PromptTest(TestCase):
    def test_the_prompt_carries_the_catalog_the_request_and_the_board(self):
        prompt = build_pcb_prompt(['Board outline: none yet.'], 'place R1 at 10 10')

        self.assertIn('closed catalog', prompt)
        self.assertIn('- route A B', prompt)
        self.assertIn('User request: place R1 at 10 10', prompt)
        self.assertIn('State of the saved board:\nBoard outline: none yet.', prompt)

    def test_errors_and_history_are_added_when_present(self):
        prompt = build_pcb_prompt(['x'], 'again', ['command 1 (route): no clean route'], '1. user: "outline" -> applied')

        self.assertIn('Your previous plan was rejected', prompt)
        self.assertIn('- command 1 (route): no clean route', prompt)
        self.assertIn('Earlier exchanges about this board', prompt)
        self.assertIn('1. user: "outline" -> applied', prompt)

    def test_the_default_request_is_the_synchronisation(self):
        self.assertEqual(SYNC_REQUEST, 'Update the PCB from the schematic.')
