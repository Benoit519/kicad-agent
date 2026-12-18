from pathlib import Path
import re
import time
from unittest.mock import patch

from fastapi.testclient import TestClient

from kicad_api import RunService, create_app
from test_kicad_workflow import GraphCase


class ApiCase(GraphCase):
    def setUp(self):
        super().setUp()
        self.database = Path(self.temp.name, 'runs.sqlite')
        self.services = []
        self.service = self.new_service()
        self.client = self.client_for(self.service)

    def new_service(self):
        service = RunService(self.database, 'cli', [Path(self.temp.name)])
        self.services.append(service)
        self.addCleanup(service.close)
        return service

    def client_for(self, service):
        return TestClient(create_app(service, allowed_hosts=['testserver']))

    def post_run(self, client=None, **fields):
        body = {'schematic': str(self.file), **fields}
        response = (client or self.client).post('/runs', json=body)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()['run_id']

    def wait(self, run_id, client=None, until=('awaiting_validation', 'finished', 'failed', 'stalled')):
        client = client or self.client
        for _ in range(200):
            view = client.get(f'/runs/{run_id}').json()
            if view['status'] in until:
                return view
            time.sleep(0.02)
        self.fail(f'run stayed {view["status"]}')

    def decide(self, run_id, view, client=None, **fields):
        body = {'approved': True, 'proposal_id': view['review']['proposal_id'], **fields}
        return (client or self.client).post(f'/runs/{run_id}/decision', json=body)


class SecurityTest(ApiCase):
    def test_pages_from_other_origins_cannot_use_the_api(self):
        for origin in ('http://evil.example', 'http://localhost:3000', 'https://testserver', 'null'):
            for method, path in (('get', '/runs'), ('post', '/runs'), ('post', '/runs/x/decision')):
                with self.subTest(origin=origin, path=path):
                    response = getattr(self.client, method)(path, headers={'Origin': origin})
                    self.assertEqual(response.status_code, 403)
        self.assertEqual(self.real_applies(), [])

    def test_the_page_itself_may_call_the_api(self):
        response = self.client.get('/runs', headers={'Origin': 'http://testserver'})

        self.assertEqual(response.status_code, 200)

    def test_unknown_host_headers_are_refused(self):
        self.assertEqual(self.client.get('/health', headers={'Host': 'evil.example'}).status_code, 400)

    def test_no_interactive_docs_are_exposed(self):
        for path in ('/docs', '/redoc', '/openapi.json'):
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_schematics_outside_the_allowed_folders_or_of_the_wrong_type_are_refused(self):
        with self.subTest('outside'):
            from tempfile import TemporaryDirectory
            with TemporaryDirectory() as other:
                stray = Path(other, 'x.kicad_sch')
                stray.write_text('(kicad_sch)')
                response = self.client.post('/runs', json={'schematic': str(stray)})
                self.assertEqual(response.status_code, 403)
        with self.subTest('wrong type'):
            note = Path(self.temp.name, 'notes.txt')
            note.write_text('x')
            self.assertEqual(self.client.post('/runs', json={'schematic': str(note)}).status_code, 400)
        with self.subTest('missing'):
            self.assertEqual(self.client.post(
                '/runs', json={'schematic': str(Path(self.temp.name, 'nope.kicad_sch'))}).status_code, 400)
        with self.subTest('traversal'):
            sneaky = Path(self.temp.name, '..', Path(self.temp.name).name, 'demo.kicad_sch')
            self.assertEqual(self.client.post('/runs', json={'schematic': str(sneaky)}).status_code, 202)

    def test_the_client_cannot_choose_the_executable_or_other_settings(self):
        for extra in ({'cli': 'calc.exe'}, {'model': 'x'}, {'socket': 'ipc://x'}):
            with self.subTest(extra=extra):
                response = self.client.post('/runs', json={'schematic': str(self.file), **extra})
                self.assertEqual(response.status_code, 422)

    def test_oversized_requests_are_rejected(self):
        response = self.client.post('/runs', json={'schematic': str(self.file), 'request': 'x' * 2001})

        self.assertEqual(response.status_code, 422)

    def test_missing_roots_are_refused_at_startup(self):
        with self.assertRaises(ValueError):
            RunService(Path(self.temp.name, 'other.sqlite'), 'cli', [])


class RunFlowTest(ApiCase):
    def test_a_run_waits_for_validation_without_touching_the_file(self):
        run_id = self.post_run()

        view = self.wait(run_id)

        self.assertEqual(view['status'], 'awaiting_validation')
        self.assertEqual([a['kind'] for a in view['review']['actions']], ['add_pwr_flag'])
        self.assertEqual(view['review']['changes'], ['Add PWR_FLAG on net GND'])
        self.assertTrue(view['review']['editor_risk'] is False)
        self.assertEqual(self.real_applies(), [])
        self.assertEqual(self.file.read_text(encoding='utf-8'), self.original)

    def test_an_approved_decision_applies_the_edit_once(self):
        run_id = self.post_run()
        view = self.wait(run_id)

        response = self.decide(run_id, view)
        finished = self.wait(run_id, until=('finished', 'failed'))

        self.assertEqual(response.status_code, 202)
        self.assertEqual(finished['outcome']['status'], 'applied')
        self.assertEqual(len(self.real_applies()), 1)
        self.assertEqual(self.decide(run_id, view).status_code, 409)
        self.assertEqual(len(self.real_applies()), 1)

    def test_a_declined_decision_writes_nothing(self):
        run_id = self.post_run()
        view = self.wait(run_id)

        self.decide(run_id, view, approved=False)

        self.assertEqual(self.wait(run_id, until=('finished',))['outcome']['status'], 'declined')
        self.assertEqual(self.real_applies(), [])

    def test_a_decision_for_another_proposal_is_refused(self):
        run_id = self.post_run()
        self.wait(run_id)

        response = self.client.post(f'/runs/{run_id}/decision',
                                    json={'approved': True, 'proposal_id': 'not-the-proposal'})

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.real_applies(), [])
        self.assertEqual(self.client.get(f'/runs/{run_id}').json()['status'], 'awaiting_validation')

    def test_a_missing_decision_field_is_not_an_approval(self):
        run_id = self.post_run()
        view = self.wait(run_id)

        response = self.client.post(f'/runs/{run_id}/decision',
                                    json={'proposal_id': view['review']['proposal_id']})

        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.real_applies(), [])

    def test_decisions_on_unknown_or_running_or_finished_runs_are_refused(self):
        self.assertEqual(self.client.post('/runs/nope/decision',
                                          json={'approved': True, 'proposal_id': 'x' * 10}).status_code, 404)
        self.assertEqual(self.client.get('/runs/nope').status_code, 404)

    def test_the_editor_risk_must_be_accepted_explicitly(self):
        self.editor['status'] = 'unknown'
        run_id = self.post_run()
        view = self.wait(run_id)

        self.decide(run_id, view)

        self.assertEqual(self.wait(run_id, until=('finished',))['outcome']['status'], 'refused')
        self.assertEqual(self.real_applies(), [])

    def test_a_failing_workflow_is_reported_without_a_traceback(self):
        self.execute_mock.side_effect = RuntimeError('kicad-cli exited with code 3: boom')
        run_id = self.post_run()

        view = self.wait(run_id)

        self.assertEqual(view['status'], 'failed')
        self.assertIn('RuntimeError: kicad-cli exited with code 3', view['error'])
        self.assertNotIn('Traceback', view['error'])

    def test_runs_are_listed_newest_first_without_their_review_payload(self):
        first = self.post_run()
        self.wait(first)
        second = self.post_run()
        self.wait(second)

        listing = self.client.get('/runs').json()

        self.assertEqual([item['run_id'] for item in listing], [second, first])
        self.assertTrue(all('review' not in item for item in listing))

    def test_a_request_is_passed_to_the_planner(self):
        prompts = []

        async def plan(token, prompt, model, response_type):
            prompts.append(prompt)
            return response_type(summary='Add R2', clarification='', actions=['add_component R2 Device:R 10k'])

        with patch('kicad_workflow.load_token', return_value='secret'), \
                patch('kicad_workflow.kicad_agent.analyze', plan):
            run_id = self.post_run(request='  add a 10k resistor  ')
            view = self.wait(run_id)

        self.assertEqual(view['request'], 'add a 10k resistor')
        self.assertEqual(view['review']['actions'][0]['reference'], 'R2')
        self.assertIn('add a 10k resistor', prompts[0])


class PersistenceTest(ApiCase):
    def test_a_pending_run_survives_a_server_restart(self):
        run_id = self.post_run()
        view = self.wait(run_id)
        self.service.close()

        restarted = self.new_service()
        client = self.client_for(restarted)
        again = client.get(f'/runs/{run_id}').json()

        self.assertEqual(again['status'], 'awaiting_validation')
        self.assertEqual(again['review']['proposal_id'], view['review']['proposal_id'])
        self.assertEqual(self.real_applies(), [])

        self.assertEqual(self.decide(run_id, again, client=client).status_code, 202)
        finished = self.wait(run_id, client=client, until=('finished', 'failed'))

        self.assertEqual(finished['outcome']['status'], 'applied')
        self.assertEqual(len(self.real_applies()), 1)

    def test_a_finished_run_and_the_run_list_survive_a_restart(self):
        run_id = self.post_run()
        view = self.wait(run_id)
        self.decide(run_id, view, approved=False)
        self.wait(run_id, until=('finished',))
        self.service.close()

        client = self.client_for(self.new_service())

        self.assertEqual(client.get(f'/runs/{run_id}').json()['outcome']['status'], 'declined')
        self.assertEqual([item['run_id'] for item in client.get('/runs').json()], [run_id])

    def test_a_run_cut_off_mid_way_is_reported_as_stalled(self):
        run_id = self.post_run()
        self.wait(run_id)
        self.service.close()
        restarted = self.new_service()
        config = {'configurable': {'thread_id': run_id}}
        restarted.graph.update_state(config, {'attempts': 0}, as_node='read')

        view = self.client_for(restarted).get(f'/runs/{run_id}').json()

        self.assertEqual(view['status'], 'stalled')
        self.assertEqual(self.client_for(restarted).post(
            f'/runs/{run_id}/decision', json={'approved': True, 'proposal_id': 'x' * 10}).status_code, 409)

    def test_the_database_never_contains_the_copilot_token(self):
        with patch('kicad_workflow.load_token', return_value='SECRET-TOKEN-VALUE'):
            run_id = self.post_run()
            self.wait(run_id)
        self.service.close()

        self.assertNotIn(b'SECRET-TOKEN-VALUE', self.database.read_bytes())

class WebInterfaceTest(ApiCase):
    def test_the_page_and_its_assets_are_served(self):
        anonymous = self.client

        for path, media in (('/', 'text/html'), ('/app.js', 'text/javascript'), ('/app.css', 'text/css')):
            with self.subTest(path=path):
                response = anonymous.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.headers['content-type'].startswith(media))
        self.assertIn('Agent KiCad', anonymous.get('/').text)

    def test_only_the_three_fixed_files_are_served(self):
        for path in ('/index.html', '/web/app.js', '/../kicad_api.py', '/app.js/../../kicad_api.py', '/kicad_api.py',
                     '/%2e%2e/kicad_api.py', '/.env'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_every_response_carries_strict_security_headers(self):
        for path in ('/', '/app.js', '/health', '/runs', '/missing'):
            with self.subTest(path=path):
                headers = self.client.get(path).headers
                policy = headers['content-security-policy']
                self.assertIn("default-src 'none'", policy)
                self.assertIn("script-src 'self'", policy)
                self.assertIn("frame-ancestors 'none'", policy)
                self.assertNotIn('unsafe', policy)
                self.assertEqual(headers['x-content-type-options'], 'nosniff')
                self.assertEqual(headers['referrer-policy'], 'no-referrer')
                self.assertEqual(headers['cache-control'], 'no-store')

    def test_the_page_is_refused_for_unknown_hosts(self):
        self.assertEqual(self.client.get('/', headers={'Host': 'evil.example'}).status_code, 400)

    def test_the_page_has_no_inline_script_style_or_event_handler(self):
        html = self.client.get('/').text

        for script in re.findall(r'<script\b[^>]*>', html):
            self.assertIn('src="/app.js"', script)
        self.assertNotRegex(html, r'<script[^>]*>\s*[^<\s]')
        self.assertNotRegex(html, r'<style\b')
        self.assertNotRegex(html, r'\son[a-z]+\s*=')
        self.assertNotRegex(html, r'style\s*=')
        self.assertNotRegex(html, r'(?:src|href)="https?:')

    def test_the_script_never_turns_data_into_html_or_code(self):
        script = self.client.get('/app.js').text

        for forbidden in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'eval(',
                          'new Function', 'setTimeout("', "setTimeout('", 'localStorage', 'dangerouslySet'):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, script)

    def test_the_script_uses_no_credentials_and_no_persistent_storage(self):
        script = self.client.get('/app.js').text

        self.assertNotIn('Authorization', script)
        self.assertNotIn('token', script.lower())
        self.assertNotIn('?token=', script)
        self.assertNotIn('location.hash', script)

    def test_a_missing_web_file_stops_the_server_at_startup(self):
        with patch('kicad_api.WEB_DIR', Path(self.temp.name, 'no-web')):
            with self.assertRaises(FileNotFoundError):
                create_app(self.service)
