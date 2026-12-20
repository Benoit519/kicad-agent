from pathlib import Path
from unittest.mock import patch

from pcb_execute import execute_pcb, restore_pcb, sha256_hex
from pcb_model import read_board
from schematic_fix import read_text
from test_pcb_actions import add, outline, place
from test_pcb_fixtures import BLANK, EditorCase, action, netlist


def report(violations=(), unconnected=(), parity=()):
    def entry(kind, severity='error', *spots):
        return {'type': kind, 'severity': severity, 'description': kind,
                'items': [{'description': f'item {x},{y}', 'x': x, 'y': y} for x, y in spots]}
    return {'violations': [entry(*item) if isinstance(item, tuple) else entry(item) for item in violations],
            'unconnected': [entry('unconnected_items', 'error', *spots) for spots in unconnected],
            'parity': [entry(*item) if isinstance(item, tuple) else entry(item) for item in parity]}


class ExecuteCase(EditorCase):
    def setUp(self):
        super().setUp()
        self.board = self.folder / 'demo.kicad_pcb'
        self.board.write_bytes(BLANK.replace('\n', '\r\n').encode('utf-8'))
        (self.folder / 'demo.kicad_sch').write_text('(kicad_sch)', encoding='utf-8')
        self.reports = []
        self.drc_calls = []
        self.positions = None

        def fake_drc(cli, board, **kwargs):
            self.drc_calls.append(kwargs)
            if isinstance(self.reports, Exception):
                raise self.reports
            return self.reports.pop(0) if len(self.reports) > 1 else self.reports[0]

        def fake_positions(cli, board):
            if self.positions is not None:
                return self.positions
            return {fp.reference: {'x': fp.x, 'y': fp.y, 'rotation': fp.rotation % 360, 'side': fp.side}
                    for fp in read_board(read_text(board)).footprints}

        for name, value in (('run_drc', fake_drc), ('export_positions', fake_positions)):
            patcher = patch(f'pcb_execute.{name}', side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (('read_netlist', netlist()), ('footprints_dir', self.libs)):
            patcher = patch(f'pcb_execute.{name}', return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.reports = [report(['invalid_outline']), report(['invalid_outline'])]

    def run_plan(self, *actions, backup=True):
        return execute_pcb(self.board, list(actions), 'cli', make_backup=backup)

    def backups(self):
        return sorted(path.name for path in self.folder.glob('*.agent-backup-*'))


class ApplyTest(ExecuteCase):
    def test_the_board_is_written_after_a_backup_of_the_original_bytes(self):
        original = self.board.read_bytes()

        result = self.run_plan(outline(), add('R1', 110, 110))

        self.assertTrue(result['applied'], result)
        (backup,) = self.folder.glob('*.agent-backup-*')
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(result['backup'], str(backup))
        self.assertEqual(result['before_sha256'], sha256_hex(original))
        self.assertEqual(result['after_sha256'], sha256_hex(self.board.read_bytes()))
        self.assertEqual([entry['file'] for entry in result['files']], ['demo.kicad_pcb'])
        self.assertEqual(len(read_board(read_text(self.board)).footprints), 1)
        self.assertEqual(len(result['changes']), 2)

    def test_a_simulation_makes_no_backup(self):
        result = self.run_plan(outline(), backup=False)

        self.assertTrue(result['applied'])
        self.assertEqual(self.backups(), [])
        self.assertIsNone(result['backup'])

    def test_reports_drc_counts_and_the_new_findings_except_unrouted_connections(self):
        self.reports = [report(['invalid_outline']), report(['clearance'], unconnected=[((1, 1), (2, 2))])]

        result = self.run_plan(add('R1', 110, 110))

        self.assertEqual(result['drc_before'], {'invalid_outline': 1})
        self.assertEqual(result['drc_after'], {'clearance': 1, 'unconnected_items': 1})
        self.assertEqual([item['type'] for item in result['new_violations']], ['clearance'])

    def test_ignored_rules_are_not_counted(self):
        self.reports = [report(), report([('missing_courtyard', 'ignore')])]

        self.assertEqual(self.run_plan(add('R1', 110, 110))['drc_after'], {})

    def test_the_drc_runs_with_the_schematic_parity_and_refills_zones_only_when_there_are_some(self):
        self.run_plan(add('R1', 110, 110))
        self.assertTrue(all(call['parity'] for call in self.drc_calls))
        self.assertFalse(any(call['refill'] for call in self.drc_calls))
        self.drc_calls.clear()

        self.run_plan(add('C1', 120, 110), action('add_zone', net='GND', layer='B.Cu', x='0', y='0', width='20', height='20'))
        self.assertTrue(any(call.get('refill') for call in self.drc_calls))

    def test_filling_zones_has_kicad_refill_and_save_the_board(self):
        self.run_plan(add('R1', 110, 110), action('add_zone', net='GND', layer='B.Cu', x='0', y='0', width='20', height='20'))

        self.assertIn({'refill': True, 'save': True}, self.drc_calls)

    def test_no_netlist_is_read_for_plans_that_do_not_need_it(self):
        with patch('pcb_execute.read_netlist') as read_netlist:
            self.run_plan(outline())

        read_netlist.assert_not_called()


class RefusalTest(ExecuteCase):
    def test_a_plan_with_an_error_writes_nothing(self):
        original = self.board.read_bytes()

        result = self.run_plan(add('R1', 1, 1), place('R9', 2, 2))

        self.assertFalse(result['applied'])
        self.assertFalse(result['rolled_back'])
        self.assertIn('command 2', result['errors'][0])
        self.assertEqual((self.board.read_bytes(), self.backups()), (original, []))

    def test_a_plan_that_changes_nothing_is_refused(self):
        self.assertTrue(self.run_plan(add('R1', 110, 110))['applied'])
        again = self.run_plan(action('unlock_footprint', reference='R1'))

        self.assertFalse(again['applied'])
        self.assertEqual(again['errors'], ['The commands would not change the board'])


class RollbackTest(ExecuteCase):
    def assert_rolled_back(self, result, original, fragment, kept=()):
        self.assertFalse(result['applied'], result)
        self.assertTrue(result['rolled_back'])
        self.assertIn(fragment, result['error'])
        self.assertEqual(self.board.read_bytes(), original)
        self.assertEqual(self.backups(), list(kept))

    def test_a_short_circuit_created_by_the_plan_restores_the_file(self):
        original = self.board.read_bytes()
        self.reports = [report(), report([('shorting_items', 'error', (5, 5))])]

        self.assert_rolled_back(self.run_plan(add('R1', 110, 110)), original, 'creates a shorting_items')

    def test_crossing_tracks_created_by_the_plan_restore_the_file(self):
        original = self.board.read_bytes()
        self.reports = [report(), report([('tracks_crossing', 'error', (5, 5))])]

        self.assert_rolled_back(self.run_plan(add('R1', 110, 110)), original, 'tracks_crossing')

    def test_an_existing_short_is_not_blamed_on_the_plan(self):
        shorted = report([('shorting_items', 'error', (5, 5))])
        self.reports = [shorted, shorted]

        self.assertTrue(self.run_plan(add('R1', 110, 110))['applied'])

    def test_kicad_reading_a_footprint_elsewhere_restores_the_file(self):
        original = self.board.read_bytes()
        self.positions = {'R1': {'x': 1.0, 'y': 2.0, 'rotation': 0.0, 'side': 'front'}}

        self.assert_rolled_back(self.run_plan(add('R1', 110, 110)), original, 'KiCad reads R1 at (1.000, 2.000)')

    def test_a_different_side_or_orientation_is_caught(self):
        original = self.board.read_bytes()
        for wrong in ({'rotation': 45.0}, {'side': 'back'}):
            with self.subTest(wrong=wrong):
                self.positions = {'R1': {'x': 110.0, 'y': 110.0, 'rotation': 0.0, 'side': 'front', **wrong}}
                self.reports = [report(), report()]
                self.assert_rolled_back(self.run_plan(add('R1', 110, 110)), original, 'KiCad reads R1')

    def test_a_footprint_missing_from_the_position_list_is_not_an_error(self):
        self.positions = {}

        self.assertTrue(self.run_plan(add('R1', 110, 110))['applied'])

    def test_a_deleted_footprint_that_is_still_there_is_caught(self):
        self.run_plan(add('R1', 110, 110))
        original = self.board.read_bytes()
        self.positions = {'R1': {'x': 110.0, 'y': 110.0, 'rotation': 0.0, 'side': 'front'}}
        self.reports = [report(), report()]

        self.assert_rolled_back(self.run_plan(action('delete_footprint', reference='R1')), original, 'R1 is still on the board',
                                self.backups())

    def test_a_track_whose_pads_kicad_still_calls_unconnected_restores_the_file(self):
        base = self.run_plan(outline(), add('R1', 110, 110), add('C1', 110, 120))
        self.assertTrue(base['applied'])
        original = self.board.read_bytes()
        kept = self.backups()
        self.reports = [report(), report(unconnected=[((109.0, 110.0), (109.0, 120.0))])]

        result = self.run_plan(action('route', points=['R1.1', 'C1.1'], layer='F.Cu'))

        self.assert_rolled_back(result, original, 'R1.1 and C1.1 are still not connected on GND', kept)

    def test_a_connected_track_is_accepted_when_other_connections_remain(self):
        self.run_plan(outline(), add('R1', 110, 110), add('C1', 110, 120))
        self.reports = [report(), report(unconnected=[((111.0, 110.0), (111.0, 120.0))])]

        self.assertTrue(self.run_plan(action('route', points=['R1.1', 'C1.1'], layer='F.Cu'))['applied'])

    def test_a_kicad_failure_restores_the_file_and_removes_the_backup(self):
        original = self.board.read_bytes()
        calls = iter([report(), RuntimeError('kicad-cli exited with code 4: boom')])

        def flaky(cli, board, **kwargs):
            value = next(calls)
            if isinstance(value, Exception):
                raise value
            return value

        with patch('pcb_execute.run_drc', side_effect=flaky):
            result = self.run_plan(add('R1', 110, 110))

        self.assert_rolled_back(result, original, 'boom')


class UndoTest(ExecuteCase):
    def applied(self):
        original = self.board.read_bytes()
        result = self.run_plan(add('R1', 110, 110))
        return original, {**result, 'run_id': 'abc', 'files': result['files']}

    def test_restores_the_backup_after_checking_nothing_changed_since(self):
        original, target = self.applied()

        result = restore_pcb(self.board, target, 'cli', make_backup=True)

        self.assertTrue(result['applied'], result)
        self.assertEqual(self.board.read_bytes(), original)
        self.assertEqual(result['undone_run_id'], 'abc')
        self.assertEqual(result['after_sha256'], sha256_hex(original))
        self.assertEqual(len(self.backups()), 2)
        self.assertIn('Restore demo.kicad_pcb as it was before', result['changes'][0])

    def test_refuses_when_the_board_was_edited_after_the_modification(self):
        _, target = self.applied()
        self.board.write_bytes(self.board.read_bytes() + b' ')

        result = restore_pcb(self.board, target, 'cli', make_backup=True)

        self.assertFalse(result['applied'])
        self.assertIn('changed after that modification', result['errors'][0])

    def test_refuses_when_the_backup_was_tampered_with(self):
        _, target = self.applied()
        Path(target['backup']).write_bytes(b'x')

        self.assertIn('cannot be trusted', restore_pcb(self.board, target, 'cli', make_backup=True)['errors'][0])

    def test_puts_the_modified_board_back_when_kicad_cannot_read_the_restored_one(self):
        _, target = self.applied()
        modified = self.board.read_bytes()
        calls = iter([report(), RuntimeError('cannot read')])

        def flaky(cli, board, **kwargs):
            value = next(calls)
            if isinstance(value, Exception):
                raise value
            return value

        with patch('pcb_execute.run_drc', side_effect=flaky):
            result = restore_pcb(self.board, target, 'cli', make_backup=True)

        self.assertTrue(result['rolled_back'])
        self.assertEqual(self.board.read_bytes(), modified)
        self.assertEqual(len(self.backups()), 1)
