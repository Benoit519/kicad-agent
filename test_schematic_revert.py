from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from schematic_revert import restore_backup, sha256_bytes, undo_problems, undo_target

BEFORE = b'(kicad_sch\r\n\t(version 1)\r\n)\r\n'
AFTER = b'(kicad_sch\r\n\t(version 1)\r\n\t(label "X")\n)\r\n'
REPORT = {'report': {'sheets': [{'violations': []}]}}


def exchange(run_id, status='applied', **extra):
    return {'run_id': run_id, 'outcome_status': status, 'changes': ['Add R2'], **extra}


class UndoTargetTest(TestCase):
    def test_the_latest_applied_modification_is_the_target(self):
        history = [exchange('a'), exchange('b', 'declined'), exchange('c', 'needs_clarification'), exchange('d')]

        target, reason = undo_target(history)

        self.assertEqual((target['run_id'], reason), ('d', ''))

    def test_an_undone_modification_is_skipped_and_the_one_before_becomes_the_target(self):
        history = [exchange('a'), exchange('b'), exchange('u', 'undone', undone_run_id='b')]

        self.assertEqual(undo_target(history)[0]['run_id'], 'a')

    def test_older_modifications_cannot_be_undone_out_of_order(self):
        target, reason = undo_target([exchange('a'), exchange('b')], run_id='a')

        self.assertIsNone(target)
        self.assertIn('most recent', reason)

    def test_nothing_to_undo(self):
        for history in ([], [exchange('a', 'declined')], [exchange('a'), exchange('u', 'undone', undone_run_id='a')]):
            with self.subTest(history=history):
                target, reason = undo_target(history)
                self.assertIsNone(target)
                self.assertIn('no applied modification', reason)


class RestoreTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name, 'p.kicad_sch')
        self.backup = Path(self.temp.name, 'p.kicad_sch.agent-backup-1')
        self.file.write_bytes(AFTER)
        self.backup.write_bytes(BEFORE)
        self.target = {'run_id': 'r1', 'backup': str(self.backup), 'before_sha256': sha256_bytes(BEFORE),
                       'after_sha256': sha256_bytes(AFTER), 'changes': ['Add R2', 'Connect R2.1 to C1.1']}
        for name in ('check_document', 'read_schematic'):
            patcher = patch(f'schematic_revert.{name}', return_value=REPORT)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_restores_the_exact_bytes_and_keeps_a_safety_copy_of_the_current_file(self):
        result = restore_backup(self.file, self.target, 'cli', make_backup=True)

        self.assertTrue(result['applied'])
        self.assertEqual(self.file.read_bytes(), BEFORE)
        self.assertEqual(Path(result['backup']).read_bytes(), AFTER)
        self.assertEqual(result['undone_run_id'], 'r1')
        self.assertEqual(result['after_sha256'], sha256_bytes(BEFORE))
        self.assertIn('Add R2; Connect R2.1 to C1.1', result['changes'][0])

    def test_a_simulation_leaves_no_safety_copy(self):
        result = restore_backup(self.file, self.target, 'cli', make_backup=False)

        self.assertIsNone(result['backup'])
        self.assertEqual(sorted(path.name for path in Path(self.temp.name).iterdir()),
                         ['p.kicad_sch', 'p.kicad_sch.agent-backup-1'])

    def test_refuses_when_the_file_changed_since_the_modification(self):
        self.file.write_bytes(AFTER + b'(user_edit)\n')

        result = restore_backup(self.file, self.target, 'cli', make_backup=True)

        self.assertFalse(result['applied'])
        self.assertIn('lose', result['errors'][0])
        self.assertEqual(self.file.read_bytes(), AFTER + b'(user_edit)\n')

    def test_refuses_a_missing_or_altered_backup(self):
        self.backup.write_bytes(BEFORE + b'tampered')
        altered = restore_backup(self.file, self.target, 'cli', make_backup=True)
        self.backup.unlink()
        missing = restore_backup(self.file, self.target, 'cli', make_backup=True)

        self.assertIn('cannot be trusted', altered['errors'][0])
        self.assertIn('missing', missing['errors'][0])
        self.assertEqual(self.file.read_bytes(), AFTER)

    def test_refuses_modifications_recorded_without_hashes(self):
        for missing in ('backup', 'before_sha256', 'after_sha256'):
            with self.subTest(missing=missing):
                target = {key: value for key, value in self.target.items() if key != missing}
                self.assertIn('not recorded', undo_problems(self.file, target)[0])

    def test_a_restored_file_that_kicad_cannot_read_is_put_back(self):
        with patch('schematic_revert.read_schematic', side_effect=RuntimeError('boom')):
            result = restore_backup(self.file, self.target, 'cli', make_backup=True)

        self.assertTrue(result['rolled_back'])
        self.assertEqual(self.file.read_bytes(), AFTER)
        self.assertEqual(sorted(path.name for path in Path(self.temp.name).iterdir()),
                         ['p.kicad_sch', 'p.kicad_sch.agent-backup-1'])

    def test_a_deleted_schematic_is_reported(self):
        self.file.unlink()

        self.assertIn('does not exist', undo_problems(self.file, self.target)[0])
