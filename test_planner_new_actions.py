from unittest import TestCase

from kicad_planner import PlanSyntaxError, build_plan_prompt, describe_action, parse_action, parse_plan
from schematic_actions import ROTATIONS

COMMANDS = {
    'move R1 50.8 66.04': ('move_component', {'reference': 'R1', 'x': '50.8', 'y': '66.04'}),
    'shift R1 -12.7 0': ('shift_component', {'reference': 'R1', 'x': '-12.7', 'y': '0'}),
    'rotate R1 90': ('rotate_component', {'reference': 'R1', 'value': '90'}),
    'rotate R1 -90': ('rotate_component', {'reference': 'R1', 'value': '-90'}),
    'mirror Q1 x': ('mirror_component', {'reference': 'Q1', 'value': 'x'}),
    'note "Power section"': ('add_note', {'value': 'Power section', 'x': '', 'y': ''}),
    'note "Power section" 25.4 30': ('add_note', {'value': 'Power section', 'x': '25.4', 'y': '30'}),
    'note Hello': ('add_note', {'value': 'Hello'}),
    'rename_net VIN IN': ('rename_net', {'net': 'VIN', 'value': 'IN'}),
    'add_sheet PSU psu.kicad_sch': ('add_sheet', {'reference': 'PSU', 'value': 'psu.kicad_sch', 'x': '', 'y': ''}),
    'add_sheet PSU psu.kicad_sch 100 50': ('add_sheet', {'reference': 'PSU', 'value': 'psu.kicad_sch', 'x': '100', 'y': '50'}),
    'sheet_pin PSU VIN input': ('add_sheet_pin', {'reference': 'PSU', 'field_name': 'VIN', 'value': 'input'}),
    'in PSU': ('select_sheet', {'value': 'PSU'}),
    'in /': ('select_sheet', {'value': '/'}),
    'in ..': ('select_sheet', {'value': '..'}),
    'connect PSU/VOUT R2.1': ('connect_pins', {'pin_a': 'PSU/VOUT', 'pin_b': 'R2.1', 'field_name': ''}),
    'connect R1.1 R2.1 wire': ('connect_pins', {'pin_a': 'R1.1', 'pin_b': 'R2.1', 'field_name': 'wire'}),
    'connect R1.1 net CLK global': ('connect_pins', {'pin_a': 'R1.1', 'net': 'CLK', 'field_name': 'global'}),
    'set_flag R1 dnp yes': ('set_flag', {'reference': 'R1', 'field_name': 'dnp', 'value': 'yes'}),
}


class NewCommandsTest(TestCase):
    def test_every_new_command_parses_into_the_expected_action(self):
        for command, (kind, fields) in COMMANDS.items():
            with self.subTest(command=command):
                action = parse_action(command)
                self.assertEqual(action.kind, kind)
                for name, value in fields.items():
                    self.assertEqual(getattr(action, name), value, name)

    def test_a_command_survives_being_described_and_parsed_again(self):
        for command in COMMANDS:
            with self.subTest(command=command):
                action = parse_action(command)
                self.assertEqual(parse_action(describe_action(action)), action)

    def test_wrong_argument_counts_are_reported(self):
        for command in ('move R1 5', 'move R1 1 2 3', 'shift R1', 'rotate R1', 'mirror Q1', 'note', 'note "a" 5',
                        'rename_net A', 'add_sheet PSU', 'add_sheet PSU a.kicad_sch 5', 'sheet_pin PSU VIN', 'in',
                        'in A B', 'set_flag R1 dnp', 'connect R1.1 R2.1 wire extra'):
            with self.subTest(command=command), self.assertRaises(PlanSyntaxError):
                parse_action(command)

    def test_quotes_group_words_but_other_quote_characters_stay_literal(self):
        self.assertEqual(parse_action('note "two  words, and a \'quote\'"').value, "two  words, and a 'quote'")
        self.assertEqual(parse_action("add_component R2 Device:R 10k'x").value, "10k'x")

    def test_a_bad_plan_lists_every_bad_new_command(self):
        actions, errors = parse_plan(['move R1 5 6', 'rotate R1', 'in A B'])

        self.assertEqual(len(actions), 1)
        self.assertEqual(len(errors), 2)

    def test_rotation_table_has_the_four_quarter_turns(self):
        self.assertEqual(sorted(ROTATIONS), [0, 90, 180, 270])


class PromptTest(TestCase):
    PARTS = [
        {'reference': 'R1', 'lib_id': 'Device:R', 'pins': ['1', '2'], 'x': '50.8', 'y': '66.04', 'rotation': 90,
         'mirror': 'y', 'sheet': '/'},
        {'reference': 'R2', 'lib_id': 'Device:R', 'pins': ['1', '2'], 'x': '76.2', 'y': '50.8', 'rotation': 0,
         'mirror': '', 'sheet': '/PSU'},
    ]

    def prompt(self, **extra):
        return build_plan_prompt(self.PARTS, {}, [], 'move things', **extra)

    def test_positions_orientations_and_sheets_are_shown_for_every_part(self):
        prompt = self.prompt(paper='; the sheet is A4, 297 x 210 mm')

        self.assertIn('R1 (Device:R) at (50.8, 66.04) turned 90 mirrored y pins 1,2', prompt)
        self.assertIn('[/PSU] R2 (Device:R) at (76.2, 50.8) turned 0 pins 1,2', prompt)
        self.assertIn('the sheet is A4, 297 x 210 mm', prompt)

    def test_the_sheet_tree_appears_only_for_a_hierarchical_design(self):
        flat = self.prompt(hierarchy=['/ (p.kicad_sch, the top sheet)'])
        deep = self.prompt(hierarchy=['/ (p.kicad_sch, the top sheet)', '/PSU (psu.kicad_sch) pins: VIN input'])

        self.assertNotIn('Sheets of the design', flat)
        self.assertIn('Sheets of the design', deep)
        self.assertIn('/PSU (psu.kicad_sch) pins: VIN input', deep)

    def test_the_catalog_lists_every_new_command(self):
        prompt = self.prompt()

        for word in ('- move REF X Y', '- shift REF DX DY', '- rotate REF ANGLE', '- mirror REF x|y', '- note "TEXT"',
                     '- rename_net OLD NEW', '- add_sheet NAME', '- sheet_pin SHEET PIN', '- in NAME',
                     'connect SHEET/PIN', 'REF.PIN REF.PIN wire', 'net NETNAME global', '- set_flag REF'):
            self.assertIn(word, prompt)
