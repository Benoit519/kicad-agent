import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import zipfile

import httpx

from easyeda_import import ConversionError, arc_midpoint, convert_footprint
from part_libraries import clean_name, project_library_path, with_library
from part_parse import (drop_models, footprint_info, footprint_name, rename_footprint, set_model, sniff_kind,
                        split_symbols, symbol_block, symbol_info, zip_members)
from part_sources import (assign_refs, clean_queries, format_parts, lcsc_results,
                          project_library_help, search_easyeda, search_stock)
from part_store import PartError, PartStore
from pcb_sexp import parse_node
from safe_fetch import FetchError, Fetcher
from schematic_actions import Libraries

FOOTPRINT = '''(footprint "Odd Name"
\t(version 20240108)
\t(layer "F.Cu")
\t(property "Reference" "REF**" (at 0 -2 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
\t(property "Value" "X" (at 0 2 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
\t(attr smd)
\t(pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))
\t(model "C:/foreign/path.step" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))
\t(model "${KICAD10_3DMODEL_DIR}/Stock.3dshapes/Keep.step" (offset (xyz 0 0 0)))
)
'''
STEP = b'ISO-10303-21;\nHEADER;\nENDSEC;\nEND-ISO-10303-21;\n'
SYMBOL_LIBRARY = ('(kicad_symbol_lib\n\t(version 20241209)\n\t(generator "x")\n'
                  '\t(symbol "AAA"\n\t\t(property "Value" "AAA"\n\t\t)\n\t\t(symbol "AAA_0_1"\n\t\t)\n'
                  '\t\t(symbol "AAA_1_1"\n\t\t\t(pin passive line\n\t\t\t\t(at 0 3.81 270)\n\t\t\t\t(number "1"\n\t\t\t\t)\n\t\t\t)\n'
                  '\t\t\t(pin passive line\n\t\t\t\t(at 0 -3.81 90)\n\t\t\t\t(number "2"\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n'
                  '\t(symbol "BBB"\n\t\t(extends "AAA")\n\t)\n)\n')

EASYEDA_PACKAGE = {
    'head': {'x': 400, 'y': 300, 'c_para': {'package': 'SOT 23/3', 'link': 'x'}},
    'shape': [
        'PAD~RECT~395~300~4~4~1~~1~0~393 298 397 298 397 302 393 302~0~p1~0~~Y~0~0~0.2~395,300',
        'PAD~OVAL~405~300~4~6~11~~2~1~403 297 407 297 407 303 403 303~90~p2~0~~Y~0~0~0.2~405,300',
        'PAD~POLYGON~400~310~4~4~1~~3~0~398 308 402 308 400 312~0~p3~0~~Y~0~0~0.2~400,310',
        'TRACK~1~3~~390 296 410 296 410 304~t1~0',
        'TRACK~1~1~~390 290 410 290~t2~0',
        'CIRCLE~395~292~1~1~3~c1~0~~',
        'ARC~1~3~~M 390 300 A 10 10 0 0 1 410 300~~a1~0',
        'HOLE~380~300~2~h1~0',
        'SOLIDREGION~99~~M 1 1 L 2 2 Z~solid~s1~~~~0',
        'SVGNODE~' + json.dumps({'attrs': {'c_etype': 'outline3D', 'uuid': 'a' * 32, 'z': '1', 'c_origin': '405,298',
                                            'c_rotation': '0,0,90'}}),
    ],
}


class LibraryTableTest(TestCase):
    def test_a_missing_table_is_created_and_a_present_one_is_not_changed_twice(self):
        created = with_library('', 'fp-lib-table', 'Agent_Footprints', '${KIPRJMOD}/Agent_Footprints.pretty')
        again = with_library(created, 'fp-lib-table', 'Agent_Footprints', '${KIPRJMOD}/Agent_Footprints.pretty')

        self.assertTrue(created.startswith('(fp_lib_table\n  (version 7)'))
        self.assertEqual(created, again)
        other = with_library(created, 'fp-lib-table', 'Other', '${KIPRJMOD}/Other.pretty')
        self.assertEqual(other.count('(lib '), 2)
        self.assertTrue(other.rstrip().endswith(')'))

    def test_crlf_tables_keep_their_line_endings(self):
        table = '(sym_lib_table\r\n  (version 7)\r\n)\r\n'

        result = with_library(table, 'sym-lib-table', 'Agent_Symbols', '${KIPRJMOD}/Agent_Symbols.kicad_sym')

        self.assertNotRegex(result, r'(?<!\r)\n')

    def test_project_library_paths_cannot_leave_the_project(self):
        with TemporaryDirectory() as folder:
            project = Path(folder, 'proj')
            project.mkdir()
            (project / 'fp-lib-table').write_text(
                '(fp_lib_table\n  (lib (name "Good")(type "KiCad")(uri "${KIPRJMOD}/Good.pretty")(options "")(descr ""))\n'
                '  (lib (name "Evil")(type "KiCad")(uri "${KIPRJMOD}/../Evil.pretty")(options "")(descr ""))\n'
                '  (lib (name "Abs")(type "KiCad")(uri "C:/x/Abs.pretty")(options "")(descr ""))\n)\n', encoding='utf-8')

            self.assertEqual(project_library_path(project, 'fp-lib-table', 'Good'), (project / 'Good.pretty').resolve())
            self.assertIsNone(project_library_path(project, 'fp-lib-table', 'Evil'))
            self.assertIsNone(project_library_path(project, 'fp-lib-table', 'Abs'))
            self.assertIsNone(project_library_path(project, 'fp-lib-table', 'Missing'))

    def test_clean_name_keeps_only_safe_characters(self):
        self.assertEqual(clean_name('SOT 23/3'), 'SOT_23_3')
        self.assertEqual(clean_name('../../evil'), 'evil')
        self.assertEqual(clean_name('***', 'Part'), 'Part')


class StoreTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = PartStore(Path(self.temp.name, 'parts'))

    def test_parts_are_named_by_their_hash_and_keep_their_meta(self):
        part_id = self.store.save(STEP, 'model', 'Body', extension='step')

        data, meta = self.store.load(part_id)

        self.assertEqual((data, meta['kind'], meta['name'], meta['extension']), (STEP, 'model', 'Body', 'step'))
        self.assertEqual(sorted(path.name for path in self.store.folder.iterdir()), [f'{part_id}.json', f'{part_id}.part'])

    def test_bad_ids_empty_and_oversized_files_are_refused(self):
        for part_id in ('../x', 'z' * 64, 'a' * 63, 'a' * 64):
            with self.subTest(part_id=part_id), self.assertRaises(PartError):
                self.store.load(part_id)
        with self.assertRaises(PartError):
            self.store.save(b'', 'model', 'x')
        with patch('part_store.MAX_PART_BYTES', 10), self.assertRaises(PartError):
            self.store.save(b'x' * 11, 'model', 'x')
        with self.assertRaises(PartError):
            self.store.save(b'x', 'weird', 'x')


class ParseTest(TestCase):
    def test_the_kind_comes_from_the_bytes(self):
        self.assertEqual(sniff_kind(FOOTPRINT.encode()), 'footprint')
        self.assertEqual(sniff_kind(b'\xef\xbb\xbf(module Old\n)'), 'footprint')
        self.assertEqual(sniff_kind(SYMBOL_LIBRARY.encode()), 'symbol')
        self.assertEqual(sniff_kind(STEP), 'step')
        self.assertEqual(sniff_kind(b'#VRML V2.0 utf8\n'), 'wrl')
        self.assertEqual(sniff_kind(b'PK\x03\x04rest'), 'zip')
        for data in (b'<svg onload=alert(1)>', b'MZ\x90\x00', b'(kicad_sch (version 1))'):
            with self.subTest(data=data), self.assertRaises(PartError):
                sniff_kind(data)

    def archive(self, entries):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as handle:
            for name, content in entries.items():
                handle.writestr(name, content)
        return buffer.getvalue()

    def test_archives_only_give_known_files_under_their_bare_names(self):
        data = self.archive({'KiCad/../../evil.kicad_mod': FOOTPRINT, 'a/b/body.STEP': STEP, 'readme.txt': 'x',
                             'script.exe': 'x', 'dir/': ''})

        found = dict(zip_members(data))

        self.assertEqual(set(found), {'evil.kicad_mod', 'body.STEP'})

    def test_archives_that_are_too_big_or_broken_are_refused(self):
        with self.assertRaises(PartError):
            zip_members(b'PK\x03\x04not really')
        with patch('part_parse.MAX_ZIP_ENTRIES', 1), self.assertRaises(PartError):
            zip_members(self.archive({'a.kicad_mod': FOOTPRINT, 'b.kicad_mod': FOOTPRINT}))
        with patch('part_parse.MAX_ZIP_BYTES', 10), self.assertRaises(PartError):
            zip_members(self.archive({'a.kicad_mod': FOOTPRINT}))
        with patch('part_parse.MAX_PART_BYTES', 10), self.assertRaises(PartError):
            zip_members(self.archive({'a.kicad_mod': FOOTPRINT}))

    def test_footprint_helpers(self):
        info = footprint_info(FOOTPRINT)

        self.assertEqual((info['pads'], info['pad_count'], info['width'], info['height']), (['1', '2'], 2, 3.0, 1.0))
        self.assertEqual(footprint_name(FOOTPRINT), 'Odd Name')
        renamed = rename_footprint(FOOTPRINT, 'Fresh')
        self.assertTrue(renamed.startswith('(footprint "Fresh"'))
        self.assertEqual(parse_node(renamed).head, 'footprint')

    def test_foreign_models_are_dropped_and_stock_ones_kept(self):
        text = drop_models(FOOTPRINT)

        self.assertNotIn('C:/foreign', text)
        self.assertIn('${KICAD10_3DMODEL_DIR}', text)
        self.assertEqual(parse_node(text).head, 'footprint')

    def test_set_model_leaves_exactly_one_model(self):
        text = set_model(FOOTPRINT, '${KIPRJMOD}/Agent_Footprints.3dshapes/X.step', [1, -2, 0.5], [0, 0, 270])

        models = list(parse_node(text).nodes('model'))
        self.assertEqual(len(models), 1)
        self.assertIn('(offset (xyz 1 -2 0.5))', text)
        self.assertIn('(rotate (xyz 0 0 270))', text)
        self.assertEqual(parse_node(text).head, 'footprint')

    def test_symbol_libraries_split_into_one_library_per_symbol(self):
        found = split_symbols(SYMBOL_LIBRARY)

        self.assertEqual([name for name, _ in found], ['AAA', 'BBB'])
        first = found[0][1]
        self.assertEqual(parse_node(first).head, 'kicad_symbol_lib')
        self.assertNotIn('BBB', first)
        info = symbol_info(symbol_block(first, 'AAA'))
        self.assertEqual((info['pins'], info['extends'], info['units']), (['1', '2'], False, 1))
        self.assertTrue(symbol_info(symbol_block(found[1][1], 'BBB'))['extends'])


def fetcher_for(handler, allowed=('easyeda.com', 'modules.easyeda.com')):
    return Fetcher(transport=httpx.MockTransport(handler), resolver=lambda host: ['93.184.216.34'], allowed=allowed)


class FetcherTest(TestCase):
    def test_only_https_on_allowed_hosts(self):
        calls = []
        fetcher = fetcher_for(lambda request: calls.append(request) or httpx.Response(200, content=b'ok'))

        self.assertEqual(fetcher.get('https://easyeda.com/x'), b'ok')
        for url in ('http://easyeda.com/x', 'https://evil.example/x', 'https://easyeda.com.evil.example/x',
                    'https://user@easyeda.com/x', 'https://easyeda.com:8443/x', 'file:///etc/passwd'):
            with self.subTest(url=url), self.assertRaises(FetchError):
                fetcher.get(url)
        self.assertEqual(len(calls), 1)

    def test_redirects_errors_and_private_addresses_are_refused(self):
        redirect = fetcher_for(lambda request: httpx.Response(302, headers={'Location': 'https://evil.example/'}))
        with self.assertRaises(FetchError):
            redirect.get('https://easyeda.com/x')
        missing = fetcher_for(lambda request: httpx.Response(404))
        with self.assertRaises(FetchError):
            missing.get('https://easyeda.com/x')
        for address in ('127.0.0.1', '10.0.0.5', '169.254.169.254', '::1'):
            private = Fetcher(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b'x')),
                              resolver=lambda host, address=address: [address])
            with self.subTest(address=address), self.assertRaises(FetchError):
                private.get('https://easyeda.com/x')

    def test_downloads_stop_at_the_size_limit(self):
        fetcher = fetcher_for(lambda request: httpx.Response(200, content=b'x' * 100))

        with self.assertRaises(FetchError):
            fetcher.get('https://easyeda.com/x', limit=50)
        self.assertEqual(len(fetcher.get('https://easyeda.com/x', limit=100)), 100)

    def test_form_posts_send_the_fields(self):
        seen = []
        fetcher = fetcher_for(lambda request: seen.append(request.content) or httpx.Response(200, content=b'{}'))

        fetcher.post_form('https://easyeda.com/api', {'wd': 'MCP'})

        self.assertEqual(seen, [b'wd=MCP'])


class EasyEdaConversionTest(TestCase):
    def test_a_package_becomes_a_kicad_footprint(self):
        converted = convert_footprint(EASYEDA_PACKAGE, 'C1', 'Title')

        node = parse_node(converted.text)
        self.assertEqual((node.head, converted.name, converted.pad_count), ('footprint', 'SOT_23_3', 3))
        self.assertIn('LCSC C1', converted.text)
        self.assertIn('JLCEDA/EasyEDA Official Library', converted.text)
        pads = {pad.atom(): pad for pad in node.nodes('pad')}
        self.assertEqual(set(pads), {'1', '2', '3', ''})
        self.assertEqual(pads['1'].first('at').atoms(), ['-1.27', '0'])
        self.assertEqual(pads['1'].first('size').atoms(), ['1.016', '1.016'])
        self.assertIn('thru_hole', pads['2'].atoms())
        self.assertEqual(pads['2'].first('at').atoms(), ['1.27', '0', '270'])
        self.assertIn('rect', pads['3'].atoms())
        self.assertTrue(any('polygon pad 3' in note for note in converted.notes))
        self.assertEqual(len(list(node.nodes('fp_line'))), 2)
        self.assertEqual(len(list(node.nodes('fp_circle'))), 1)
        self.assertEqual(len(list(node.nodes('fp_arc'))), 1)
        self.assertIsNotNone(node.first('attr'))
        courtyards = [item for item in node.nodes('fp_rect')]
        self.assertEqual(len(courtyards), 1)

    def test_the_3d_model_reference_and_placement_are_read(self):
        converted = convert_footprint(EASYEDA_PACKAGE, 'C1', 'Title')

        self.assertEqual(converted.model_uuid, 'a' * 32)
        self.assertEqual(converted.model_offset, (0.254 * 5, round(-0.254 * -2, 4), 0.254))
        self.assertEqual(converted.model_rotate, (0.0, 0.0, 270.0))

    def test_unusable_packages_are_refused(self):
        for package in ({}, {'shape': []}, {'head': {}, 'shape': ['TRACK~1~3~~0 0 1 1~t~0']}):
            with self.subTest(package=package), self.assertRaises(ConversionError):
                convert_footprint(package, 'C1', 'T')

    def test_arc_midpoint_is_on_the_circle(self):
        x, y = arc_midpoint(10, 0, 10, 0, 1, 0, 10)

        self.assertAlmostEqual(x ** 2 + y ** 2, 100, places=6)


COMPONENT = {'success': True, 'result': {'title': 'Part', 'packageDetail': {'dataStr': EASYEDA_PACKAGE}}}
SEARCH = {'success': True, 'result': {'lists': {'lcsc': [
    {'title': 'MCP23017-E/SO', 'szlcsc': {'number': 'C47023'},
     'dataStr': {'head': {'c_para': {'package': 'SOIC-28'}}}},
    {'title': 'junk', 'szlcsc': {'number': 'not-a-number'}}]}}}


def easyeda_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if request.method == 'POST' and url.endswith('/api/components/search'):
        return httpx.Response(200, json=SEARCH)
    if '/api/products/C47023/components' in url:
        return httpx.Response(200, json=COMPONENT)
    if url.endswith('a' * 32):
        return httpx.Response(200, content=STEP)
    return httpx.Response(404)


class SourcesTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = PartStore(self.root / 'parts')

    def test_search_results_keep_only_real_lcsc_numbers(self):
        found = lcsc_results(fetcher_for(easyeda_handler), 'MCP23017')

        self.assertEqual(found, [{'lcsc': 'C47023', 'title': 'MCP23017-E/SO', 'package': 'SOIC-28'}])
        self.assertEqual(lcsc_results(fetcher_for(easyeda_handler), 'c639770'), [{'lcsc': 'C639770', 'title': 'C639770'}])

    def test_a_download_stages_the_footprint_and_its_model_with_the_attribution(self):
        parts, notes = search_easyeda(fetcher_for(easyeda_handler), self.store, ['MCP23017'])

        self.assertEqual([part['kind'] for part in parts], ['footprint', 'model'])
        footprint, model = parts
        self.assertEqual(footprint['model_part'], model['part_id'])
        self.assertIn('JLCEDA/EasyEDA Official Library', footprint['attribution'])
        self.assertEqual(self.store.load(model['part_id'])[0], STEP)
        self.assertEqual(notes, [note for note in notes if 'polygon pad' in note])
        refs = assign_refs(parts)
        text = format_parts(None, refs, notes)
        self.assertIn('p1 footprint SOT_23_3 from EasyEDA / LCSC C47023', text)
        self.assertIn('with its 3D model p2', text)

    def test_a_missing_model_or_component_is_reported_not_fatal(self):
        def no_model(request):
            return httpx.Response(404) if str(request.url).endswith('a' * 32) else easyeda_handler(request)

        parts, notes = search_easyeda(fetcher_for(no_model), self.store, ['MCP23017'])
        self.assertEqual([part['kind'] for part in parts], ['footprint'])
        self.assertTrue(any('no 3D model' in note for note in notes))

        parts, notes = search_easyeda(fetcher_for(lambda request: httpx.Response(500)), self.store, ['MCP23017'])
        self.assertEqual(parts, [])
        self.assertTrue(notes)

    def test_a_download_that_is_not_a_step_file_is_not_kept(self):
        def html_model(request):
            return (httpx.Response(200, content=b'<html>') if str(request.url).endswith('a' * 32)
                    else easyeda_handler(request))

        parts, notes = search_easyeda(fetcher_for(html_model), self.store, ['MCP23017'])

        self.assertEqual([part['kind'] for part in parts], ['footprint'])
        self.assertTrue(any('no 3D model' in note for note in notes))

    def test_queries_are_cleaned(self):
        self.assertEqual(clean_queries(['MCP23017', 'mcp23017', 'ab', 'NE555; rm -rf /', ' C639770 ']),
                         ['MCP23017', 'NE555 rm -rf /', 'C639770'])

    def test_stock_search_follows_the_symbol_footprint_filters(self):
        symbols, footprints = self.root / 'symbols', self.root / 'footprints'
        (footprints / 'Package_SO.pretty').mkdir(parents=True)
        (footprints / 'Package_SO.pretty' / 'SOIC-28W_7.5x17.9mm.kicad_mod').write_text(
            '(footprint "x"\n(pad "1" smd rect)\n(pad "2" smd rect)\n(model "${KICAD10_3DMODEL_DIR}/x.step"))', encoding='utf-8')
        (footprints / 'Package_SO.pretty' / 'TSSOP-8.kicad_mod').write_text('(footprint "y")', encoding='utf-8')
        symbols.mkdir()
        (symbols / 'Interface.kicad_sym').write_text(
            '(kicad_symbol_lib\n\t(version 1)\n\t(symbol "MCP9999x-SO"\n\t\t(property "Description" "An expander"\n\t\t)\n'
            '\t\t(property "ki_fp_filters" "SOIC*7.5x17.9mm*"\n\t\t)\n\t\t(symbol "MCP9999x-SO_1_1"\n'
            '\t\t\t(pin passive line\n\t\t\t\t(at 0 0 0)\n\t\t\t\t(number "1"\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n)\n',
            encoding='utf-8')
        from part_sources import stock_footprint_names
        stock_footprint_names.cache_clear()

        found = search_stock(Libraries(symbols, footprints), ['MCP9999'])

        self.assertEqual([item['lib_id'] for item in found['symbols']], ['Interface:MCP9999x-SO'])
        self.assertEqual([(item['lib_id'], item['pads'], item['has_model']) for item in found['footprints']],
                         [('Package_SO:SOIC-28W_7.5x17.9mm', 2, True)])
        text = format_parts(found, [])
        self.assertIn('Interface:MCP9999x-SO (1 pins) An expander', text)
        self.assertIn('Package_SO:SOIC-28W_7.5x17.9mm (2 pads, 3D) fits Interface:MCP9999x-SO', text)

    def test_project_library_help_lists_earlier_imports(self):
        (self.root / 'Agent_Footprints.pretty').mkdir()
        (self.root / 'Agent_Footprints.pretty' / 'Foo.kicad_mod').write_text('(footprint "Foo")', encoding='utf-8')
        (self.root / 'Agent_Symbols.kicad_sym').write_text(SYMBOL_LIBRARY.replace('(symbol "AAA"', '\t(symbol "AAA"', 0),
                                                           encoding='utf-8')

        text = project_library_help(self.root)

        self.assertIn('Agent_Footprints:NAME): Foo', text)
        self.assertIn('Agent_Symbols:NAME): AAA, BBB', text)
        self.assertEqual(project_library_help(self.root / 'nothing'), '')
