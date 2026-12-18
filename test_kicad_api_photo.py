from pathlib import Path
from unittest.mock import patch

from circuit_reader import CircuitReading
from image_store import MAX_IMAGE_BYTES
from kicad_planner import Plan
from schematic_actions import Libraries
from test_kicad_api_memory import MemoryCase

PNG = b'\x89PNG\r\n\x1a\n' + b'fake'
READING = CircuitReading(
    is_circuit=True, summary='RC low-pass filter', components=['R1|resistor|10k', 'C1|capacitor|100nF'],
    connections=['R1.2 C1.1', 'C1.2 net GND'], uncertainties=['C1 value is blurry'])


class PhotoCase(MemoryCase):
    def setUp(self):
        super().setUp()
        self.readings = []
        self.reading_error = None

        async def fake_analyze(token, prompt, model, response_type, attachments=None):
            if response_type is CircuitReading:
                self.readings.append(attachments)
                if self.reading_error:
                    raise self.reading_error
                return self.next_reading
            self.prompts.append(prompt)
            return self.plans.pop(0)

        self.next_reading = READING
        for patcher in (patch('kicad_workflow.kicad_agent.analyze', fake_analyze),
                        patch('kicad_workflow.libraries', return_value=Libraries(Path('none'), Path('none')))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def upload(self, data=PNG, content_type='image/png', client=None, **kwargs):
        return (client or self.client).post('/images', content=data, headers={'Content-Type': content_type}, **kwargs)

    def image_id(self):
        response = self.upload()
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['image_id']


class UploadTest(PhotoCase):
    def test_an_uploaded_image_can_be_shown_back_and_is_stored_under_its_hash(self):
        response = self.upload()
        body = response.json()

        self.assertEqual((response.status_code, body['media_type'], body['bytes']), (201, 'image/png', len(PNG)))
        shown = self.client.get(f"/images/{body['image_id']}")
        self.assertEqual((shown.status_code, shown.content, shown.headers['content-type']), (200, PNG, 'image/png'))
        self.assertEqual(shown.headers['x-content-type-options'], 'nosniff')
        self.assertEqual([path.name for path in self.service.images.folder.iterdir()], [f"{body['image_id']}.png"])

    def test_the_declared_type_must_be_an_image_and_the_bytes_must_agree(self):
        self.assertEqual(self.upload(content_type='text/plain').status_code, 415)
        self.assertEqual(self.upload(content_type='application/json').status_code, 415)
        self.assertEqual(self.upload(data=b'<svg onload=alert(1)>').status_code, 400)
        self.assertEqual(self.upload(data=b'').status_code, 400)
        self.assertEqual(self.upload(data=PNG, content_type='application/octet-stream').status_code, 201)
        self.assertEqual(list(self.service.images.folder.glob('*.tmp')), [])

    def test_oversized_uploads_are_refused(self):
        response = self.upload(data=PNG + b'x' * MAX_IMAGE_BYTES)

        self.assertEqual(response.status_code, 413)
        self.assertEqual(list(self.service.images.folder.iterdir()), [])

    def test_other_sites_cannot_upload_or_read_images(self):
        image_id = self.image_id()

        evil = {'Origin': 'http://evil.example'}

        upload = self.client.post('/images', content=PNG, headers={'Content-Type': 'image/png', **evil})

        self.assertEqual(upload.status_code, 403)
        self.assertEqual(self.client.get(f'/images/{image_id}', headers=evil).status_code, 403)

    def test_only_a_hash_can_be_requested(self):
        self.image_id()

        for bad in ('x', '..%2f..%2fsecret', 'A' * 64, '0' * 64, '%2e%2e', 'demo.kicad_sch'):
            with self.subTest(bad=bad):
                self.assertEqual(self.client.get(f'/images/{bad}').status_code, 404)


class PhotoRunTest(PhotoCase):
    def test_analyzing_a_photo_describes_it_and_writes_nothing(self):
        image_id = self.image_id()

        run_id = self.post_run(image_id=image_id, image_only=True)
        view = self.wait(run_id, until=('finished', 'failed'))

        self.assertEqual(view['outcome']['status'], 'image_analyzed', view)
        self.assertEqual(view['outcome']['reading']['summary'], 'RC low-pass filter')
        self.assertEqual(view['outcome']['reading']['uncertainties'], ['C1 value is blurry'])
        self.assertEqual(view['image_id'], image_id)
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.execute_mock.call_args_list, [])
        self.assertEqual(self.file.read_text(encoding='utf-8'), self.original)
        self.assertEqual(self.readings[0][0]['mimeType'], 'image/png')

    def test_reproducing_a_photo_plans_from_the_reading_and_waits_for_validation(self):
        image_id = self.image_id()
        self.plan('Rebuild the filter', 'add_component R1 Device:R 10k', 'add_component C1 Device:C 100nF',
                  'connect R1.2 C1.1', 'connect C1.2 net GND')

        run_id = self.post_run(image_id=image_id)
        view = self.wait(run_id)

        self.assertEqual(view['status'], 'awaiting_validation', view)
        self.assertEqual(view['request'], 'Reproduce in this schematic the circuit read from the photo.')
        self.assertEqual(view['review']['reading']['components'][0]['reference'], 'R1')
        self.assertIn('Circuit read from the photo:', self.prompts[-1])
        self.assertIn('C1.2 net GND', self.prompts[-1])
        self.assertEqual(self.real_applies(), [])
        self.assertEqual(self.file.read_text(encoding='utf-8'), self.original)

        self.decide(run_id, view, accept_editor_risk=True)
        self.assertEqual(self.wait(run_id, until=('finished', 'failed'))['outcome']['status'], 'applied')
        self.assertEqual(len(self.real_applies()), 1)

    def test_the_user_request_goes_along_with_the_photo(self):
        image_id = self.image_id()
        self.plan('Rebuild', 'add_component R1 Device:R 4.7k')

        self.wait(self.post_run(image_id=image_id, request='R1 is really 4.7k, only build the resistor'))

        self.assertIn('User request: R1 is really 4.7k, only build the resistor', self.prompts[-1])

    def test_a_photo_is_read_once_then_the_reading_is_reused(self):
        image_id = self.image_id()
        self.wait(self.post_run(image_id=image_id, image_only=True), until=('finished',))
        self.plan('Rebuild', 'add_component R1 Device:R 10k')

        self.wait(self.post_run(image_id=image_id))

        self.assertEqual(len(self.readings), 1)
        self.assertIn('R1|resistor|10k', self.prompts[-1])

    def test_a_reading_can_be_redone(self):
        image_id = self.image_id()
        self.wait(self.post_run(image_id=image_id, image_only=True), until=('finished',))
        self.next_reading = CircuitReading(is_circuit=True, summary='Second look', components=['R9|resistor|1k'],
                                           connections=[], uncertainties=[])

        view = self.wait(self.post_run(image_id=image_id, image_only=True, reread=True), until=('finished',))

        self.assertEqual(len(self.readings), 2)
        self.assertEqual(view['outcome']['reading']['summary'], 'Second look')
        again = self.wait(self.post_run(image_id=image_id, image_only=True), until=('finished',))
        self.assertEqual(again['outcome']['reading']['summary'], 'Second look')

    def test_something_that_is_not_a_circuit_ends_with_a_question_and_no_plan(self):
        self.next_reading = CircuitReading(is_circuit=False, summary='A photo of a cat', components=[],
                                           connections=[], uncertainties=[])

        view = self.wait(self.post_run(image_id=self.image_id()), until=('finished',))

        self.assertEqual(view['outcome']['status'], 'needs_clarification')
        self.assertIn('A photo of a cat', view['outcome']['question'])
        self.assertEqual(self.prompts, [])

    def test_a_failed_reading_is_reported_without_details_and_writes_nothing(self):
        self.reading_error = RuntimeError('secret internals')

        view = self.wait(self.post_run(image_id=self.image_id()), until=('finished',))

        self.assertEqual(view['outcome']['status'], 'plan_failed')
        self.assertIn('Reading the photo failed (RuntimeError)', view['outcome']['reason'])
        self.assertNotIn('secret', str(view))
        self.assertEqual(self.execute_mock.call_args_list, [])

    def test_a_photo_plan_may_be_retried_once_more_than_a_text_plan(self):
        image_id = self.image_id()
        for _ in range(3):
            self.plan('bad', 'add_component R1')

        view = self.wait(self.post_run(image_id=image_id), until=('finished',))

        self.assertEqual(view['outcome']['status'], 'plan_failed')
        self.assertEqual(len(self.prompts), 3)

    def test_the_exchange_is_remembered_with_its_photo(self):
        image_id = self.image_id()
        self.wait(self.post_run(image_id=image_id, image_only=True), until=('finished',))
        self.plan('Add R2', 'add_component R2 Device:R 10k')

        self.wait(self.post_run(request='now add a resistor'))

        self.assertIn('[with a photo of a circuit]', self.prompts[-1])
        self.assertIn('described the photo to the user without changing the file: RC low-pass filter',
                      self.prompts[-1])


class PhotoRequestValidationTest(PhotoCase):
    def post(self, **fields):
        return self.client.post('/runs', json={'schematic': str(self.file), **fields})

    def test_unknown_malformed_or_misplaced_images_are_refused(self):
        self.assertEqual(self.post(image_id='a' * 64).status_code, 404)
        self.assertEqual(self.post(image_id='../../x').status_code, 422)
        self.assertEqual(self.post(image_id='A' * 64).status_code, 422)
        self.assertEqual(self.post(image_only=True).status_code, 400)
        self.assertEqual(self.execute_mock.call_args_list, [])

    def test_an_undo_cannot_carry_a_photo(self):
        first, _ = self.apply_request('add R2', 'add_component R2 Device:R 10k')

        response = self.post(image_id=self.image_id(), undo_run_id=first)

        self.assertEqual(response.status_code, 400)


class PhotoPageTest(PhotoCase):
    def test_the_page_offers_a_restricted_photo_picker_without_inline_code(self):
        html = self.client.get('/').text

        self.assertIn('id="photo"', html)
        self.assertIn('accept="image/png,image/jpeg,image/webp"', html)
        self.assertIn('id="analyze-photo"', html)
        self.assertNotIn('style=', html)
        self.assertNotRegex(html, r'\son[a-z]+\s*=')

    def test_the_script_uploads_the_raw_file_and_shows_images_from_its_own_origin_only(self):
        script = self.client.get('/app.js').text

        self.assertIn("api('/images', 'POST', file)", script)
        self.assertIn('`/images/${encodeURIComponent(', script)
        self.assertNotIn('data:', script)
        self.assertNotIn('blob:', script)
        self.assertNotIn('http://', script)
        self.assertNotIn('https://', script)

    def test_images_are_served_with_the_strict_policy_and_without_sniffing(self):
        headers = self.client.get(f'/images/{self.image_id()}').headers

        self.assertIn("img-src 'self'", headers['content-security-policy'])
        self.assertIn("default-src 'none'", headers['content-security-policy'])
        self.assertEqual(headers['x-content-type-options'], 'nosniff')
