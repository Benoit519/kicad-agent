from pathlib import Path
import time

from fastapi.testclient import TestClient

from kicad_api import RunService, create_app
from pcb_planner import SYNC_REQUEST
from test_pcb_workflow import PcbGraphCase


class PcbApiCase(PcbGraphCase):
    def setUp(self):
        super().setUp()
        self.service = RunService(Path(self.temp.name, 'runs.sqlite'), 'cli', [Path(self.temp.name)])
        self.addCleanup(self.service.close)
        self.client = TestClient(create_app(self.service, allowed_hosts=['testserver']))

    def post_run(self, **fields):
        response = self.client.post('/runs', json={'schematic': str(self.board), **fields})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()['run_id']

    def wait(self, run_id, until=('awaiting_validation', 'finished', 'failed', 'stalled')):
        for _ in range(300):
            view = self.client.get(f'/runs/{run_id}').json()
            if view['status'] in until:
                return view
            time.sleep(0.02)
        self.fail(f'run stayed {view["status"]}')

    def approve(self, run_id, view, approved=True):
        return self.client.post(f'/runs/{run_id}/decision',
                                json={'approved': approved, 'proposal_id': view['review']['proposal_id']})


class PcbRunTest(PcbApiCase):
    def test_a_board_run_without_a_request_updates_the_pcb_from_the_schematic(self):
        run_id = self.post_run()

        view = self.wait(run_id)

        self.assertEqual(view['status'], 'awaiting_validation')
        self.assertEqual(view['request'], SYNC_REQUEST)
        self.assertEqual(view['review']['domain'], 'pcb')
        self.assertEqual([a['kind'] for a in view['review']['actions']], ['sync_from_schematic'])
        self.assertEqual(self.real_applies(), [])

    def test_approval_applies_and_the_exchange_is_remembered_in_board_terms(self):
        run_id = self.post_run()
        view = self.wait(run_id)

        self.assertEqual(self.approve(run_id, view).status_code, 202)
        done = self.wait(run_id, until=('finished', 'failed'))

        self.assertEqual(done['outcome']['status'], 'applied')
        self.assertEqual(len(self.real_applies()), 1)
        (exchange,) = self.service.history_for(str(self.board.resolve()))
        self.assertEqual((exchange['commands'], exchange['outcome_status']), (['sync'], 'applied'))

    def test_a_declined_board_proposal_writes_nothing(self):
        run_id = self.post_run()
        view = self.wait(run_id)

        self.approve(run_id, view, approved=False)

        self.assertEqual(self.wait(run_id, until=('finished',))['outcome']['status'], 'declined')
        self.assertEqual(self.real_applies(), [])

    def test_a_typed_request_is_planned_by_the_model(self):
        self.plan('outline 0 0 50 40', 'text "REV A" 5 5')
        run_id = self.post_run(request='draw a board and label it')

        view = self.wait(run_id)

        self.assertEqual([a['kind'] for a in view['review']['actions']], ['set_outline', 'add_text'])
        self.assertIn('draw a board and label it', self.prompts[0])

    def test_the_history_of_a_board_is_its_own(self):
        self.plan('outline 0 0 50 40')
        first = self.post_run(request='outline')
        self.approve(first, self.wait(first))
        self.wait(first, until=('finished',))
        self.plan('outline 0 0 60 40')

        second = self.post_run(request='bigger')
        self.wait(second)

        self.assertIn('outline', self.prompts[-1])
        self.assertIn('applied to the file: outline 0 0 50 40', self.prompts[-1])

    def test_photos_and_copilot_analysis_are_for_schematics_only(self):
        for extra in ({'image_id': 'a' * 64}, {'image_only': True}, {'analyze': True}):
            with self.subTest(extra=extra):
                response = self.client.post('/runs', json={'schematic': str(self.board), **extra})
                self.assertEqual(response.status_code, 400)
                self.assertIn('only available for schematics', response.json()['detail'])

    def test_boards_outside_the_allowed_folders_are_refused(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as other:
            stray = Path(other, 'x.kicad_pcb')
            stray.write_text('(kicad_pcb)')

            self.assertEqual(self.client.post('/runs', json={'schematic': str(stray)}).status_code, 403)

    def test_an_undo_of_an_unknown_modification_is_refused(self):
        response = self.client.post('/runs', json={'schematic': str(self.board), 'undo_run_id': 'a' * 32})

        self.assertEqual(response.status_code, 404)

    def test_the_review_carries_the_preview_names(self):
        view = self.wait(self.post_run())

        self.assertEqual(view['review']['preview'], self.previews)


class PreviewRouteTest(PcbApiCase):
    NAME = '0123456789abcdef-after-1.svg'

    def test_a_preview_is_served_as_an_svg_image(self):
        self.service.previews.mkdir(parents=True, exist_ok=True)
        (self.service.previews / self.NAME).write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding='utf-8')

        response = self.client.get(f'/previews/{self.NAME}')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['content-type'], 'image/svg+xml')
        self.assertIn("default-src 'none'", response.headers['content-security-policy'])

    def test_only_generated_names_are_accepted(self):
        self.service.previews.mkdir(parents=True, exist_ok=True)
        (self.service.previews / 'secret.txt').write_text('x', encoding='utf-8')
        for name in ('secret.txt', '..%2Fruns.sqlite', 'ABCDEF0123456789-after-1.svg', '0123456789abcdef-middle-1.svg',
                     '0123456789abcdef-after-1.svg.bak', '0123456789abcde-after-1.svg', '0123456789abcdef-after.svg',
                     '0123456789abcdef-after-5.svg', '0123456789abcdef-after-0.svg', self.NAME):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(f'/previews/{name}').status_code, 404)
