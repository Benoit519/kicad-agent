from pathlib import Path
from unittest.mock import patch

from kicad_planner import Plan
from kicad_workflow import build_graph
from schematic_fix import copy_project as real_copy_project
from schematic_revert import sha256_bytes
from test_kicad_workflow import GraphCase

REPORT = {'report': {'sheets': [{'violations': []}]}}


class UndoCase(GraphCase):
    def setUp(self):
        super().setUp()
        self.before_bytes = b'(kicad_sch (version 1))\r\n'
        self.backup = Path(self.temp.name, 'demo.kicad_sch.agent-backup-20261218120000')
        self.backup.write_bytes(self.before_bytes)
        self.current = self.file.read_bytes()
        self.exchange = {
            'run_id': 'r1', 'outcome_status': 'applied', 'request': 'add R2', 'commands': ['add_component R2 Device:R 10k'],
            'changes': ['Add R2 (Device:R, value 10k)'], 'backup': str(self.backup),
            'before_sha256': sha256_bytes(self.before_bytes), 'after_sha256': sha256_bytes(self.current),
        }
        self.prompts, self.plans = [], []

        async def fake_analyze(token, prompt, model, response_type):
            self.prompts.append(prompt)
            return self.plans.pop(0)

        for target, value in (('schematic_revert.check_document', REPORT), ('schematic_revert.read_schematic', {}),
                              ('kicad_workflow.load_token', 'secret')):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (patch('kicad_workflow.copy_project', side_effect=real_copy_project),
                        patch('kicad_workflow.kicad_agent.analyze', fake_analyze)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_undo(self, ask, history=None, **extra):
        history = [self.exchange] if history is None else history
        return self.run_graph(ask, history=history, **extra)

    def undo_plan(self):
        return Plan(summary='Undo', clarification='', actions=['undo'])

    def safety_copies(self):
        return [path for path in Path(self.temp.name).glob('demo.kicad_sch.agent-backup-*') if path != self.backup]


class UndoFlowTest(UndoCase):
    def test_a_request_to_undo_is_proposed_and_changes_nothing_until_validated(self):
        self.plans.append(self.undo_plan())
        graph = build_graph()
        config = {'configurable': {'thread_id': 't'}}

        result = graph.invoke(self.start(request='revert your last change', history=[self.exchange]), config)

        payload = result['__interrupt__'][0].value
        self.assertTrue(payload['undo'])
        self.assertEqual(payload['actions'][0]['kind'], 'undo_last')
        self.assertTrue(payload['changes'][0].startswith('Restore demo.kicad_sch as it was before: Add R2'))
        self.assertEqual(self.file.read_bytes(), self.current)
        self.assertEqual(self.safety_copies(), [])

    def test_approval_restores_the_exact_backup_and_keeps_a_safety_copy(self):
        self.plans.append(self.undo_plan())

        result = self.run_undo(lambda payload: {'approved': True}, request='undo')

        outcome = result['outcome']
        self.assertEqual(outcome['status'], 'undone')
        self.assertEqual(outcome['undone_run_id'], 'r1')
        self.assertEqual(self.file.read_bytes(), self.before_bytes)
        self.assertEqual([path.read_bytes() for path in self.safety_copies()], [self.current])

    def test_declining_leaves_the_file_alone(self):
        self.plans.append(self.undo_plan())

        result = self.run_undo(lambda payload: {'approved': False}, request='undo')

        self.assertEqual(result['outcome']['status'], 'declined')
        self.assertEqual(self.file.read_bytes(), self.current)

    def test_the_button_path_needs_no_llm_and_names_its_target(self):
        result = self.run_undo(lambda payload: {'approved': True}, undo_run_id='r1')

        self.assertEqual(result['outcome']['status'], 'undone')
        self.assertEqual(self.prompts, [])

    def test_editor_risk_must_be_accepted_for_an_undo_too(self):
        self.editor['status'] = 'unknown'

        result = self.run_undo(lambda payload: {'approved': True}, undo_run_id='r1')

        self.assertEqual(result['outcome']['status'], 'refused')
        self.assertEqual(self.file.read_bytes(), self.current)

    def test_the_file_changing_while_waiting_blocks_the_undo(self):
        def edit_then_approve(payload):
            self.file.write_bytes(self.current + b'(edited)')
            return {'approved': True}

        result = self.run_undo(edit_then_approve, undo_run_id='r1')

        self.assertEqual(result['outcome']['status'], 'refused')
        self.assertEqual(self.file.read_bytes(), self.current + b'(edited)')


class UndoRefusalTest(UndoCase):
    def test_a_file_edited_since_the_modification_cannot_be_undone(self):
        self.file.write_bytes(self.current + b'(your own work)')

        result = self.run_undo(lambda payload: self.fail('review should not run'), undo_run_id='r1')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertIn('lose', result['outcome']['reason'])
        self.assertEqual(self.file.read_bytes(), self.current + b'(your own work)')

    def test_nothing_to_undo_is_reported_without_asking_the_model_twice(self):
        self.plans += [self.undo_plan(), self.undo_plan()]

        result = self.run_undo(lambda payload: self.fail('review should not run'), history=[], request='undo')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertIn('no applied modification', result['outcome']['reason'])
        self.assertEqual(len(self.prompts), 2)
        self.assertIn('no applied modification', self.prompts[1])

    def test_only_the_most_recent_modification_can_be_undone(self):
        newer = {**self.exchange, 'run_id': 'r2'}

        result = self.run_undo(lambda payload: self.fail('review should not run'), history=[self.exchange, newer],
                               undo_run_id='r1')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertIn('most recent', result['outcome']['reason'])

    def test_an_undone_modification_is_not_offered_again(self):
        undone = {'run_id': 'u1', 'outcome_status': 'undone', 'undone_run_id': 'r1'}

        result = self.run_undo(lambda payload: self.fail('review should not run'), history=[self.exchange, undone],
                               undo_run_id='r1')

        self.assertEqual(result['outcome']['status'], 'plan_failed')

    def test_undo_mixed_with_other_commands_is_sent_back_to_the_model(self):
        self.plans += [Plan(summary='x', clarification='', actions=['undo', 'delete R1']), self.undo_plan()]

        result = self.run_undo(lambda payload: {'approved': False}, request='undo and delete R1')

        self.assertEqual(result['outcome']['status'], 'declined')
        self.assertIn('only command', self.prompts[1])

    def test_a_tampered_backup_blocks_the_undo(self):
        self.backup.write_bytes(self.before_bytes + b'evil')

        result = self.run_undo(lambda payload: self.fail('review should not run'), undo_run_id='r1')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertIn('cannot be trusted', result['outcome']['reason'])
        self.assertEqual(self.file.read_bytes(), self.current)


class MemoryTest(UndoCase):
    def test_earlier_exchanges_reach_the_model_as_context(self):
        self.plans.append(Plan(summary='Add C1', clarification='', actions=['add_component C1 Device:C 10u']))
        history = [self.exchange, {'run_id': 'r0', 'outcome_status': 'needs_clarification', 'request': 'connect it',
                                   'question': 'Which pin?'}]

        self.run_undo(lambda payload: {'approved': False}, history=history, request='the capacitor to R2.1')

        prompt = self.prompts[0]
        self.assertIn('Earlier exchanges about this schematic', prompt)
        self.assertIn('applied to the file: add_component R2 Device:R 10k', prompt)
        self.assertIn('you asked the user: "Which pin?"', prompt)

    def test_a_first_request_has_no_memory_section(self):
        self.plans.append(Plan(summary='Add C1', clarification='', actions=['add_component C1 Device:C 10u']))

        self.run_graph(lambda payload: {'approved': False}, request='add a capacitor')

        self.assertNotIn('Earlier exchanges', self.prompts[0])
