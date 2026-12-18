import re
from unittest import TestCase

from schematic_actions import Action, build_edits, instance_property, parse_instances, verify
from test_schematic_actions import NO_LIBS, RESISTOR, POWER_GND, inventory


def full_instance(reference, x, y, lib_id='Device:R', value='R'):
    return (
        f'\t(symbol\n\t\t(lib_id "{lib_id}")\n\t\t(at {x} {y} 0)\n\t\t(unit 1)\n'
        f'\t\t(property "Reference" "{reference}"\n\t\t\t(at 0 0 0)\n\t\t)\n'
        f'\t\t(property "Value" "{value}"\n\t\t\t(at 0 0 0)\n\t\t)\n'
        '\t\t(pin "1"\n\t\t\t(uuid "p1")\n\t\t)\n\t\t(pin "2"\n\t\t\t(uuid "p2")\n\t\t)\n'
        f'\t\t(instances\n\t\t\t(project "demo"\n\t\t\t\t(path "/root-id"\n\t\t\t\t\t(reference "{reference}")\n'
        '\t\t\t\t\t(unit 1)\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n'
    )


def label(name, x, y):
    return f'\t(label "{name}"\n\t\t(at {x} {y} 0)\n\t\t(effects\n\t\t)\n\t\t(uuid "l-{name}")\n\t)\n'


def power(reference, x, y):
    return (f'\t(symbol\n\t\t(lib_id "power:GND")\n\t\t(at {x} {y} 0)\n\t\t(unit 1)\n'
            f'\t\t(property "Reference" "{reference}"\n\t\t\t(at 0 0 0)\n\t\t)\n'
            '\t\t(property "Value" "GND"\n\t\t\t(at 0 0 0)\n\t\t)\n\t)\n')


def wire(x1, y1, x2, y2):
    return f'\t(wire\n\t\t(pts\n\t\t\t(xy {x1} {y1}) (xy {x2} {y2})\n\t\t)\n\t\t(uuid "w")\n\t)\n'


def document(*items):
    return ('(kicad_sch\n\t(version 20261130)\n\t(uuid "root-id")\n\t(lib_symbols\n\t\t'
            + RESISTOR.format(name='Device:R') + '\n\t\t' + POWER_GND + '\n\t)\n' + ''.join(items) + ')\n')


# R1 pins sit at (50.8, 62.23) and (50.8, 69.85); R3 pins at (90, 62.23) and (90, 69.85).
SPLIT = inventory(('SIG', ['R1.1', 'R3.1']), ('unconnected-(R1-Pad2)', ['R1.2']),
                  ('unconnected-(R3-Pad2)', ['R3.2']))


def edit(text, *actions, inv=SPLIT):
    return build_edits(list(actions), text, inv, NO_LIBS)


class LineEndingTest(TestCase):
    def bare_lf(self, text):
        return len(re.findall(r'(?<!\r)\n', text))

    def test_a_crlf_file_stays_crlf_after_every_kind_of_edit(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04),
                        label('SIG', 50.8, 62.23), power('#PWR01', 50.8, 69.85)).replace('\n', '\r\n')

        built = edit(text,
                     Action(kind='set_property', reference='R1', field_name='MPN', value='X'),
                     Action(kind='rename_component', reference='R3', value='R4'),
                     Action(kind='disconnect_pin', pin_a='R1.1'),
                     Action(kind='no_connect', pin_a='R1.1'),
                     Action(kind='delete_component', reference='R4'))

        self.assertEqual(built.errors, [])
        self.assertEqual(self.bare_lf(built.text), 0)
        self.assertIn('\r\n', built.text)

    def test_an_lf_file_stays_lf(self):
        text = document(full_instance('R1', 50.8, 66.04))

        built = edit(text, Action(kind='no_connect', pin_a='R1.2'))

        self.assertEqual(built.errors, [])
        self.assertNotIn('\r', built.text)

    def test_a_failed_plan_does_not_change_line_endings(self):
        text = document(full_instance('R1', 50.8, 66.04)).replace('\n', '\r\n')

        built = edit(text, Action(kind='delete_component', reference='R9'))

        self.assertEqual(len(built.errors), 1)
        self.assertEqual(self.bare_lf(built.text), 0)


class DeleteComponentTest(TestCase):
    def test_removes_the_symbol_and_the_labels_and_power_symbols_on_its_pins(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04),
                        label('SIG', 50.8, 62.23), label('SIG', 90, 62.23), power('#PWR01', 50.8, 69.85))

        built = edit(text, Action(kind='delete_component', reference='R1'))

        self.assertEqual(built.errors, [])
        self.assertEqual([item['reference'] for item in parse_instances(built.text)], ['R3'])
        self.assertEqual(built.text.count('(label "SIG"'), 1)
        self.assertIn('(at 90 62.23 0)', built.text)
        self.assertNotIn('#PWR01', built.text)

    def test_keeps_attachments_that_are_wired_or_belong_to_another_component(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04),
                        label('SIG', 50.8, 62.23), power('#PWR01', 50.8, 69.85), wire(50.8, 62.23, 70, 62.23))

        built = edit(text, Action(kind='delete_component', reference='R1'))

        self.assertIn('(label "SIG"', built.text)
        self.assertNotIn('#PWR01', built.text)

    def test_power_symbols_and_unknown_components_cannot_be_deleted(self):
        text = document(full_instance('R1', 50.8, 66.04), power('#PWR01', 5, 5))

        self.assertIn('power symbols', edit(text, Action(kind='delete_component', reference='#PWR01')).errors[0])
        self.assertIn('not a component', edit(text, Action(kind='delete_component', reference='R9')).errors[0])

    def test_a_component_added_earlier_in_the_plan_can_be_deleted_again(self):
        text = document(full_instance('R1', 50.8, 66.04))
        added = Action(kind='add_component', reference='R7', lib_id='Device:R')

        built = build_edits([added, Action(kind='delete_component', reference='R7')], text, SPLIT,
                            self._libs_with_resistor())

        self.assertEqual(built.errors, [])
        self.assertEqual([item['reference'] for item in parse_instances(built.text)], ['R1'])

    def _libs_with_resistor(self):
        from pathlib import Path
        from tempfile import mkdtemp
        from schematic_actions import Libraries
        root = Path(mkdtemp())
        self.addCleanup(lambda: __import__('shutil').rmtree(root, ignore_errors=True))
        (root / 'symbols').mkdir()
        (root / 'symbols' / 'Device.kicad_sym').write_text(
            '(kicad_symbol_lib\n\t' + RESISTOR.format(name='R') + '\n)\n', encoding='utf-8')
        return Libraries(root / 'symbols', root / 'footprints')


class RenameTest(TestCase):
    def test_updates_the_reference_field_and_the_instances_block(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04))

        built = edit(text, Action(kind='rename_component', reference='R1', value='R10'))

        self.assertEqual(built.errors, [])
        self.assertEqual(sorted(item['reference'] for item in parse_instances(built.text)), ['R10', 'R3'])
        self.assertIn('(reference "R10")', built.text)
        self.assertNotIn('"R1"', built.text)

    def test_refuses_taken_or_malformed_references_and_power_symbols(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04), power('#PWR01', 5, 5))
        for action, message in (
                (Action(kind='rename_component', reference='R1', value='R3'), 'already exists'),
                (Action(kind='rename_component', reference='R1', value='r 1'), 'look like'),
                (Action(kind='rename_component', reference='#PWR01', value='R9'), 'look like')):
            with self.subTest(action=action):
                self.assertIn(message, edit(text, action).errors[0])

    def test_later_commands_use_the_new_name(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04))

        built = edit(text, Action(kind='rename_component', reference='R1', value='R10'),
                     Action(kind='connect_pins', pin_a='R10.2', pin_b='R3.2'))

        self.assertEqual(built.errors, [])
        self.assertIn('(label "R10_2-R3_2"', built.text)


class DisconnectTest(TestCase):
    def test_removes_the_label_that_attaches_the_pin(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04),
                        label('SIG', 50.8, 62.23), label('SIG', 90, 62.23))

        built = edit(text, Action(kind='disconnect_pin', pin_a='R1.1'))

        self.assertEqual(built.errors, [])
        self.assertEqual(built.text.count('(label "SIG"'), 1)
        self.assertIn('(at 90 62.23 0)', built.text)

    def test_refuses_wired_pins_and_pins_without_an_attachment(self):
        wired = document(full_instance('R1', 50.8, 66.04), wire(50.8, 62.23, 60, 62.23))
        bare = document(full_instance('R1', 50.8, 66.04))

        self.assertIn('wire', edit(wired, Action(kind='disconnect_pin', pin_a='R1.1')).errors[0])
        self.assertIn('no label', edit(bare, Action(kind='disconnect_pin', pin_a='R1.1')).errors[0])

    def test_a_disconnected_pin_can_be_reconnected_in_the_same_plan(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04),
                        label('SIG', 50.8, 62.23), label('SIG', 90, 62.23))

        built = edit(text, Action(kind='disconnect_pin', pin_a='R1.1'),
                     Action(kind='connect_pins', pin_a='R1.1', pin_b='R1.2'))

        self.assertEqual(built.errors, [])


class NoConnectTest(TestCase):
    def test_marks_an_unconnected_pin(self):
        text = document(full_instance('R1', 50.8, 66.04))

        built = edit(text, Action(kind='no_connect', pin_a='R1.2'))

        self.assertEqual(built.errors, [])
        self.assertIn('(no_connect\n\t\t(at 50.8 69.85)', built.text)

    def test_refuses_connected_pins_and_duplicates(self):
        text = document(full_instance('R1', 50.8, 66.04))

        self.assertIn('connected to something', edit(text, Action(kind='no_connect', pin_a='R1.1')).errors[0])
        twice = edit(text, Action(kind='no_connect', pin_a='R1.2'), Action(kind='no_connect', pin_a='R1.2'))
        self.assertIn('already has a no-connect marker', twice.errors[0])

    def test_a_no_connect_marker_is_removed_with_its_component(self):
        text = document(full_instance('R1', 50.8, 66.04))

        built = edit(text, Action(kind='no_connect', pin_a='R1.2'), Action(kind='delete_component', reference='R1'))

        self.assertEqual(built.errors, [])
        self.assertNotIn('no_connect', built.text)


class SetPropertyTest(TestCase):
    def test_adds_a_missing_field_and_replaces_an_existing_one(self):
        text = document(full_instance('R1', 50.8, 66.04))

        added = edit(text, Action(kind='set_property', reference='R1', field_name='MPN', value='ERJ-3EKF'))
        replaced = edit(added.text, Action(kind='set_property', reference='R1', field_name='MPN', value='RC0603'))

        self.assertEqual(instance_property(added.text, 'R1', 'MPN'), 'ERJ-3EKF')
        self.assertEqual(instance_property(replaced.text, 'R1', 'MPN'), 'RC0603')
        self.assertEqual(replaced.text.count('(property "MPN"'), 1)
        self.assertEqual(len(parse_instances(replaced.text)), 1)

    def test_refuses_reserved_names_and_unsafe_text(self):
        text = document(full_instance('R1', 50.8, 66.04))
        cases = (('Reference', 'x'), ('Value', 'x'), ('ki_keywords', 'x'), ('1MPN', 'x'), ('M"PN', 'x'),
                 ('MPN', 'a"b'), ('MPN', 'a\\b'))
        for name, value in cases:
            with self.subTest(name=name, value=value):
                built = edit(text, Action(kind='set_property', reference='R1', field_name=name, value=value))
                self.assertEqual(len(built.errors), 1)
                self.assertEqual(built.text, text)


class ConnectToNewNetTest(TestCase):
    def test_a_pin_can_be_given_a_new_named_net(self):
        text = document(full_instance('R1', 50.8, 66.04))

        built = edit(text, Action(kind='connect_pins', pin_a='R1.2', net='SDA'))

        self.assertEqual(built.errors, [])
        self.assertIn('(label "SDA"\n\t\t(at 50.8 69.85 0)', built.text)

    def test_a_second_pin_can_join_the_new_net_in_the_same_plan(self):
        text = document(full_instance('R1', 50.8, 66.04), full_instance('R3', 90, 66.04))

        built = edit(text, Action(kind='connect_pins', pin_a='R1.2', net='SDA'),
                     Action(kind='connect_pins', pin_a='R3.2', net='SDA'))

        self.assertEqual(built.errors, [])
        self.assertEqual(built.text.count('(label "SDA"'), 2)

    def test_a_pin_already_on_another_named_net_is_still_refused(self):
        text = document(full_instance('R1', 50.8, 66.04))

        self.assertIn('merging named nets', edit(text, Action(kind='connect_pins', pin_a='R1.1', net='SDA')).errors[0])


class VerifyNewActionsTest(TestCase):
    BEFORE = inventory(('SIG', ['R1.1', 'R3.1']), ('unconnected-(R1-Pad2)', ['R1.2']),
                       ('unconnected-(R3-Pad2)', ['R3.2']))

    def test_a_named_net_may_lose_its_name_with_the_deleted_component_but_other_nets_may_not(self):
        before = inventory(('SIG', ['R1.1', 'R3.1']), ('KEEP', ['R3.2']), ('unconnected-(R1-Pad2)', ['R1.2']))
        after = inventory(('unconnected-(R3-Pad1)', ['R3.1']))

        problems = verify(before, after, [Action(kind='delete_component', reference='R1')])

        self.assertEqual(len(problems), 2)
        self.assertTrue(any('KEEP' in problem for problem in problems))
        self.assertFalse(any('SIG' in problem for problem in problems))

    def test_deleting_a_component_is_expected(self):
        after = inventory(('unconnected-(R3-Pad1)', ['R3.1']), ('unconnected-(R3-Pad2)', ['R3.2']))

        problems = verify(self.BEFORE, after, [Action(kind='delete_component', reference='R1')])

        self.assertEqual(problems, [])

    def test_a_component_that_is_still_present_after_deletion_is_reported(self):
        problems = verify(self.BEFORE, self.BEFORE, [Action(kind='delete_component', reference='R1')])

        self.assertTrue(any('still in the schematic' in problem for problem in problems))

    def test_rename_keeps_connectivity_under_the_new_name(self):
        after = inventory(('SIG', ['R10.1', 'R3.1']), ('unconnected-(R10-Pad2)', ['R10.2']),
                          ('unconnected-(R3-Pad2)', ['R3.2']))

        self.assertEqual(verify(self.BEFORE, after, [Action(kind='rename_component', reference='R1', value='R10')]), [])

    def test_a_neutral_plan_that_changes_connectivity_is_reported(self):
        after = inventory(('SIG', ['R1.1']), ('unconnected-(R3-Pad1)', ['R3.1']),
                          ('unconnected-(R1-Pad2)', ['R1.2']), ('unconnected-(R3-Pad2)', ['R3.2']))

        problems = verify(self.BEFORE, after, [Action(kind='set_field', reference='R1', field_name='Value', value='1k')])

        self.assertTrue(any('connectivity of the remaining components changed' in problem for problem in problems))

    def test_disconnect_is_checked_against_the_netlist(self):
        problems = verify(self.BEFORE, self.BEFORE, [Action(kind='disconnect_pin', pin_a='R1.1')])

        self.assertTrue(any('still connected to other pins' in problem for problem in problems))

    def test_no_connect_is_checked_against_the_erc_report(self):
        report = {'sheets': [{'violations': [{'type': 'pin_not_connected',
                                              'items': [{'description': 'Symbol R1 Pin 2 [Passive, Line]'}]}]}]}

        problems = verify(self.BEFORE, self.BEFORE, [Action(kind='no_connect', pin_a='R1.2')], report_after=report)

        self.assertTrue(any('still reported as not connected' in problem for problem in problems))
