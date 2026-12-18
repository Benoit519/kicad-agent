from itertools import count
from pathlib import Path
import sqlite3
from unittest.mock import patch

from kicad_api import RunService
from kicad_planner import Plan
from schematic_fix import copy_project as real_copy_project
from schematic_revert import sha256_bytes
from test_kicad_api import ApiCase

REPORT = {'report': {'sheets': [{'violations': []}]}}
SIM = {'applied': True, 'rolled_back': False, 'changes': ['Add R2 (Device:R, value 10k)'],
       'erc_before': {}, 'erc_after': {}, 'new_violations': []}


class MemoryCase(ApiCase):
    def setUp(self):
        super().setUp()
        self.counter = count(1)
        self.prompts, self.plans = [], []

        def fake_execute(schematic, actions, cli, *, make_backup, rollback_on_erc_worse):
            schematic = Path(schematic)
            if not make_backup:
                return dict(SIM)
            original = schematic.read_bytes()
            written = original + f'\n(edit {next(self.counter)})'.encode()
            backup = schematic.with_name(f'{schematic.name}.agent-backup-{next(self.counter):04d}')
            backup.write_bytes(original)
            schematic.write_bytes(written)
            return {**SIM, 'backup': str(backup), 'before_sha256': sha256_bytes(original),
                    'after_sha256': sha256_bytes(written)}

        async def fake_analyze(token, prompt, model, response_type):
            self.prompts.append(prompt)
            return self.plans.pop(0)

        self.execute_mock.side_effect = fake_execute
        for target, value in (('schematic_revert.check_document', REPORT), ('schematic_revert.read_schematic', {}),
                              ('kicad_workflow.load_token', 'secret')):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (patch('kicad_workflow.copy_project', side_effect=real_copy_project),
                        patch('kicad_workflow.kicad_agent.analyze', fake_analyze)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def plan(self, summary, *commands, clarification=''):
        self.plans.append(Plan(summary=summary, clarification=clarification, actions=list(commands)))

    def apply_request(self, request, *commands, client=None, **fields):
        self.plan('Plan', *commands)
        run_id = self.post_run(client=client, request=request, **fields)
        view = self.wait(run_id, client=client)
        self.assertEqual(view['status'], 'awaiting_validation', view.get('error') or view)
        self.decide(run_id, view, client=client, accept_editor_risk=True)
        return run_id, self.wait(run_id, client=client, until=('finished', 'failed'))


class MemoryTest(MemoryCase):
    def test_a_finished_exchange_is_remembered_and_sent_with_the_next_request(self):
        first, view = self.apply_request('add a 10k resistor', 'add_component R2 Device:R 10k')
        self.assertEqual(view['outcome']['status'], 'applied')

        self.plan('Add C1', 'add_component C1 Device:C 10u')
        second = self.post_run(request='and a capacitor next to the resistor you added')
        self.wait(second)

        prompt = self.prompts[-1]
        self.assertIn('Earlier exchanges about this schematic', prompt)
        self.assertIn('user: "add a 10k resistor" -> applied to the file: add_component R2 Device:R 10k', prompt)

    def test_a_question_and_a_decline_are_remembered_too(self):
        self.plan('', clarification='Which capacitor?')
        asked = self.post_run(request='connect it')
        self.assertEqual(self.wait(asked, until=('finished',))['outcome']['status'], 'needs_clarification')
        self.plan('Add R2', 'add_component R2 Device:R 10k')
        declined = self.post_run(request='add R2')
        self.decide(declined, self.wait(declined), approved=False)
        self.wait(declined, until=('finished',))

        self.plan('Add C1', 'add_component C1 Device:C 10u')
        self.wait(self.post_run(request='the second pin of C1'))

        prompt = self.prompts[-1]
        self.assertIn('you asked the user: "Which capacitor?"', prompt)
        self.assertIn('proposed but declined by the user, nothing was written: add_component R2 Device:R 10k', prompt)

    def test_memory_is_per_schematic(self):
        other = Path(self.temp.name, 'other.kicad_sch')
        other.write_text(self.original, encoding='utf-8', newline='')
        self.apply_request('secret plan for the first file', 'add_component R2 Device:R 10k')

        self.plan('Add C1', 'add_component C1 Device:C 10u')
        self.wait(self.post_run(schematic=str(other), request='add a capacitor'))

        self.assertNotIn('secret plan for the first file', self.prompts[-1])
        self.assertNotIn('Earlier exchanges', self.prompts[-1])

    def test_only_the_last_exchanges_are_kept_in_the_prompt(self):
        for number in range(8):
            run_id, _ = self.apply_request(f'request number {number}', f'add_component R{number + 2} Device:R 10k')
        self.plan('Add C1', 'add_component C1 Device:C 10u')
        self.wait(self.post_run(request='latest'))

        prompt = self.prompts[-1]
        self.assertIn('request number 7', prompt)
        self.assertNotIn('request number 1"', prompt)
        self.assertEqual(prompt.count(' -> applied to the file'), 6)

    def test_memory_survives_a_server_restart(self):
        self.apply_request('add a 10k resistor', 'add_component R2 Device:R 10k')
        self.service.close()
        restarted = self.new_service()
        client = self.client_for(restarted)

        self.plan('Add C1', 'add_component C1 Device:C 10u')
        self.wait(self.post_run(client=client, request='next'), client=client)

        self.assertIn('add a 10k resistor', self.prompts[-1])

    def test_a_failed_run_is_not_remembered(self):
        self.execute_mock.side_effect = RuntimeError('boom')
        self.plan('Add R2', 'add_component R2 Device:R 10k')
        run_id = self.post_run(request='add R2')
        self.assertEqual(self.wait(run_id)['status'], 'failed')

        self.assertEqual(self.service.history_for(str(self.file)), [])

    def test_a_database_from_before_the_memory_feature_is_upgraded(self):
        old = Path(self.temp.name, 'old.sqlite')
        connection = sqlite3.connect(old)
        connection.execute('CREATE TABLE runs (run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, '
                           'schematic TEXT NOT NULL, request TEXT NOT NULL, error TEXT)')
        connection.execute("INSERT INTO runs VALUES ('abc', '2026-01-01T00:00:00+00:00', 'x.kicad_sch', 'old', NULL)")
        connection.commit()
        connection.close()

        service = RunService(old, 'cli', [Path(self.temp.name)])
        self.addCleanup(service.close)

        self.assertEqual(service.history_for('x.kicad_sch'), [])
        self.assertEqual(service.list_runs()[0]['request'], 'old')


class UndoApiTest(MemoryCase):
    def test_an_applied_run_offers_an_undo_until_the_file_changes(self):
        run_id, view = self.apply_request('add a 10k resistor', 'add_component R2 Device:R 10k')
        self.assertEqual(view['undo'], {'available': True, 'reason': ''})

        self.file.write_bytes(self.file.read_bytes() + b'(your edit)')
        changed = self.client.get(f'/runs/{run_id}').json()

        self.assertFalse(changed['undo']['available'])
        self.assertIn('lose', changed['undo']['reason'])

    def test_the_undo_button_flow_restores_the_file_after_validation(self):
        before = self.file.read_bytes()
        run_id, _ = self.apply_request('add a 10k resistor', 'add_component R2 Device:R 10k')
        edited = self.file.read_bytes()
        self.assertNotEqual(edited, before)
        calls_before = len(self.prompts)

        undo = self.post_run(undo_run_id=run_id)
        review = self.wait(undo)
        self.assertEqual(review['status'], 'awaiting_validation')
        self.assertTrue(review['review']['undo'])
        self.assertEqual(self.file.read_bytes(), edited)
        self.decide(undo, review, accept_editor_risk=True)
        finished = self.wait(undo, until=('finished', 'failed'))

        self.assertEqual(finished['outcome']['status'], 'undone')
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(len(self.prompts), calls_before)
        self.assertEqual(self.client.get(f'/runs/{run_id}').json()['undo']['reason'],
                         'This modification was already undone.')

    def test_undo_by_request_goes_through_the_model_and_the_same_validation(self):
        before = self.file.read_bytes()
        self.apply_request('add a 10k resistor', 'add_component R2 Device:R 10k')

        self.plan('Undo', 'undo')
        run_id = self.post_run(request="annule ce que tu viens de faire")
        review = self.wait(run_id)

        self.assertTrue(review['review']['undo'])
        self.assertIn('undo', self.prompts[-1])
        self.decide(run_id, review, accept_editor_risk=True)
        self.assertEqual(self.wait(run_id, until=('finished',))['outcome']['status'], 'undone')
        self.assertEqual(self.file.read_bytes(), before)

    def test_two_undos_walk_back_through_the_modifications_in_order(self):
        original = self.file.read_bytes()
        first, _ = self.apply_request('first', 'add_component R2 Device:R 10k')
        after_first = self.file.read_bytes()
        second, _ = self.apply_request('second', 'add_component C1 Device:C 10u')

        stale = self.post_run(undo_run_id=first)
        self.assertEqual(self.wait(stale)['outcome']['reason'].count('most recent'), 1)

        for target, expected in ((second, after_first), (first, original)):
            undo = self.post_run(undo_run_id=target)
            self.decide(undo, self.wait(undo), accept_editor_risk=True)
            self.assertEqual(self.wait(undo, until=('finished',))['outcome']['status'], 'undone')
            self.assertEqual(self.file.read_bytes(), expected)

    def test_unknown_or_malformed_undo_targets_are_rejected(self):
        self.assertEqual(self.client.post('/runs', json={'schematic': str(self.file), 'undo_run_id': 'f' * 32}).status_code, 404)
        for bad in ('x', '../../etc', 'A' * 32, 'f' * 31):
            with self.subTest(bad=bad):
                self.assertEqual(self.client.post(
                    '/runs', json={'schematic': str(self.file), 'undo_run_id': bad}).status_code, 422)

    def test_an_undo_of_another_schematics_run_is_rejected(self):
        other = Path(self.temp.name, 'other.kicad_sch')
        other.write_text(self.original, encoding='utf-8', newline='')
        run_id, _ = self.apply_request('add a 10k resistor', 'add_component R2 Device:R 10k')

        response = self.client.post('/runs', json={'schematic': str(other), 'undo_run_id': run_id})

        self.assertEqual(response.status_code, 404)

    def test_undo_without_the_risk_acknowledgement_is_refused(self):
        self.editor['status'] = 'unknown'
        run_id, _ = self.apply_request('add', 'add_component R2 Device:R 10k')
        edited = self.file.read_bytes()
        undo = self.post_run(undo_run_id=run_id)
        view = self.wait(undo)

        self.decide(undo, view)

        self.assertEqual(self.wait(undo, until=('finished',))['outcome']['status'], 'refused')
        self.assertEqual(self.file.read_bytes(), edited)
