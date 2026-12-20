"""The board editor against the real kicad-cli. Skipped when KiCad 11 is not installed."""
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from pcb_actions import PcbAction
from pcb_checks import export_positions, run_drc
from pcb_execute import execute_pcb, restore_pcb
from pcb_model import read_board
from schematic_actions import Action, execute
from schematic_fix import read_text
from sheet_render import new_sheet_text

CANDIDATES = [os.environ.get('KICAD_CLI', ''), r'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe', shutil.which('kicad-cli') or '']
CLI = next((path for path in CANDIDATES if path and Path(path).is_file()), '')
PROJECT = '{"meta": {"filename": "demo.kicad_pro", "version": 3}}'
BLANK_BOARD = '(kicad_pcb\n\t(version 20261031)\n\t(generator "pcbnew")\n\t(generator_version "11.0")\n)\n'


def act(kind, **fields):
    return PcbAction(kind=kind, **fields)


@skipUnless(CLI, 'kicad-cli 11 not found (set KICAD_CLI)')
class RealKiCadTest(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.template = Path(cls.temp.name, 'template')
        cls.template.mkdir()
        root = cls.template / 'demo.kicad_sch'
        root.write_text(new_sheet_text('(version 20261130)\n(generator_version "11.0")'), encoding='utf-8')
        (cls.template / 'demo.kicad_pro').write_text(PROJECT, encoding='utf-8')
        (cls.template / 'demo.kicad_pcb').write_text(BLANK_BOARD, encoding='utf-8')
        result = execute(root, [
            Action(kind='add_component', reference='R1', lib_id='Device:R', value='10k', footprint='Resistor_SMD:R_0805_2012Metric'),
            Action(kind='add_component', reference='C1', lib_id='Device:C', value='100n', footprint='Capacitor_SMD:C_0805_2012Metric'),
            Action(kind='connect_pins', pin_a='R1.1', pin_b='C1.1', net='SIG'),
            Action(kind='connect_pins', pin_a='R1.2', net='GND'),
            Action(kind='connect_pins', pin_a='C1.2', net='GND')], CLI, make_backup=False, rollback_on_erc_worse=False)
        assert result['applied'], result

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.work = TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.folder = Path(self.work.name, 'proj')
        shutil.copytree(self.template, self.folder)
        self.board = self.folder / 'demo.kicad_pcb'

    def apply(self, *actions, backup=True):
        result = execute_pcb(self.board, list(actions), CLI, make_backup=backup)
        self.assertTrue(result['applied'], result)
        return result

    def test_sync_places_routes_and_kicad_agrees(self):
        synced = self.apply(act('sync_from_schematic'))
        self.assertEqual(synced['drc_after'].get('missing_footprint', 0), 0)
        self.assertNotIn('footprint_symbol_mismatch', synced['drc_after'])
        nets = read_board(read_text(self.board)).nets()
        self.assertEqual(sorted(nets), ['/GND', '/SIG'])

        built = self.apply(
            act('set_outline', x='100', y='100', width='40', height='30', size='2'),
            act('place_footprint', reference='R1', x='110', y='110'),
            act('place_footprint', reference='C1', x='118', y='116', angle='90', side='back'),
            act('flip_footprint', reference='R1'), act('flip_footprint', reference='R1'))
        self.assertNotIn('lib_footprint_mismatch', built['drc_after'])
        placed = export_positions(CLI, self.board)
        self.assertEqual({k: (round(v['x'], 3), round(v['y'], 3), v['rotation'], v['side']) for k, v in placed.items()},
                         {'R1': (110.0, 110.0, 0.0, 'front'), 'C1': (118.0, 116.0, 90.0, 'back')})

        r1 = read_board(read_text(self.board)).footprint('R1').pads[0]
        c1 = read_board(read_text(self.board)).footprint('C1').pads[0]
        self.assertEqual(r1.net, c1.net)

    def test_a_route_removes_the_unrouted_connection_kicad_reported(self):
        self.apply(act('sync_from_schematic'),
                   act('set_outline', x='100', y='100', width='40', height='30'),
                   act('place_footprint', reference='R1', x='110', y='110'),
                   act('place_footprint', reference='C1', x='116', y='114'))
        before = run_drc(CLI, self.board)

        routed = self.apply(act('route', points=['R1.1', 'C1.1'], layer='F.Cu', width='0.3'))
        after = run_drc(CLI, self.board)

        self.assertEqual(len(after['unconnected']), len(before['unconnected']) - 1)
        self.assertEqual(routed['drc_after'].get('shorting_items', 0), 0)
        self.assertGreaterEqual(len(read_board(read_text(self.board)).segments), 1)

    def test_a_zone_is_filled_by_kicad_and_the_whole_change_can_be_undone(self):
        self.apply(act('sync_from_schematic'), act('set_outline', x='100', y='100', width='40', height='30'),
                   act('place_footprint', reference='R1', x='110', y='110'),
                   act('place_footprint', reference='C1', x='116', y='114'))
        original = self.board.read_bytes()

        result = self.apply(act('add_zone', net='/GND', layer='B.Cu'))
        zone = read_board(read_text(self.board)).zones[0]

        self.assertTrue(zone.filled)
        self.assertEqual(zone.net, '/GND')
        target = {**result, 'run_id': 'r1'}
        undone = restore_pcb(self.board, target, CLI, make_backup=True)
        self.assertTrue(undone['applied'], undone)
        self.assertEqual(self.board.read_bytes(), original)
