from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from schematic_actions import Action, Libraries, execute
from schematic_revert import restore_backup, sha256_bytes, undo_problems
from test_schematic_actions import RESISTOR, inventory
from test_schematic_moves import part, sheet

REPORT = {'report': {'sheets': [{'violations': []}]}}
INV = inventory(('/SIG', ['R1.1']), ('unconnected-(R1-Pad2)', ['R1.2']))


def add_sheet(name='PSU', file='psu.kicad_sch'):
    return Action(kind='add_sheet', reference=name, value=file)


class ProjectCase(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name, 'proj')
        self.folder.mkdir()
        self.root = self.folder / 'demo.kicad_sch'
        self.original = sheet(part('R1', 50.8, 66.04)).replace('\n', '\r\n').encode('utf-8')
        self.root.write_bytes(self.original)
        symbols = Path(self.temp.name, 'symbols')
        symbols.mkdir()
        (symbols / 'Device.kicad_sym').write_text('(kicad_symbol_lib\n\t' + RESISTOR.format(name='R') + '\n)\n',
                                                  encoding='utf-8')
        self.verdict = []
        for target, value in (('schematic_actions.libraries', Libraries(symbols, Path('none'))),
                              ('schematic_actions.read_schematic', INV),
                              ('schematic_actions.check_document', REPORT),
                              ('schematic_revert.read_schematic', INV),
                              ('schematic_revert.check_document', REPORT)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        verify = patch('schematic_actions.verify', side_effect=lambda *args, **kwargs: list(self.verdict))
        verify.start()
        self.addCleanup(verify.stop)

    def run_plan(self, *actions, backup=True):
        return execute(self.root, list(actions), 'cli', make_backup=backup, rollback_on_erc_worse=False)

    def names(self):
        return sorted(path.name for path in self.folder.iterdir())


class ExecuteMultiFileTest(ProjectCase):
    def test_the_root_is_backed_up_and_the_new_page_is_created(self):
        result = self.run_plan(add_sheet())

        self.assertTrue(result['applied'], result)
        files = {entry['file']: entry for entry in result['files']}
        self.assertEqual(set(files), {'demo.kicad_sch', 'psu.kicad_sch'})
        self.assertFalse(files['demo.kicad_sch']['created'])
        self.assertTrue(files['psu.kicad_sch']['created'])
        self.assertIsNone(files['psu.kicad_sch']['backup'])
        self.assertEqual(Path(files['demo.kicad_sch']['backup']).read_bytes(), self.original)
        self.assertEqual(result['backup'], files['demo.kicad_sch']['backup'])
        self.assertEqual(result['before_sha256'], sha256_bytes(self.original))
        self.assertEqual(result['after_sha256'], sha256_bytes(self.root.read_bytes()))
        self.assertEqual(files['psu.kicad_sch']['after_sha256'], sha256_bytes((self.folder / 'psu.kicad_sch').read_bytes()))
        self.assertEqual(len(self.names()), 3)

    def test_each_file_keeps_its_own_line_endings(self):
        self.run_plan(add_sheet())

        self.assertNotIn(b'\n', self.root.read_bytes().replace(b'\r\n', b''))
        self.assertNotIn(b'\n', (self.folder / 'psu.kicad_sch').read_bytes().replace(b'\r\n', b''))

    def test_a_failed_check_puts_every_file_back_and_removes_the_new_page(self):
        self.verdict = ['KiCad does not see something']

        result = self.run_plan(add_sheet())

        self.assertFalse(result['applied'])
        self.assertTrue(result['rolled_back'])
        self.assertEqual(self.root.read_bytes(), self.original)
        self.assertEqual(self.names(), ['demo.kicad_sch'])

    def test_a_simulation_leaves_no_backup_files(self):
        result = self.run_plan(add_sheet(), backup=False)

        self.assertTrue(result['applied'])
        self.assertEqual(self.names(), ['demo.kicad_sch', 'psu.kicad_sch'])
        self.assertIsNone(result['backup'])

    def test_a_refused_plan_writes_nothing(self):
        result = self.run_plan(add_sheet('bad name'))

        self.assertFalse(result['applied'])
        self.assertFalse(result['rolled_back'])
        self.assertEqual(self.names(), ['demo.kicad_sch'])
        self.assertEqual(self.root.read_bytes(), self.original)

    def test_an_existing_file_name_is_refused_even_when_it_is_not_part_of_the_design(self):
        (self.folder / 'psu.kicad_sch').write_bytes(b'(kicad_sch)')

        result = self.run_plan(add_sheet())

        self.assertIn('already exists', result['errors'][0])
        self.assertEqual((self.folder / 'psu.kicad_sch').read_bytes(), b'(kicad_sch)')

    def test_a_plan_that_only_edits_a_sub_sheet_backs_up_that_sheet_and_leaves_the_root_alone(self):
        self.run_plan(add_sheet(), backup=False)
        before_root = self.root.read_bytes()

        result = self.run_plan(Action(kind='select_sheet', value='PSU'),
                               Action(kind='add_component', reference='R7', lib_id='Device:R'))

        self.assertTrue(result['applied'], result)
        self.assertEqual([entry['file'] for entry in result['files']], ['psu.kicad_sch'])
        self.assertEqual(self.root.read_bytes(), before_root)
        self.assertIsNone(result['backup'])
        self.assertIsNone(result['before_sha256'])
        self.assertTrue(Path(result['files'][0]['backup']).is_file())


class UndoMultiFileTest(ProjectCase):
    def applied(self):
        result = self.run_plan(add_sheet())
        return {**result, 'run_id': 'run-1', 'outcome_status': 'applied'}

    def test_a_clean_state_can_be_undone(self):
        self.assertEqual(undo_problems(self.root, self.applied()), [])

    def test_a_change_to_any_written_file_blocks_the_undo(self):
        target = self.applied()
        (self.folder / 'psu.kicad_sch').write_bytes((self.folder / 'psu.kicad_sch').read_bytes() + b' ')

        problems = undo_problems(self.root, target)

        self.assertEqual(len(problems), 1)
        self.assertIn('psu.kicad_sch changed after that modification', problems[0])

    def test_a_missing_created_page_or_tampered_backup_blocks_the_undo(self):
        target = self.applied()
        (self.folder / 'psu.kicad_sch').unlink()
        Path(target['backup']).write_bytes(b'tampered')

        problems = ' '.join(undo_problems(self.root, target))

        self.assertIn('psu.kicad_sch does not exist anymore', problems)
        self.assertIn('was modified and cannot be trusted', problems)

    def test_the_undo_restores_the_root_and_removes_the_created_page_keeping_safety_copies(self):
        target = self.applied()
        written_root = self.root.read_bytes()
        written_child = (self.folder / 'psu.kicad_sch').read_bytes()

        result = restore_backup(self.root, target, 'cli', make_backup=True)

        self.assertTrue(result['applied'], result)
        self.assertEqual(self.root.read_bytes(), self.original)
        self.assertFalse((self.folder / 'psu.kicad_sch').exists())
        safeties = {entry['file']: Path(entry['backup']) for entry in result['files']}
        self.assertEqual(safeties['demo.kicad_sch'].read_bytes(), written_root)
        self.assertEqual(safeties['psu.kicad_sch'].read_bytes(), written_child)
        self.assertTrue(any(entry['removed'] for entry in result['files']))
        self.assertEqual(result['undone_run_id'], 'run-1')
        self.assertIn('Restore demo.kicad_sch, psu.kicad_sch as they were before', result['changes'][0])

    def test_an_unreadable_result_puts_everything_back_as_it_was(self):
        target = self.applied()
        written_root = self.root.read_bytes()
        written_child = (self.folder / 'psu.kicad_sch').read_bytes()

        with patch('schematic_revert.read_schematic', side_effect=RuntimeError('cannot read')):
            result = restore_backup(self.root, target, 'cli', make_backup=True)

        self.assertFalse(result['applied'])
        self.assertTrue(result['rolled_back'])
        self.assertEqual(self.root.read_bytes(), written_root)
        self.assertEqual((self.folder / 'psu.kicad_sch').read_bytes(), written_child)
        self.assertFalse([name for name in self.names() if 'agent-backup' in name and name.startswith('psu')])

    def test_records_without_a_file_list_still_work_for_the_root(self):
        legacy = {'run_id': 'run-0', 'outcome_status': 'applied', 'backup': None, 'before_sha256': None,
                  'after_sha256': None}

        self.assertIn('not recorded with enough information', undo_problems(self.root, legacy)[0])
