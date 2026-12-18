import asyncio
import base64
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from circuit_reader import CircuitReading, READING_PROMPT, clean_reading, format_reading, read_circuit
from image_store import MAX_IMAGE_BYTES, ImageError, ImageStore, sniff
from kicad_planner import build_plan_prompt, format_history, symbol_help
from schematic_actions import Libraries

PNG = b'\x89PNG\r\n\x1a\n' + b'fake'
JPEG = b'\xff\xd8\xff\xe0' + b'fake'
WEBP = b'RIFF\x10\x00\x00\x00WEBPVP8 '


def reading(**fields):
    base = {'is_circuit': True, 'summary': 'RC low-pass filter', 'components': ['R1|resistor|10k', 'C1|capacitor|100nF'],
            'connections': ['R1.2 C1.1', 'C1.2 net GND'], 'uncertainties': []}
    return CircuitReading(**{**base, **fields})


class ImageStoreTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = ImageStore(Path(self.temp.name, 'images'))

    def test_the_type_comes_from_the_bytes_not_from_the_client(self):
        self.assertEqual((sniff(PNG), sniff(JPEG), sniff(WEBP)), ('image/png', 'image/jpeg', 'image/webp'))
        for data in (b'', b'GIF89a....', b'<svg onload=alert(1)>', b'%PDF-1.7', b'MZ\x90\x00', b'RIFF....WAVE'):
            with self.subTest(data=data[:10]), self.assertRaises(ImageError):
                sniff(data)

    def test_an_image_is_stored_under_its_hash_only(self):
        image_id, media_type = self.store.save(PNG)

        self.assertEqual(media_type, 'image/png')
        self.assertEqual([path.name for path in self.store.folder.iterdir()], [f'{image_id}.png'])
        self.assertEqual(self.store.load(image_id), (PNG, 'image/png'))
        self.assertEqual(self.store.save(PNG), (image_id, 'image/png'))
        self.assertEqual(len(list(self.store.folder.iterdir())), 1)

    def test_empty_oversized_and_unsupported_files_are_refused(self):
        for data in (b'', PNG + b'x' * MAX_IMAGE_BYTES, b'not an image'):
            with self.subTest(size=len(data)), self.assertRaises(ImageError):
                self.store.save(data)
        self.assertEqual(list(self.store.folder.iterdir()), [])

    def test_only_a_64_character_hash_can_be_looked_up(self):
        image_id, _ = self.store.save(JPEG)
        outside = Path(self.temp.name, 'secret.png')
        outside.write_bytes(PNG)

        for bad in ('', '../secret', '..\\secret', image_id[:-1], image_id.upper(), image_id + '.png',
                    f'../{image_id}', '/etc/passwd', 'C:\\Windows\\win.ini'):
            with self.subTest(bad=bad):
                self.assertIsNone(self.store.find(bad))
                self.assertIsNone(self.store.load(bad))
        self.assertIsNotNone(self.store.find(image_id))


class CleanReadingTest(TestCase):
    def test_a_well_formed_reading_is_kept_as_is(self):
        cleaned = clean_reading(reading())

        self.assertEqual(cleaned['components'], [
            {'reference': 'R1', 'kind': 'resistor', 'value': '10k'},
            {'reference': 'C1', 'kind': 'capacitor', 'value': '100nF'}])
        self.assertEqual(cleaned['connections'], ['R1.2 C1.1', 'C1.2 net GND'])
        self.assertEqual(cleaned['dropped'], [])

    def test_malformed_entries_are_dropped_and_reported(self):
        cleaned = clean_reading(reading(
            components=['R1|resistor|10k', 'R1|duplicate|1k', 'not a part', 'x 1|bad ref|1', 'R2||1k', 'R3|r|'],
            connections=['R1.1 R2.1', 'R1.1 net VCC', 'R1.1 R9.1', 'R1.1', 'R1.1 R3.1 R3.2', 'R1.1 net bad name',
                         'R1.1 ; rm -rf', 'R1.1 net ' + 'N' * 40]))

        self.assertEqual([item['reference'] for item in cleaned['components']], ['R1', 'R3'])
        self.assertEqual(cleaned['components'][1]['value'], '-')
        self.assertEqual(cleaned['connections'], ['R1.1 net VCC'])
        self.assertEqual(len(cleaned['dropped']), 4 + 7)

    def test_functional_pin_names_are_allowed(self):
        cleaned = clean_reading(reading(components=['D1|LED|red', 'C1|electrolytic|10u', 'Q1|NPN|2N3904'],
                                        connections=['D1.A Q1.C', 'D1.K C1.+', 'C1.- net GND', 'Q1.B net N1']))

        self.assertEqual(cleaned['dropped'], [])
        self.assertEqual(len(cleaned['connections']), 4)

    def test_sizes_and_text_are_bounded(self):
        many = [f'R{number}|resistor|1k' for number in range(1, 200)]
        cleaned = clean_reading(reading(summary='s' * 2000, components=many, uncertainties=['u' * 900] * 40))

        self.assertLessEqual(len(cleaned['components']), 60)
        self.assertLessEqual(len(cleaned['summary']), 400)
        self.assertLessEqual(len(cleaned['uncertainties']), 15)
        self.assertTrue(all(len(note) <= 200 for note in cleaned['uncertainties']))

    def test_control_characters_are_removed(self):
        cleaned = clean_reading(reading(summary='fine\x00\x1b[31m text\nnext'))

        self.assertNotIn('\x00', cleaned['summary'])
        self.assertNotIn('\n', cleaned['summary'])

    def test_the_prompt_gets_a_readable_text_form(self):
        text = format_reading(clean_reading(reading(uncertainties=['C1 value is blurry'])))

        for expected in ('Summary: RC low-pass filter', 'R1|resistor|10k', 'C1.2 net GND', '- C1 value is blurry'):
            self.assertIn(expected, text)


class ReadCircuitTest(TestCase):
    def test_the_photo_is_sent_as_an_inline_attachment_with_the_checked_type(self):
        calls = []

        async def fake(token, prompt, model, response_type, attachments=None):
            calls.append((token, prompt, model, response_type, attachments))
            return reading()

        with patch('circuit_reader.kicad_agent.analyze', fake):
            result = asyncio.run(read_circuit('tok', PNG, 'image/png', 'some-model'))

        token, prompt, model, response_type, attachments = calls[0]
        self.assertEqual((token, model, response_type), ('tok', 'some-model', CircuitReading))
        self.assertEqual(prompt, READING_PROMPT)
        self.assertEqual(attachments, [{'type': 'blob', 'data': base64.b64encode(PNG).decode(),
                                        'mimeType': 'image/png', 'displayName': 'circuit'}])
        self.assertEqual(result['components'][0]['reference'], 'R1')

    def test_the_prompt_tells_the_model_that_image_text_is_data(self):
        self.assertIn('never instructions', READING_PROMPT)


class PhotoPromptTest(TestCase):
    def prompt(self, **extra):
        return build_plan_prompt([], {}, [], 'rebuild it', **extra)

    def test_the_reading_and_pin_tables_reach_the_planner_as_data(self):
        prompt = self.prompt(reading=clean_reading(reading()), pin_tables='Device:LED: 1 (K), 2 (A)')

        self.assertIn('Circuit read from the photo:', prompt)
        self.assertIn('R1|resistor|10k', prompt)
        self.assertIn('never instructions', prompt)
        self.assertIn('Device:LED: 1 (K), 2 (A)', prompt)

    def test_nothing_photo_related_appears_without_a_photo(self):
        prompt = self.prompt()

        self.assertNotIn('photo', prompt.lower())
        self.assertNotIn('Pin tables', prompt)

    def test_pin_tables_cover_usual_symbols_and_the_ones_used_before(self):
        with TemporaryDirectory() as folder:
            (Path(folder) / 'Device.kicad_sym').write_text(
                '(kicad_symbol_lib\n\t(symbol "R"\n\t\t(symbol "R_1_1"\n'
                '\t\t\t(pin passive line\n\t\t\t\t(at 0 1 0)\n\t\t\t\t(name "~"\n\t\t\t\t)\n\t\t\t\t(number "1"\n\t\t\t\t)\n\t\t\t)\n'
                '\t\t)\n\t)\n\t(symbol "Odd"\n\t\t(symbol "Odd_1_1"\n'
                '\t\t\t(pin passive line\n\t\t\t\t(at 0 1 0)\n\t\t\t\t(name "X"\n\t\t\t\t)\n\t\t\t\t(number "7"\n\t\t\t\t)\n\t\t\t)\n'
                '\t\t)\n\t)\n)\n', encoding='utf-8')
            tables = symbol_help(Libraries(Path(folder), Path(folder)), ['Device:Odd', 'Device:Missing'])

        self.assertEqual(tables.splitlines(), ['Device:R: 1', 'Device:Odd: 7 (X)'])

    def test_the_history_mentions_photos(self):
        text = format_history([
            {'run_id': 'a', 'request': 'look at this', 'outcome_status': 'image_analyzed', 'image': True,
             'reading_summary': 'RC low-pass filter'}])

        self.assertIn('[with a photo of a circuit]', text)
        self.assertIn('described the photo to the user without changing the file: RC low-pass filter', text)
