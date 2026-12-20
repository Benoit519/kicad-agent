from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from previews import MAX_PAGES, board_preview, content_box, crop, page_box, schematic_preview, sheet_pages
from kicad_workflow import build_graph
from test_kicad_workflow import GraphCase


def svg(body: str, date: str = '2026-01-01') -> bytes:
    return f'<svg><title>SVG Image date {date}</title>{body}</svg>'.encode('utf-8')


class PreviewCase(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.previews = self.root / 'previews'
        self.before_file, self.after_file = self.root / 'a' / 'demo.kicad_sch', self.root / 'b' / 'demo.kicad_sch'
        self.drawn = {'a': {}, 'b': {}}

        def fake_cli(cli, *arguments):
            folder = Path(arguments[arguments.index('--output') + 1])
            source = Path(arguments[-1])
            folder.mkdir(parents=True, exist_ok=True)
            for key, data in self.drawn[source.parent.name].items():
                (folder / f'demo{key}.svg').write_bytes(data)

        patcher = patch('previews.run_kicad', side_effect=fake_cli)
        patcher.start()
        self.addCleanup(patcher.stop)

    def preview(self, previews='default'):
        return schematic_preview('cli', self.before_file, self.after_file,
                                 self.previews if previews == 'default' else previews, 'abcdef0123456789')

    def names(self):
        return sorted(path.name for path in self.previews.glob('*.svg'))


class SchematicPreviewTest(PreviewCase):
    def test_pages_are_named_by_sheet(self):
        self.drawn['a'] = {'': svg('x'), '-PSU': svg('y')}

        found = sheet_pages('cli', self.before_file, self.root / 'out')

        self.assertEqual(sorted(found), ['', '-PSU'])

    def test_only_changed_pages_are_shown_and_the_export_date_is_ignored(self):
        self.drawn['a'] = {'': svg('same', '2026-01-01'), '-PSU': svg('old')}
        self.drawn['b'] = {'': svg('same', '2026-02-02'), '-PSU': svg('new')}

        result = self.preview()

        self.assertEqual(result, {'pages': [{'file': 'PSU', 'before': 'abcdef0123456789-before-1.svg',
                                             'after': 'abcdef0123456789-after-1.svg'}]})
        self.assertEqual(self.names(), ['abcdef0123456789-after-1.svg', 'abcdef0123456789-before-1.svg'])
        self.assertIn(b'new', (self.previews / 'abcdef0123456789-after-1.svg').read_bytes())

    def test_the_root_page_is_labelled_with_the_file_name(self):
        self.drawn['a'] = {'': svg('old')}
        self.drawn['b'] = {'': svg('new')}

        self.assertEqual(self.preview()['pages'][0]['file'], 'demo.kicad_sch')

    def test_a_new_sheet_has_no_before(self):
        self.drawn['a'] = {'': svg('same')}
        self.drawn['b'] = {'': svg('same'), '-NEW': svg('fresh')}

        (page,) = self.preview()['pages']

        self.assertEqual((page['file'], page['before']), ('NEW', None))
        self.assertEqual(self.names(), ['abcdef0123456789-after-1.svg'])

    def test_nothing_changed_means_no_preview(self):
        self.drawn['a'] = self.drawn['b'] = {'': svg('same')}

        self.assertIsNone(self.preview())

    def test_the_number_of_pages_is_limited(self):
        self.drawn['a'] = {f'-S{n}': svg('old') for n in range(MAX_PAGES + 3)}
        self.drawn['b'] = {f'-S{n}': svg('new') for n in range(MAX_PAGES + 3)}

        self.assertEqual(len(self.preview()['pages']), MAX_PAGES)

    def test_a_huge_page_is_skipped(self):
        self.drawn['a'] = {'': svg('old')}
        self.drawn['b'] = {'': svg('new')}

        with patch('previews.MAX_PREVIEW_BYTES', 10):
            self.assertIsNone(self.preview())

    def test_nothing_is_drawn_without_a_folder_or_when_kicad_fails(self):
        self.drawn['a'] = {'': svg('old')}
        self.drawn['b'] = {'': svg('new')}
        self.assertIsNone(self.preview(previews=None))

        with patch('previews.run_kicad', side_effect=RuntimeError('boom')):
            self.assertIsNone(self.preview())


class BoardPreviewTest(PreviewCase):
    def test_the_board_is_drawn_before_and_after(self):
        def fake_export(cli, board, layers, destination):
            destination.write_bytes(svg(board.parent.name))

        with patch('previews.export_preview', side_effect=fake_export) as export:
            result = board_preview('cli', self.root / 'a' / 'demo.kicad_pcb', self.root / 'b' / 'demo.kicad_pcb',
                                   self.previews, 'abcdef0123456789')

        self.assertEqual(result, {'pages': [{'file': 'demo.kicad_pcb', 'before': 'abcdef0123456789-before-1.svg',
                                             'after': 'abcdef0123456789-after-1.svg'}]})
        self.assertIn('F.Cu', export.call_args.args[2])
        self.assertTrue((self.previews / 'abcdef0123456789-before-1.svg').read_bytes().endswith(b'a</svg>'))

    def test_a_failure_gives_no_preview(self):
        with patch('previews.export_preview', side_effect=RuntimeError('boom')):
            self.assertIsNone(board_preview('cli', self.root / 'demo.kicad_pcb', self.root / 'x.kicad_pcb', self.previews, 'p'))


class CropTest(TestCase):
    PAGE = ('<svg\n  version="1.1"\n  width="297.0022mm" height="210.0072mm" viewBox="0.0000 0.0000 297.0022 210.0072">\n'
            '<path d="M60.9600 83.8200\nL70.0000 83.8200\nA5.0 5.0 0 0 1 80.0 90.5"/>\n'
            '<text x="61.0" y="100.0">R1</text><rect x="10.0" y="20.0" width="4.0" height="6.0"/></svg>')

    def test_the_box_covers_paths_arc_ends_texts_and_rectangles(self):
        self.assertEqual(content_box(self.PAGE), (10.0, 20.0, 80.0, 100.0))

    def test_an_empty_page_has_no_box(self):
        self.assertIsNone(content_box('<svg width="1mm" height="1mm" viewBox="0 0 1 1"></svg>'))

    def test_cropping_rewrites_the_view_to_the_box_plus_a_margin(self):
        cropped = crop(self.PAGE, (10.0, 20.0, 80.0, 100.0))

        self.assertIn('width="86.0000mm" height="96.0000mm" viewBox="2.0000 12.0000 86.0000 96.0000"', cropped)
        self.assertIn('<path d="M60.9600', cropped)

    def test_both_versions_of_a_page_share_one_box(self):
        with TemporaryDirectory() as temp:
            old, new = Path(temp, 'old.svg'), Path(temp, 'new.svg')
            old.write_text(self.PAGE, encoding='utf-8')
            new.write_text(self.PAGE.replace('x="61.0" y="100.0"', 'x="150.0" y="100.0"'), encoding='utf-8')

            self.assertEqual(page_box(old, new), (10.0, 20.0, 150.0, 100.0))
            self.assertEqual(page_box(None, old), (10.0, 20.0, 80.0, 100.0))


class WorkflowPreviewTest(GraphCase):
    def test_the_schematic_review_carries_the_preview_of_the_simulated_copy(self):
        shown = {'pages': [{'file': 'demo.kicad_sch', 'before': 'a' * 16 + '-before-1.svg', 'after': 'a' * 16 + '-after-1.svg'}]}
        previews = Path(self.temp.name, 'previews')
        with patch('kicad_workflow.schematic_preview', return_value=shown) as drawn:
            payload = build_graph(previews=previews).invoke(self.start(), {'configurable': {'thread_id': 't'}})['__interrupt__'][0].value

        self.assertEqual(payload['preview'], shown)
        cli, before, after, folder, proposal = drawn.call_args.args
        self.assertEqual((cli, before, folder, proposal), ('cli', self.file, previews, payload['proposal_id']))
        self.assertNotEqual(after.parent, self.file.parent)
        self.assertEqual(self.real_applies(), [])

    def test_without_a_previews_folder_there_is_simply_no_preview(self):
        payload = build_graph().invoke(self.start(), {'configurable': {'thread_id': 't'}})['__interrupt__'][0].value

        self.assertIsNone(payload['preview'])
