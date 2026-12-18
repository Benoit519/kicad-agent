from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from schematic_fix import (
    apply_in_place, apply_pwr_flags, approval_token, block_end, copy_project, propose_pwr_flags,
    symbol_instances,
)

LIBRARY = '(kicad_symbol_lib\n\t(symbol "PWR_FLAG"\n\t\t(property "Value" "PWR_FLAG (x)")\n\t)\n)\n'


def power_symbol(reference, value, x, y, lib_id='power:GND'):
    return (
        f'\t(symbol\n\t\t(lib_id "{lib_id}")\n\t\t(at {x} {y} 180)\n\t\t(uuid "u-{reference}")\n'
        f'\t\t(property "Reference" "{reference}"\n\t\t\t(at {x} {y} 0)\n\t\t)\n'
        f'\t\t(property "Value" "{value}"\n\t\t\t(at {x} {y} 0)\n\t\t)\n\t)\n'
    )


def schematic(*symbols):
    return ('(kicad_sch\n\t(version 20261130)\n\t(uuid "root-id")\n\t(lib_symbols\n'
            '\t\t(symbol "power:GND")\n\t)\n' + ''.join(symbols) + ')\n')


def violation(reference, kind='power_pin_not_driven'):
    return {'type': kind, 'severity': 'error', 'description': 'Input Power pin not driven',
            'items': [{'description': f'Symbol {reference} Pin 1 [Power input, Line]'}]}


class SchematicFixTest(TestCase):
    def test_block_end_ignores_parentheses_inside_strings(self):
        text = '(a "x ) (" (b))'

        self.assertEqual(block_end(text, 0), len(text))

    def test_proposes_one_flag_per_net(self):
        text = schematic(power_symbol('#PWR01', 'GND', '10', '20'), power_symbol('#PWR02', 'GND', '30', '40'),
                         power_symbol('#PWR03', '+3.3V', '50', '60'))

        proposals, skipped = propose_pwr_flags(
            text, [violation('#PWR01'), violation('#PWR02'), violation('#PWR03')])

        self.assertEqual([(p['net'], p['power_symbol'], p['x'], p['y']) for p in proposals],
                         [('GND', '#PWR01', '10', '20'), ('+3.3V', '#PWR03', '50', '60')])
        self.assertEqual(skipped, [])

    def test_skips_pins_that_are_not_power_symbols_and_other_violations(self):
        text = schematic(power_symbol('U1', 'IC', '1', '2', lib_id='Device:IC'))

        proposals, skipped = propose_pwr_flags(
            text, [violation('U1'), violation('U9'), violation('#PWR01', kind='pin_not_connected')])

        self.assertEqual(proposals, [])
        self.assertEqual(len(skipped), 2)

    def test_apply_adds_library_symbol_once_and_numbers_flags_after_existing_ones(self):
        text = schematic(power_symbol('#FLG01', 'PWR_FLAG', '0', '0', lib_id='power:PWR_FLAG'),
                         power_symbol('#PWR01', 'GND', '10', '20'))
        proposals = [{'net': 'GND', 'power_symbol': '#PWR01', 'x': '10', 'y': '20'}]

        result = apply_pwr_flags(text, proposals, LIBRARY, 'demo')

        self.assertEqual(result.count('(symbol "power:PWR_FLAG"'), 1)
        self.assertIn('(reference "#FLG02")', result)
        self.assertIn('(at 10 20 90)', result)
        self.assertEqual(block_end(result, 0), len(result.rstrip()))
        self.assertEqual(apply_pwr_flags(result, [], LIBRARY, 'demo').count('(symbol "power:PWR_FLAG"'), 1)

    def test_symbol_instances_ignores_library_definitions(self):
        text = schematic(power_symbol('#PWR01', 'GND', '10', '20'))

        self.assertEqual([i['reference'] for i in symbol_instances(text)], ['#PWR01'])

    def test_copy_refuses_destination_inside_the_project_or_existing(self):
        with TemporaryDirectory() as temp:
            project = Path(temp, 'project')
            project.mkdir()
            (project / 'a.kicad_sch').write_text('x')
            Path(temp, 'taken').mkdir()

            with self.assertRaises(ValueError):
                copy_project(project.resolve(), project / 'inside')
            with self.assertRaises(FileExistsError):
                copy_project(project.resolve(), Path(temp, 'taken'))
            copy_project(project.resolve(), Path(temp, 'copy'))
            self.assertTrue(Path(temp, 'copy', 'a.kicad_sch').is_file())

    def test_copy_skips_databases_and_agent_backups_and_survives_a_locked_unrelated_file(self):
        with TemporaryDirectory() as temp:
            project = Path(temp, 'project')
            project.mkdir()
            for name in ('a.kicad_sch', 'runs.sqlite', 'runs.sqlite-shm', 'a.kicad_sch.agent-backup-1', 'notes.log'):
                (project / name).write_text('x')
            real_copy = shutil.copy2

            def locked_log(source, destination):
                if Path(source).name == 'notes.log':
                    raise PermissionError('locked')
                return real_copy(source, destination)

            with patch('schematic_fix.shutil.copy2', side_effect=locked_log):
                copy_project(project.resolve(), Path(temp, 'copy'))

            self.assertEqual(sorted(path.name for path in Path(temp, 'copy').iterdir()), ['a.kicad_sch'])

    def test_a_locked_kicad_file_still_fails_the_copy(self):
        with TemporaryDirectory() as temp:
            project = Path(temp, 'project')
            project.mkdir()
            (project / 'a.kicad_sch').write_text('x')

            with patch('schematic_fix.shutil.copy2', side_effect=PermissionError('locked')):
                with self.assertRaises(Exception):
                    copy_project(project.resolve(), Path(temp, 'copy'))


PROPOSALS = [{'net': 'GND', 'power_symbol': '#PWR01', 'x': '10', 'y': '20'}]


def erc_report(count):
    return {'report': {'sheets': [{'violations': [{'type': 'power_pin_not_driven', 'items': []}] * count}]}}


class ApplyInPlaceTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name, 'demo.kicad_sch')
        self.original = schematic(power_symbol('#PWR01', 'GND', '10', '20'))
        self.file.write_text(self.original, encoding='utf-8', newline='')

    def test_token_changes_with_the_file_or_the_proposal(self):
        token = approval_token('abc', PROPOSALS)

        self.assertEqual(token, approval_token('abc', PROPOSALS))
        self.assertNotEqual(token, approval_token('abd', PROPOSALS))
        self.assertNotEqual(token, approval_token('abc', []))

    @patch('schematic_fix.check_document', return_value=erc_report(0))
    def test_writes_the_original_and_keeps_a_backup(self, _):
        result = apply_in_place(self.file, PROPOSALS, LIBRARY, 'cli', violations_before=1)

        self.assertTrue(result['applied'])
        self.assertIn('power:PWR_FLAG', self.file.read_text(encoding='utf-8'))
        self.assertEqual(Path(result['backup']).read_text(encoding='utf-8'), self.original)
        self.assertFalse(self.file.with_name('demo.kicad_sch.agent-tmp').exists())

    @patch('schematic_fix.check_document', return_value=erc_report(3))
    def test_rolls_back_when_erc_gets_worse(self, _):
        result = apply_in_place(self.file, PROPOSALS, LIBRARY, 'cli', violations_before=1)

        self.assertFalse(result['applied'])
        self.assertTrue(result['rolled_back'])
        self.assertEqual(self.file.read_text(encoding='utf-8'), self.original)

    @patch('schematic_fix.check_document', side_effect=RuntimeError('kicad-cli failed'))
    def test_rolls_back_when_kicad_cannot_read_the_result(self, _):
        result = apply_in_place(self.file, PROPOSALS, LIBRARY, 'cli', violations_before=1)

        self.assertTrue(result['rolled_back'])
        self.assertIn('kicad-cli failed', result['error'])
        self.assertEqual(self.file.read_text(encoding='utf-8'), self.original)
