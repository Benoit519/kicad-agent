from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from schematic_inventory import check_document, read_schematic


class SchematicInventoryTest(unittest.TestCase):
    def test_reads_netlist_without_modifying_source(self):
        outputs = []

        def fake_cli(command, **kwargs):
            self.assertEqual(command[:5], ['kicad-cli', 'sch', 'export', 'netlist', '--format'])
            self.assertEqual(command[5], 'kicadxml')
            self.assertEqual(Path(command[-1]), schematic.resolve())
            output = Path(command[command.index('--output') + 1])
            self.assertNotEqual(output.parent, schematic.parent)
            outputs.append(output)
            output.write_text(
                '<export><components><comp ref="U1"><value>Demo</value></comp></components>'
                '<nets><net name="+3V3"><node ref="U1" pin="1"/></net></nets></export>',
                encoding='utf-8',
            )
            return CompletedProcess(command, 0, stdout='', stderr='')

        with TemporaryDirectory() as temp_dir:
            schematic = Path(temp_dir) / 'demo.kicad_sch'
            schematic.write_bytes(b'original schematic')
            with patch('schematic_inventory.subprocess.run', side_effect=fake_cli):
                inventory = read_schematic(schematic, 'kicad-cli')

            self.assertEqual(schematic.read_bytes(), b'original schematic')
            self.assertFalse(outputs[0].exists())

        self.assertEqual(inventory['source'], 'disk')
        self.assertFalse(inventory['includes_unsaved_changes'])
        self.assertEqual(inventory['components'], [
            {'reference': 'U1', 'value': 'Demo', 'footprint': ''},
        ])
        self.assertEqual(inventory['nets'], [
            {'name': '+3V3', 'connections': [{'reference': 'U1', 'pin': '1'}]},
        ])

    def test_surfaces_cli_failure(self):
        with TemporaryDirectory() as temp_dir:
            schematic = Path(temp_dir) / 'demo.kicad_sch'
            schematic.touch()
            failure = CompletedProcess([], 3, stdout='', stderr='Could not load schematic')
            with patch('schematic_inventory.subprocess.run', return_value=failure):
                with self.assertRaisesRegex(RuntimeError, 'code 3: Could not load schematic'):
                    read_schematic(schematic, 'kicad-cli')

    def test_keeps_drc_violations_in_a_read_only_report(self):
        def fake_cli(command, **kwargs):
            self.assertEqual(command[1:5], ['pcb', 'drc', '--format', 'json'])
            self.assertNotIn('--save-board', command)
            self.assertNotIn('--exit-code-violations', command)
            output = Path(command[command.index('--output') + 1])
            output.write_text('{"violations":[{"type":"clearance"}]}', encoding='utf-8')
            return CompletedProcess(command, 0, stdout='', stderr='')

        with TemporaryDirectory() as temp_dir:
            board = Path(temp_dir) / 'demo.kicad_pcb'
            board.touch()
            with patch('schematic_inventory.subprocess.run', side_effect=fake_cli):
                result = check_document(board, 'kicad-cli', 'drc')

        self.assertEqual(result['source'], 'disk')
        self.assertFalse(result['includes_unsaved_changes'])
        self.assertEqual(result['report']['violations'], [{'type': 'clearance'}])