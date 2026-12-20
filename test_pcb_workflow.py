from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from kicad_planner import Plan
from kicad_workflow import run
from pcb_planner import SYNC_REQUEST
from pcb_workflow import build_pcb_graph
from schematic_fix import copy_project as real_copy_project
from schematic_revert import sha256_bytes
from test_pcb_fixtures import BLANK, netlist

REPORT = {'violations': [], 'unconnected': [], 'parity': []}
SIMULATION = {'applied': True, 'rolled_back': False, 'changes': ['Add 3 footprint(s) from the schematic'],
              'drc_before': {'missing_footprint': 3}, 'drc_after': {'unconnected_items': 2},
              'new_violations': []}


class PcbGraphCase(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.board = Path(self.temp.name, 'demo.kicad_pcb')
        self.original = BLANK.replace('\n', '\r\n')
        self.board.write_text(self.original, encoding='utf-8', newline='')
        Path(self.temp.name, 'demo.kicad_sch').write_text('(kicad_sch)', encoding='utf-8')
        self.editor = {'status': 'not_open_in_reachable_editor', 'detail': ''}
        self.prompts, self.plans = [], []
        self.previews = {'pages': [{'file': 'demo.kicad_pcb', 'before': 'aaaaaaaaaaaaaaaa-before-1.svg',
                                    'after': 'aaaaaaaaaaaaaaaa-after-1.svg'}]}

        async def fake_analyze(token, prompt, model, response_type):
            self.prompts.append(prompt)
            result = self.plans.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        for target, value in (('check_board', REPORT), ('read_board_netlist', netlist()),
                              ('editor_status', self.editor), ('load_token', 'secret')):
            patcher = patch(f'pcb_workflow.{target}', return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.execute = patch('pcb_workflow.execute_pcb', return_value=dict(SIMULATION))
        self.execute_mock = self.execute.start()
        self.addCleanup(self.execute.stop)
        self.preview = patch('pcb_workflow.board_preview', side_effect=lambda *args: self.previews)
        self.preview.start()
        self.addCleanup(self.preview.stop)
        for patcher in (patch('pcb_workflow.copy_project'), patch('pcb_workflow.kicad_agent.analyze', fake_analyze)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def start(self, **extra):
        return {'board': str(self.board), 'cli': 'cli', 'socket': None, 'model': None, 'request': SYNC_REQUEST,
                'history': [], 'undo_run_id': '', **extra}

    def run_graph(self, ask, **extra):
        return run(build_pcb_graph(), self.start(**extra), ask)

    def real_applies(self):
        return [call for call in self.execute_mock.call_args_list if call.kwargs['make_backup']]

    def plan(self, *lines, summary='Do it', clarification=''):
        self.plans.append(Plan(summary=summary, clarification=clarification, actions=list(lines)))


class ReviewTest(PcbGraphCase):
    def test_pauses_for_validation_with_the_drc_comparison_and_previews(self):
        graph = build_pcb_graph()
        config = {'configurable': {'thread_id': 't'}}

        result = graph.invoke(self.start(), config)

        payload = result['__interrupt__'][0].value
        self.assertEqual(payload['domain'], 'pcb')
        self.assertEqual([action['kind'] for action in payload['actions']], ['sync_from_schematic'])
        self.assertEqual(payload['changes'], SIMULATION['changes'])
        self.assertEqual((payload['drc_before'], payload['drc_after']), (SIMULATION['drc_before'], SIMULATION['drc_after']))
        self.assertEqual(payload['preview'], self.previews)
        self.assertTrue(payload['proposal_id'])
        self.assertEqual(self.real_applies(), [])
        self.assertEqual(self.board.read_bytes().decode('utf-8'), self.original)

    def test_the_simulation_runs_on_a_copy_without_a_backup(self):
        self.run_graph(lambda payload: {'approved': False})

        simulated = self.execute_mock.call_args_list[0]
        self.assertFalse(simulated.kwargs['make_backup'])
        self.assertNotEqual(Path(simulated.args[0]), self.board)
        self.assertEqual(simulated.args[0].name, 'demo.kicad_pcb')

    def test_the_default_request_needs_no_model(self):
        self.run_graph(lambda payload: {'approved': False})

        self.assertEqual(self.prompts, [])

    def test_a_missing_preview_is_left_out(self):
        self.previews = None
        graph = build_pcb_graph()

        payload = graph.invoke(self.start(), {'configurable': {'thread_id': 't'}})['__interrupt__'][0].value

        self.assertIsNone(payload['preview'])


class DecisionTest(PcbGraphCase):
    def test_applies_only_after_an_explicit_approval(self):
        result = self.run_graph(lambda payload: {'approved': True})

        self.assertEqual(result['outcome']['status'], 'applied')
        self.assertEqual(len(self.real_applies()), 1)
        self.assertEqual(result['outcome']['changes'], SIMULATION['changes'])

    def test_a_declined_proposal_writes_nothing(self):
        result = self.run_graph(lambda payload: {'approved': False})

        self.assertEqual(result['outcome']['status'], 'declined')
        self.assertEqual(self.real_applies(), [])

    def test_anything_but_true_is_not_an_approval(self):
        for answer in ({}, {'approved': 'yes'}, {'approved': None}):
            with self.subTest(answer=answer):
                self.assertEqual(self.run_graph(lambda payload, answer=answer: answer)['outcome']['status'], 'declined')
        self.assertEqual(self.real_applies(), [])

    def test_refuses_when_the_board_changed_while_waiting(self):
        def edit_then_approve(payload):
            self.board.write_text(self.original + '\n', encoding='utf-8', newline='')
            return {'approved': True}

        self.assertEqual(self.run_graph(edit_then_approve)['outcome']['status'], 'refused')
        self.assertEqual(self.real_applies(), [])

    def test_refuses_an_open_editor_unless_the_risk_is_accepted(self):
        self.editor['status'] = 'open'

        self.assertEqual(self.run_graph(lambda payload: {'approved': True})['outcome']['status'], 'refused')
        accepted = self.run_graph(lambda payload: {'approved': True, 'accept_editor_risk': True})
        self.assertEqual(accepted['outcome']['status'], 'applied')

    def test_a_rolled_back_application_is_reported_as_such(self):
        self.execute_mock.side_effect = [dict(SIMULATION), {'applied': False, 'rolled_back': True, 'error': 'KiCad disagreed'}]

        outcome = self.run_graph(lambda payload: {'approved': True})['outcome']

        self.assertEqual((outcome['status'], outcome['error']), ('rolled_back', 'KiCad disagreed'))


class PlanningTest(PcbGraphCase):
    def test_a_request_goes_to_the_model_with_the_board_facts_and_the_catalog(self):
        self.plan('outline 100 100 60 40', 'place R1 110 110')

        result = self.run_graph(lambda payload: {'approved': False}, request='put R1 on a 60x40 board')

        self.assertEqual(len(self.prompts), 1)
        self.assertIn('User request: put R1 on a 60x40 board', self.prompts[0])
        self.assertIn('Board outline: none yet', self.prompts[0])
        self.assertIn('- route A B', self.prompts[0])
        self.assertEqual(result['outcome']['status'], 'declined')
        kinds = [action.kind for action in self.execute_mock.call_args_list[0].args[1]]
        self.assertEqual(kinds, ['set_outline', 'place_footprint'])

    def test_invalid_commands_are_sent_back_until_the_attempts_run_out(self):
        self.plan('fly R1')
        self.plan('fly R2')
        self.plan('fly R3')

        result = self.run_graph(lambda payload: self.fail('review should not run'), request='do it')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertIn('unknown command', result['outcome']['reason'])
        self.assertEqual(len(self.prompts), 3)
        self.assertIn("command 1 ('fly R1')", self.prompts[1])

    def test_a_corrected_plan_is_accepted(self):
        self.plan('fly R1')
        self.plan('outline 0 0 50 50')

        result = self.run_graph(lambda payload: {'approved': True}, request='do it')

        self.assertEqual(result['outcome']['status'], 'applied')

    def test_kicad_side_errors_are_fed_back_to_the_model(self):
        self.execute_mock.side_effect = [{'applied': False, 'rolled_back': False, 'errors': ['command 1 (route): no clean route']},
                                         dict(SIMULATION), dict(SIMULATION)]
        self.plan('route R1.1 C1.1')
        self.plan('route R1.1 C1.1 B.Cu')

        result = self.run_graph(lambda payload: {'approved': True}, request='connect them')

        self.assertEqual(result['outcome']['status'], 'applied')
        self.assertIn('- command 1 (route): no clean route', self.prompts[1])

    def test_a_question_is_returned_to_the_user(self):
        self.plan(summary='', clarification='Which side should R1 go on?')

        result = self.run_graph(lambda payload: self.fail('review should not run'), request='place it')

        self.assertEqual(result['outcome'], {'status': 'needs_clarification', 'question': 'Which side should R1 go on?'})

    def test_an_empty_plan_without_a_question_is_a_failure(self):
        self.plan()

        outcome = self.run_graph(lambda payload: self.fail('no review'), request='hm')['outcome']

        self.assertEqual((outcome['status'], outcome['reason']), ('plan_failed', 'The model proposed no command.'))

    def test_a_model_failure_is_reported_without_details(self):
        self.plans.append(RuntimeError('secret url'))

        outcome = self.run_graph(lambda payload: self.fail('no review'), request='x')['outcome']

        self.assertEqual(outcome['status'], 'plan_failed')
        self.assertIn('RuntimeError', outcome['reason'])
        self.assertNotIn('secret url', outcome['reason'])

    def test_no_token_means_no_plan(self):
        with patch('pcb_workflow.load_token', return_value=None):
            outcome = self.run_graph(lambda payload: self.fail('no review'), request='x')['outcome']

        self.assertIn('COPILOT_GITHUB_TOKEN', outcome['reason'])

    def test_history_is_given_to_the_model(self):
        self.plan('outline 0 0 50 50')
        history = [{'run_id': 'r1', 'outcome_status': 'applied', 'request': 'make an outline', 'commands': ['outline 0 0 40 40']}]

        self.run_graph(lambda payload: {'approved': False}, request='bigger', history=history)

        self.assertIn('make an outline', self.prompts[0])
        self.assertIn('outline 0 0 40 40', self.prompts[0])

    def test_syncing_without_a_schematic_is_impossible(self):
        Path(self.temp.name, 'demo.kicad_sch').unlink()

        outcome = self.run_graph(lambda payload: self.fail('no review'))['outcome']

        self.assertEqual(outcome['status'], 'plan_failed')
        self.assertIn('no schematic', outcome['reason'])


class UndoTest(PcbGraphCase):
    def setUp(self):
        super().setUp()
        self.before = b'(kicad_pcb (version 1))\r\n'
        self.backup = Path(self.temp.name, 'demo.kicad_pcb.agent-backup-20261218120000')
        self.backup.write_bytes(self.before)
        self.current = self.board.read_bytes()
        self.exchange = {'run_id': 'r1', 'outcome_status': 'applied', 'request': 'sync', 'commands': ['sync'],
                         'changes': ['Add 3 footprint(s)'], 'backup': str(self.backup),
                         'before_sha256': sha256_bytes(self.before), 'after_sha256': sha256_bytes(self.current)}
        self.execute.stop()
        patcher = patch('pcb_workflow.copy_project', side_effect=real_copy_project)
        patcher.start()
        self.addCleanup(patcher.stop)
        drc = patch('pcb_execute.run_drc', return_value=REPORT)
        drc.start()
        self.addCleanup(drc.stop)

    def run_undo(self, ask, **extra):
        return self.run_graph(ask, history=[self.exchange], request='', undo_run_id='r1', **extra)

    def test_the_button_path_restores_the_exact_backup_after_validation_and_needs_no_model(self):
        result = self.run_undo(lambda payload: {'approved': True})

        self.assertEqual(result['outcome']['status'], 'undone')
        self.assertEqual(self.board.read_bytes(), self.before)
        self.assertEqual(self.prompts, [])

    def test_it_is_proposed_first_and_declining_changes_nothing(self):
        result = self.run_undo(lambda payload: {'approved': False})

        self.assertEqual(result['outcome']['status'], 'declined')
        self.assertEqual(self.board.read_bytes(), self.current)

    def test_a_board_edited_since_cannot_be_undone(self):
        self.board.write_bytes(self.current + b'(mine)')

        result = self.run_undo(lambda payload: self.fail('no review'))

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertIn('lose', result['outcome']['reason'])

    def test_the_model_can_ask_for_an_undo_too(self):
        self.plan('undo')

        result = self.run_graph(lambda payload: {'approved': True}, history=[self.exchange], request='annule')

        self.assertEqual(result['outcome']['status'], 'undone')
        self.assertEqual(self.board.read_bytes(), self.before)
