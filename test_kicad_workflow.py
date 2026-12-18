from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from kicad_planner import Plan
from kicad_workflow import ask_user, build_graph, run
from test_schematic_fix import power_symbol, schematic, violation


def erc_report(*references):
    return {'sheets': [{'path': '/', 'violations': [violation(r) for r in references]}]}


SIMULATION = {'applied': True, 'rolled_back': False, 'changes': ['Add PWR_FLAG on net GND'],
              'erc_before': {'power_pin_not_driven': 1}, 'erc_after': {}, 'new_violations': []}


class GraphCase(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name, 'demo.kicad_sch')
        self.original = schematic(power_symbol('#PWR01', 'GND', '10', '20'))
        self.file.write_text(self.original, encoding='utf-8', newline='')
        self.report = erc_report('#PWR01')
        self.editor = {'status': 'not_open_in_reachable_editor', 'detail': ''}

        patches = {
            'read_schematic': {'components': [], 'nets': []},
            'check_document': {'report': self.report},
            'editor_status': self.editor,
        }
        for name, value in patches.items():
            patcher = patch(f'kicad_workflow.{name}', return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.execute = patch('kicad_workflow.execute', return_value=dict(SIMULATION))
        self.execute_mock = self.execute.start()
        self.addCleanup(self.execute.stop)
        self.apply_mock = self.execute_mock
        copy = patch('kicad_workflow.copy_project')
        copy.start()
        self.addCleanup(copy.stop)

    def start(self, **extra):
        return {'schematic': str(self.file), 'cli': 'cli', 'question': 'q', **extra}

    def run_graph(self, ask, **extra):
        return run(build_graph(), self.start(**extra), ask)

    def real_applies(self):
        return [call for call in self.execute_mock.call_args_list if call.kwargs['make_backup']]


class WorkflowTest(GraphCase):
    def test_pauses_for_validation_before_anything_is_written(self):
        graph = build_graph()
        config = {'configurable': {'thread_id': 't'}}

        result = graph.invoke(self.start(), config)

        payload = result['__interrupt__'][0].value
        self.assertEqual([(a['kind'], a['net']) for a in payload['actions']], [('add_pwr_flag', 'GND')])
        self.assertEqual(payload['changes'], ['Add PWR_FLAG on net GND'])
        self.assertEqual(payload['erc_after'], {})
        self.assertEqual(self.real_applies(), [])
        self.assertEqual(self.file.read_text(encoding='utf-8'), self.original)

    def test_applies_only_after_approval(self):
        result = self.run_graph(lambda payload: {'approved': True})

        self.assertEqual(result['outcome']['status'], 'applied')
        self.assertEqual(len(self.real_applies()), 1)

    def test_simulation_never_makes_a_backup_or_touches_the_original(self):
        self.run_graph(lambda payload: {'approved': False})

        simulated = self.execute_mock.call_args_list[0]
        self.assertFalse(simulated.kwargs['make_backup'])
        self.assertNotEqual(Path(simulated.args[0]), self.file)

    def test_declined_proposal_writes_nothing(self):
        result = self.run_graph(lambda payload: {'approved': False})

        self.assertEqual(result['outcome']['status'], 'declined')
        self.assertEqual(self.real_applies(), [])

    def test_anything_but_an_explicit_true_is_not_an_approval(self):
        for answer in ({}, {'approved': 'yes'}, {'approved': None}):
            with self.subTest(answer=answer):
                result = self.run_graph(lambda payload, answer=answer: answer)
                self.assertEqual(result['outcome']['status'], 'declined')
        self.assertEqual(self.real_applies(), [])

    def test_refuses_when_the_file_changed_while_waiting(self):
        def edit_then_approve(payload):
            self.file.write_text(self.original + '\n', encoding='utf-8', newline='')
            return {'approved': True}

        result = self.run_graph(edit_then_approve)

        self.assertEqual(result['outcome']['status'], 'refused')
        self.assertEqual(self.real_applies(), [])

    def test_refuses_when_editor_risk_is_not_accepted(self):
        self.editor['status'] = 'unknown'

        result = self.run_graph(lambda payload: {'approved': True})

        self.assertEqual(result['outcome']['status'], 'refused')
        self.assertEqual(self.real_applies(), [])

    def test_applies_when_editor_risk_is_accepted(self):
        self.editor['status'] = 'unknown'

        result = self.run_graph(lambda payload: {'approved': True, 'accept_editor_risk': True})

        self.assertEqual(result['outcome']['status'], 'applied')

    def test_skips_review_when_there_is_nothing_to_fix(self):
        self.report['sheets'][0]['violations'] = []

        result = self.run_graph(lambda payload: self.fail('review should not run'))

        self.assertEqual(result['outcome']['status'], 'nothing_to_fix')

    def test_a_rolled_back_edit_is_reported_as_such(self):
        self.execute_mock.side_effect = [dict(SIMULATION), {'applied': False, 'rolled_back': True, 'error': 'x'}]

        result = self.run_graph(lambda payload: {'approved': True})

        self.assertEqual(result['outcome']['status'], 'rolled_back')
GraphCase

class RequestPlanningTest(WorkflowTest):
    """Natural-language requests: the LLM only chooses actions; validation and approval stay in code."""

    def setUp(self):
        super().setUp()
        self.plans = []
        self.prompts = []
        for name, value in (('load_token', 'secret'),):
            patcher = patch(f'kicad_workflow.{name}', return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

        async def fake_analyze(token, prompt, model, response_type):
            self.prompts.append(prompt)
            return self.plans.pop(0)

        patcher = patch('kicad_workflow.kicad_agent.analyze', fake_analyze)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_resistor(self):
        return Plan(summary='Add R2', clarification='', actions=['add_component R2 Device:R 10k'])

    def test_the_llm_plan_is_simulated_then_shown_for_validation(self):
        self.plans.append(self.add_resistor())
        graph = build_graph()
        config = {'configurable': {'thread_id': 't'}}

        result = graph.invoke(self.start(request='add a 10k resistor'), config)

        payload = result['__interrupt__'][0].value
        self.assertEqual(payload['request'], 'add a 10k resistor')
        self.assertEqual(payload['actions'][0]['reference'], 'R2')
        self.assertIn('add a 10k resistor', self.prompts[0])
        self.assertEqual(self.real_applies(), [])

    def test_approved_requests_do_not_roll_back_on_new_erc_violations(self):
        self.plans.append(self.add_resistor())

        self.run_graph(lambda payload: {'approved': True}, request='add a resistor')

        self.assertFalse(self.real_applies()[0].kwargs['rollback_on_erc_worse'])

    def test_a_rejected_plan_is_retried_once_with_the_validator_errors(self):
        self.plans += [self.add_resistor(), self.add_resistor()]
        self.execute_mock.side_effect = [
            {'applied': False, 'rolled_back': False, 'errors': ['action 1 (add_component): R2 already exists']},
            dict(SIMULATION)]

        result = self.run_graph(lambda payload: {'approved': False}, request='add a resistor')

        self.assertEqual(result['outcome']['status'], 'declined')
        self.assertEqual(len(self.prompts), 2)
        self.assertIn('R2 already exists', self.prompts[1])
        self.assertNotIn('rejected by the validator', self.prompts[0])

    def test_gives_up_after_the_second_rejected_plan(self):
        self.plans += [self.add_resistor(), self.add_resistor()]
        self.execute_mock.return_value = {'applied': False, 'rolled_back': False, 'errors': ['nope']}

        result = self.run_graph(lambda payload: self.fail('review should not run'), request='add a resistor')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertIn('nope', result['outcome']['reason'])
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(self.real_applies(), [])

    def test_unparseable_commands_are_sent_back_to_the_llm_once(self):
        self.plans += [Plan(summary='x', clarification='', actions=['add_component R2', 'solder it']),
                       self.add_resistor()]

        result = self.run_graph(lambda payload: {'approved': False}, request='add a resistor')

        self.assertEqual(result['outcome']['status'], 'declined')
        self.assertEqual(len(self.prompts), 2)
        self.assertIn("command 1 ('add_component R2')", self.prompts[1])
        self.assertIn("unknown command 'solder'", self.prompts[1])
        self.assertEqual(len(self.execute_mock.call_args_list), 1)

    def test_gives_up_when_the_commands_stay_unparseable(self):
        self.plans += [Plan(summary='x', clarification='', actions=['nonsense'])] * 2

        result = self.run_graph(lambda payload: self.fail('review should not run'), request='add a resistor')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertIn('unknown command', result['outcome']['reason'])
        self.execute_mock.assert_not_called()

    def test_a_clarifying_question_is_returned_instead_of_guessing(self):
        self.plans.append(Plan(summary='', clarification='Which capacitor do you mean?', actions=[]))

        result = self.run_graph(lambda payload: self.fail('review should not run'), request='connect it')

        self.assertEqual(result['outcome'], {'status': 'needs_clarification',
                                             'question': 'Which capacitor do you mean?'})

    def test_a_planning_failure_writes_nothing(self):
        async def boom(*args):
            raise ConnectionError('network down with secret details')

        with patch('kicad_workflow.kicad_agent.analyze', boom):
            result = self.run_graph(lambda payload: self.fail('review should not run'), request='add a resistor')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertNotIn('secret', result['outcome']['reason'])
        self.assertEqual(self.real_applies(), [])

    def test_a_missing_token_stops_before_any_network_call(self):
        with patch('kicad_workflow.load_token', return_value=None):
            result = self.run_graph(lambda payload: self.fail('review should not run'), request='add a resistor')

        self.assertEqual(result['outcome']['status'], 'plan_failed')
        self.assertEqual(self.prompts, [])



class AskUserTest(TestCase):
    payload = {'editor_risk': False}

    def answers(self, *replies, payload=None):
        queue = iter(replies)
        return ask_user(payload or self.payload, input_fn=lambda _: next(queue), output=lambda _: None)

    def test_only_an_explicit_yes_approves(self):
        self.assertEqual(self.answers('oui'), {'approved': True, 'accept_editor_risk': False})
        for reply in ('', 'non', 'peut-etre'):
            self.assertEqual(self.answers(reply), {'approved': False})

    def test_end_of_input_declines(self):
        def eof(_):
            raise EOFError

        self.assertEqual(ask_user(self.payload, input_fn=eof, output=lambda _: None), {'approved': False})

    def test_editor_risk_needs_a_second_yes(self):
        risky = {'editor_risk': True}

        self.assertEqual(self.answers('oui', 'oui', payload=risky), {'approved': True, 'accept_editor_risk': True})
        self.assertEqual(self.answers('oui', 'non', payload=risky), {'approved': False})
