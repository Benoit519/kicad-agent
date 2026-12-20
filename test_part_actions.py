"""Importing footprints, 3D models and symbols: editor actions, planner commands, workflow and API."""
import io
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
import zipfile

from kicad_planner import PartQuery, Plan, build_plan_prompt, describe_action, parse_action, parse_plan
from kicad_workflow import build_graph
from part_libraries import FOOTPRINT_FOLDER, MODELS_FOLDER, SYMBOL_FILE
from part_sources import assign_refs, stock_footprint_names
from part_store import PartStore
from schematic_actions import Action, ActionError, Libraries, build_edits, execute, parse_instances
from schematic_fix import read_text
from schematic_revert import restore_backup
from sheet_render import new_sheet_text
from test_kicad_api_memory import MemoryCase
from test_kicad_workflow import GraphCase
from test_part_files import (FOOTPRINT, STEP, SYMBOL_LIBRARY, easyeda_handler, fetcher_for)
from test_schematic_actions import BASE_INVENTORY, instance, schematic

CANDIDATES = [os.environ.get('KICAD_CLI', ''), r'C:\Program Files\KiCad\11.0\bin\kicad-cli.exe', shutil.which('kicad-cli') or '']
CLI = next((path for path in CANDIDATES if path and Path(path).is_file()), '')
MODEL_URI = '${KIPRJMOD}/Agent_Footprints.3dshapes/Odd_Name.step'


class EditorCase(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'symbols').mkdir()
        (self.root / 'footprints').mkdir()
        self.project = self.root / 'proj'
        self.project.mkdir()
        self.store = PartStore(self.root / 'parts')
        self.footprint = self.store.save(FOOTPRINT.encode(), 'footprint', 'Odd_Name', summary='2 pads')
        self.model = self.store.save(STEP, 'model', 'Body', extension='step', offset=[1, 2, 3], rotate=[0, 0, 90])
        self.symbol = self.store.save(split_first(SYMBOL_LIBRARY), 'symbol', 'AAA', original_name='AAA')
        self.libs = Libraries(self.root / 'symbols', self.root / 'footprints', self.project)
        self.text = schematic(instance('R1', 50.8, 66.04))

    def edit(self, *actions, libs=None, parts='store'):
        return build_edits(list(actions), self.text, BASE_INVENTORY, libs or self.libs, 'proj',
                           parts=self.store if parts == 'store' else None)


def split_first(library_text):
    from part_parse import split_symbols
    return split_symbols(library_text)[0][1].encode()


def import_footprint(part, name=''):
    return Action(kind='import_footprint', value=part, reference=name)


class EditorImportTest(EditorCase):
    def test_a_footprint_is_copied_into_the_project_library_and_registered(self):
        built = self.edit(import_footprint(self.footprint, 'Fresh'))

        self.assertEqual(built.errors, [])
        text = built.files[f'{FOOTPRINT_FOLDER}/Fresh.kicad_mod']
        self.assertTrue(text.startswith('(footprint "Fresh"'))
        self.assertNotIn('C:/foreign', text)
        self.assertIn('${KICAD10_3DMODEL_DIR}', text)
        self.assertIn('(name "Agent_Footprints")', built.files['fp-lib-table'])
        self.assertEqual(built.imports[0]['lib_id'], 'Agent_Footprints:Fresh')
        self.assertNotIn('Agent_Footprints', built.text)

    def test_the_default_name_is_the_part_name(self):
        built = self.edit(import_footprint(self.footprint))

        self.assertIn(f'{FOOTPRINT_FOLDER}/Odd_Name.kicad_mod', built.files)

    def test_an_imported_footprint_can_be_used_by_a_component_of_the_same_plan(self):
        built = self.edit(import_footprint(self.footprint), Action(
            kind='set_field', reference='R1', field_name='Footprint', value='Agent_Footprints:Odd_Name'))
        self.assertEqual(built.errors, [])
        self.assertIn('(property "Footprint" "Agent_Footprints:Odd_Name"', built.text)

    def test_names_must_be_new_and_safe(self):
        for name, message in (('../evil', 'letters, digits'), ('a b', 'letters, digits')):
            with self.subTest(name=name):
                self.assertIn(message, self.edit(import_footprint(self.footprint, name)).errors[0])
        twice = self.edit(import_footprint(self.footprint), import_footprint(self.footprint))
        self.assertIn('already exists', twice.errors[0])
        (self.project / FOOTPRINT_FOLDER).mkdir()
        (self.project / FOOTPRINT_FOLDER / 'Odd_Name.kicad_mod').write_text('(footprint "Odd_Name")', encoding='utf-8')
        self.assertIn('already exists', self.edit(import_footprint(self.footprint)).errors[0])

    def test_a_part_must_exist_and_have_the_right_kind(self):
        self.assertIn('not a footprint', self.edit(import_footprint(self.model)).errors[0])
        self.assertIn('Unknown part', self.edit(import_footprint('a' * 64)).errors[0])
        self.assertIn('no staged part', self.edit(import_footprint(self.footprint), parts=None).errors[0])
        self.assertIn('project folder', self.edit(
            import_footprint(self.footprint), libs=Libraries(self.root / 'symbols', self.root / 'footprints')).errors[0])

    def test_a_3d_model_is_stored_and_referenced_from_the_footprint(self):
        built = self.edit(import_footprint(self.footprint), Action(kind='attach_3d', value=self.model))

        self.assertEqual(built.errors, [])
        self.assertEqual(built.files[f'{MODELS_FOLDER}/Odd_Name.step'], STEP)
        footprint = built.files[f'{FOOTPRINT_FOLDER}/Odd_Name.kicad_mod']
        self.assertEqual(footprint.count('(model '), 1)
        self.assertIn(f'(model "{MODEL_URI}"', footprint)
        self.assertIn('(offset (xyz 1 2 3))', footprint)
        self.assertIn('(rotate (xyz 0 0 90))', footprint)

    def test_a_3d_model_can_be_attached_to_a_footprint_imported_earlier(self):
        (self.project / FOOTPRINT_FOLDER).mkdir()
        (self.project / FOOTPRINT_FOLDER / 'Old.kicad_mod').write_text(FOOTPRINT, encoding='utf-8')

        built = self.edit(Action(kind='attach_3d', value=self.model, footprint='Agent_Footprints:Old'))

        self.assertEqual(built.errors, [])
        self.assertEqual(set(built.files), {f'{FOOTPRINT_FOLDER}/Old.kicad_mod', f'{MODELS_FOLDER}/Old.step'})

    def test_attach_3d_needs_a_project_footprint(self):
        self.assertIn('import one first', self.edit(Action(kind='attach_3d', value=self.model)).errors[0])
        self.assertIn('does not exist', self.edit(
            Action(kind='attach_3d', value=self.model, footprint='Agent_Footprints:Nope')).errors[0])
        self.assertIn('only be attached', self.edit(
            Action(kind='attach_3d', value=self.model, footprint='Package_SO:SOIC-8')).errors[0])

    def test_a_footprint_with_a_linked_model_brings_it_along(self):
        linked = self.store.save(FOOTPRINT.replace('Odd Name', 'Linked').encode(), 'footprint', 'Linked',
                                 model_part=self.model)

        built = self.edit(import_footprint(linked))

        self.assertEqual(built.errors, [])
        self.assertIn(f'{MODELS_FOLDER}/Linked.step', built.files)
        self.assertEqual([item['kind'] for item in built.imports], ['footprint', 'model'])

    def test_a_failed_import_leaves_nothing_behind(self):
        built = self.edit(import_footprint(self.footprint), import_footprint(self.model))

        self.assertEqual(len(built.errors), 1)
        self.assertIn(f'{FOOTPRINT_FOLDER}/Odd_Name.kicad_mod', built.files)

    def test_project_libraries_from_the_tables_are_usable(self):
        (self.project / 'fp-lib-table').write_text(
            '(fp_lib_table\n  (lib (name "Mine")(type "KiCad")(uri "${KIPRJMOD}/Mine.pretty")(options "")(descr ""))\n)\n',
            encoding='utf-8')
        (self.project / 'Mine.pretty').mkdir()
        (self.project / 'Mine.pretty' / 'Thing.kicad_mod').write_text(FOOTPRINT, encoding='utf-8')

        built = self.edit(Action(kind='set_field', reference='R1', field_name='Footprint', value='Mine:Thing'))
        missing = self.edit(Action(kind='set_field', reference='R1', field_name='Footprint', value='Mine:Other'))

        self.assertEqual(built.errors, [])
        self.assertIn('not found', missing.errors[0])


class EditorSymbolTest(EditorCase):
    def test_a_symbol_is_added_to_the_project_library_and_can_be_placed(self):
        built = self.edit(Action(kind='import_symbol', value=self.symbol, reference='Mine'),
                          Action(kind='add_component', reference='U1', lib_id='Agent_Symbols:Mine'))

        self.assertEqual(built.errors, [])
        library = built.files[SYMBOL_FILE]
        self.assertIn('(symbol "Mine"', library)
        self.assertIn('(symbol "Mine_1_1"', library)
        self.assertNotIn('AAA', library)
        self.assertIn('(name "Agent_Symbols")', built.files['sym-lib-table'])
        self.assertIn('(symbol "Agent_Symbols:Mine"', built.text)
        self.assertIn('U1', {item['reference'] for item in parse_instances(built.text)})

    def test_a_second_symbol_joins_the_library_and_names_cannot_repeat(self):
        first = self.edit(Action(kind='import_symbol', value=self.symbol, reference='One'))
        (self.project / SYMBOL_FILE).write_text(first.files[SYMBOL_FILE], encoding='utf-8')

        second = self.edit(Action(kind='import_symbol', value=self.symbol, reference='Two'))
        again = self.edit(Action(kind='import_symbol', value=self.symbol, reference='One'))

        self.assertEqual(second.errors, [])
        self.assertEqual(second.files[SYMBOL_FILE].count('(symbol "One"'), 1)
        self.assertEqual(second.files[SYMBOL_FILE].count('(symbol "Two"'), 1)
        self.assertEqual(second.files[SYMBOL_FILE].count('(kicad_symbol_lib'), 1)
        self.assertIn('already exists', again.errors[0])

    def test_derived_symbols_are_refused(self):
        from part_parse import split_symbols
        derived = self.store.save(split_symbols(SYMBOL_LIBRARY)[1][1].encode(), 'symbol', 'BBB', original_name='BBB')

        built = self.edit(Action(kind='import_symbol', value=derived))

        self.assertIn('derives', built.errors[0])


class PlannerTest(TestCase):
    def test_the_import_commands_parse(self):
        self.assertEqual(parse_action('import_footprint p1').model_dump(include={'kind', 'value', 'reference'}),
                         {'kind': 'import_footprint', 'value': 'p1', 'reference': ''})
        self.assertEqual(parse_action('import_symbol p2 as Mine').reference, 'Mine')
        self.assertEqual(parse_action('attach_3d p3 Agent_Footprints:X').footprint, 'Agent_Footprints:X')
        self.assertEqual(parse_action('attach_3d p3').footprint, '')
        for line in ('import_footprint', 'import_footprint p1 as', 'import_footprint p1 to X', 'attach_3d a b c'):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_action(line)

    def test_refs_become_hashes_and_unknown_refs_are_rejected(self):
        parts = assign_refs([{'part_id': 'a' * 64, 'kind': 'footprint', 'name': 'X'},
                             {'part_id': 'b' * 64, 'kind': 'model', 'name': 'X'}])

        actions, errors = parse_plan(['import_footprint p1', 'attach_3d p2', 'import_footprint p9'], parts)

        self.assertEqual([action.value for action in actions], ['a' * 64, 'b' * 64])
        self.assertIn("unknown part 'p9'", errors[0])
        self.assertIn('p1, p2', errors[0])

    def test_describe_action_gives_a_short_command(self):
        action = Action(kind='import_footprint', value='a' * 64, reference='X')

        self.assertEqual(describe_action(action), 'import_footprint aaaaaaaa as X')

    def test_the_prompt_lists_staged_parts_only_when_there_are_some(self):
        with_parts = build_plan_prompt([], {}, [], 'x', parts_help='Staged parts: p1')
        without = build_plan_prompt([], {}, [], 'x')

        self.assertIn('Staged parts: p1', with_parts)
        self.assertNotIn('found for this request', without)
        self.assertIn('import_footprint PART', without)


class FindPartsCase(GraphCase):
    def setUp(self):
        super().setUp()
        self.prompts, self.plans, self.queries, self.query_prompts, self.calls = [], [], [], [], []
        self.symbols = Path(self.temp.name, 'symbols')
        self.footprints = Path(self.temp.name, 'footprints')
        self.symbols.mkdir()
        self.footprints.mkdir()
        stock_footprint_names.cache_clear()
        self.addCleanup(stock_footprint_names.cache_clear)
        self.parts_dir = Path(self.temp.name, 'parts')

        async def fake_analyze(token, prompt, model, response_type):
            if response_type is PartQuery:
                self.query_prompts.append(prompt)
                return PartQuery(queries=self.queries, package_hint='')
            self.prompts.append(prompt)
            return self.plans.pop(0)

        for patcher in (patch('kicad_workflow.load_token', return_value='secret'),
                        patch('kicad_workflow.kicad_agent.analyze', fake_analyze),
                        patch('kicad_workflow.libraries', return_value=Libraries(self.symbols, self.footprints))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def handler(self, request):
        self.calls.append(str(request.url))
        return easyeda_handler(request)

    def start_with(self, request, **extra):
        return self.start(request=request, parts_dir=str(self.parts_dir), **{'part_ids': [], **extra})

    def invoke(self, request, **extra):
        graph = build_graph(fetcher=fetcher_for(self.handler))
        return graph.invoke(self.start_with(request, **extra), {'configurable': {'thread_id': 't'}})


class FindPartsTest(FindPartsCase):
    def test_a_search_request_downloads_when_nothing_in_the_stock_fits(self):
        self.queries = ['MCP23017']
        self.plans.append(Plan(summary='Import', clarification='', actions=['import_footprint p1']))

        result = self.invoke('trouve une empreinte et un modele 3d pour MCP23017')

        payload = result['__interrupt__'][0].value
        self.assertEqual(len(self.query_prompts), 1)
        self.assertIn('Staged parts', self.prompts[0])
        self.assertIn('p1 footprint SOT_23_3 from EasyEDA / LCSC C47023', self.prompts[0])
        self.assertEqual(len(payload['actions'][0]['value']), 64)
        store = self.execute_mock.call_args.kwargs['parts']
        self.assertIsInstance(store, PartStore)
        self.assertEqual(store.meta(payload['actions'][0]['value'])['kind'], 'footprint')

    def test_the_stock_is_preferred_and_nothing_is_downloaded_unless_asked(self):
        (self.footprints / 'Package_SO.pretty').mkdir()
        (self.footprints / 'Package_SO.pretty' / 'SOIC-28.kicad_mod').write_text('(footprint "x"\n(pad "1" smd rect))', encoding='utf-8')
        (self.symbols / 'Interface.kicad_sym').write_text(
            '(kicad_symbol_lib\n\t(version 1)\n\t(symbol "MCP9999"\n\t\t(property "Footprint" "Package_SO:SOIC-28"\n\t\t)\n'
            '\t\t(symbol "MCP9999_1_1"\n\t\t\t(pin passive line\n\t\t\t\t(at 0 0 0)\n\t\t\t\t(number "1"\n\t\t\t\t)\n\t\t\t)\n\t\t)\n\t)\n)\n',
            encoding='utf-8')
        self.queries = ['MCP9999']
        self.plans.extend([Plan(summary='x', clarification='', actions=[]) for _ in range(2)])

        self.invoke('find a footprint for MCP9999')
        self.assertEqual(self.calls, [])
        self.assertIn('Package_SO:SOIC-28 (1 pads)', self.prompts[0])
        self.assertNotIn('Staged parts (downloaded', self.prompts[0])

        self.invoke('find and download a footprint for MCP9999')
        self.assertTrue(any('easyeda.com' in call for call in self.calls))

    def test_requests_that_do_not_look_for_parts_cost_no_extra_model_call_or_download(self):
        self.plans.append(Plan(summary='x', clarification='', actions=[]))

        self.invoke('set the footprint of R1 to Resistor_SMD:R_0603')

        self.assertEqual((self.query_prompts, self.calls), ([], []))

    def test_an_unknown_ref_sends_the_planner_back_with_the_list_of_refs(self):
        self.queries = ['MCP23017']
        self.plans.extend([Plan(summary='x', clarification='', actions=['import_footprint p9']),
                           Plan(summary='x', clarification='', actions=['import_footprint p1'])])

        result = self.invoke('find a footprint for MCP23017')

        self.assertIn("unknown part 'p9'", self.prompts[1])
        self.assertIn('__interrupt__', result)

    def test_uploaded_files_are_listed_without_any_search(self):
        store = PartStore(self.parts_dir)
        part_id = store.save(FOOTPRINT.encode(), 'footprint', 'Odd_Name', summary='2 pads', source='upload')
        self.plans.append(Plan(summary='x', clarification='', actions=['import_footprint p1 as Mine']))

        result = self.invoke("ajoute l'empreinte importee", part_ids=[part_id])

        self.assertEqual((self.query_prompts, self.calls), ([], []))
        self.assertIn('p1 footprint Odd_Name from upload: 2 pads', self.prompts[0])
        self.assertEqual(result['__interrupt__'][0].value['actions'][0]['value'], part_id)

    def test_what_earlier_imports_added_is_shown_to_the_planner(self):
        (self.file.parent / 'Agent_Footprints.pretty').mkdir()
        (self.file.parent / 'Agent_Footprints.pretty' / 'Mine.kicad_mod').write_text('(footprint "Mine")', encoding='utf-8')
        self.plans.append(Plan(summary='x', clarification='', actions=[]))

        self.invoke('use the footprint you imported')

        self.assertIn('Footprints already imported in this project (use as Agent_Footprints:NAME): Mine', self.prompts[0])


@skipUnless(CLI, 'kicad-cli 11 not found (set KICAD_CLI)')
class RealKiCadImportTest(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name, 'proj')
        self.project.mkdir()
        self.file = self.project / 'demo.kicad_sch'
        self.file.write_text(new_sheet_text('(version 20261130)\n(generator_version "11.0")'), encoding='utf-8')
        (self.project / 'demo.kicad_pro').write_text('{"meta": {"filename": "demo.kicad_pro", "version": 3}}', encoding='utf-8')
        self.store = PartStore(Path(self.temp.name, 'parts'))
        self.footprint = self.store.save(FOOTPRINT.encode(), 'footprint', 'Odd_Name', summary='2 pads')
        self.model = self.store.save(STEP, 'model', 'Body', extension='step', offset=[0, 0, 0], rotate=[0, 0, 0])
        self.symbol = self.store.save(split_first(SYMBOL_LIBRARY), 'symbol', 'AAA', original_name='AAA')

    def run_plan(self, *commands, parts=None):
        parts = assign_refs(parts or [])
        actions, errors = parse_plan(list(commands), parts)
        self.assertEqual(errors, [])
        return execute(self.file, actions, CLI, make_backup=True, rollback_on_erc_worse=False, parts=self.store)

    def parts(self):
        return [{'part_id': self.symbol, 'kind': 'symbol', 'name': 'AAA'},
                {'part_id': self.footprint, 'kind': 'footprint', 'name': 'Odd_Name'},
                {'part_id': self.model, 'kind': 'model', 'name': 'Body'}]

    def test_import_place_and_undo_with_the_real_kicad(self):
        result = self.run_plan('import_symbol p1 as Mine', 'import_footprint p2', 'attach_3d p3',
                               'add_component U1 Agent_Symbols:Mine - Agent_Footprints:Odd_Name', parts=self.parts())

        self.assertTrue(result['applied'], result)
        self.assertTrue((self.project / FOOTPRINT_FOLDER / 'Odd_Name.kicad_mod').is_file())
        self.assertEqual((self.project / MODELS_FOLDER / 'Odd_Name.step').read_bytes(), STEP)
        self.assertIn('Agent_Footprints', (self.project / 'fp-lib-table').read_text(encoding='utf-8'))
        self.assertIn('Agent_Symbols', (self.project / 'sym-lib-table').read_text(encoding='utf-8'))
        self.assertIn('"Agent_Footprints:Odd_Name"', read_text(self.file))
        created = {entry['file'] for entry in result['files'] if entry['created']}
        self.assertEqual(created, {'fp-lib-table', 'sym-lib-table', SYMBOL_FILE, f'{FOOTPRINT_FOLDER}/Odd_Name.kicad_mod',
                                   f'{MODELS_FOLDER}/Odd_Name.step'})

        undone = restore_backup(self.file, {'run_id': 'r1', 'files': result['files'], 'backup': result['backup'],
                                            'changes': result['changes']}, CLI, make_backup=False)

        self.assertTrue(undone['applied'], undone)
        self.assertFalse((self.project / FOOTPRINT_FOLDER / 'Odd_Name.kicad_mod').exists())
        self.assertFalse((self.project / 'fp-lib-table').exists())
        self.assertNotIn('U1', read_text(self.file))

    def test_a_footprint_with_too_few_pads_is_rolled_back(self):
        one_pad = FOOTPRINT.replace('\t(pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))\n', '')
        small = self.store.save(one_pad.encode(), 'footprint', 'Small')
        before = self.file.read_bytes()

        result = self.run_plan('import_symbol p1 as Mine', 'import_footprint p2',
                               'add_component U1 Agent_Symbols:Mine - Agent_Footprints:Small',
                               parts=[{'part_id': self.symbol, 'kind': 'symbol', 'name': 'AAA'},
                                      {'part_id': small, 'kind': 'footprint', 'name': 'Small'}])

        self.assertFalse(result['applied'])
        self.assertIn('no pad', result['error'])
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse((self.project / FOOTPRINT_FOLDER).exists())
        self.assertFalse((self.project / 'fp-lib-table').exists())

    def test_a_footprint_kicad_cannot_load_is_rolled_back(self):
        broken = self.store.save(b'(footprint "Broken"\n\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Paste" "F.Mask"))\n\t(bogus',
                                 'footprint', 'Broken')

        result = self.run_plan('import_footprint p1', parts=[{'part_id': broken, 'kind': 'footprint', 'name': 'Broken'}])

        self.assertFalse(result['applied'])
        self.assertFalse((self.project / FOOTPRINT_FOLDER).exists())


class ApiPartsCase(MemoryCase):
    def setUp(self):
        super().setUp()
        inner = self.execute_mock.side_effect
        self.execute_mock.side_effect = lambda *args, parts=None, **kwargs: inner(*args, **kwargs)

    def upload(self, data, name='part', client=None, headers=None, **kwargs):
        return (client or self.client).post(f'/parts?name={name}', content=data,
                                            headers={'Content-Type': 'application/octet-stream', **(headers or {})},
                                            **kwargs)


@skipUnless(CLI, 'kicad-cli 11 not found (set KICAD_CLI)')
class ApiPartsTest(ApiPartsCase):
    def setUp(self):
        super().setUp()
        self.service.cli = CLI

    def archive(self, entries):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as handle:
            for name, content in entries.items():
                handle.writestr(name, content)
        return buffer.getvalue()

    def test_files_are_checked_by_kicad_and_stored_under_their_hash(self):
        response = self.upload(FOOTPRINT.encode(), 'whatever.txt')

        self.assertEqual(response.status_code, 201, response.text)
        (part,) = response.json()['parts']
        self.assertEqual((part['kind'], part['name']), ('footprint', 'Odd_Name'))
        self.assertTrue(self.service.parts.exists(part['part_id']))
        preview = self.client.get(f"/parts/{part['part_id']}/preview")
        self.assertEqual((preview.status_code, preview.headers['content-type']), (200, 'image/svg+xml'))
        self.assertIn(b'<svg', preview.content)

    def test_an_archive_gives_each_of_its_parts(self):
        response = self.upload(self.archive({'x/part.kicad_mod': FOOTPRINT, 'part.step': STEP, 'a.kicad_sym': SYMBOL_LIBRARY.replace('\t(symbol "BBB"\n\t\t(extends "AAA")\n\t)\n', ''), 'note.txt': 'hi'}))

        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(sorted(part['kind'] for part in response.json()['parts']), ['footprint', 'model', 'symbol'])

    def test_bad_uploads_are_refused(self):
        self.assertEqual(self.upload(b'<svg onload=alert(1)>').status_code, 400)
        self.assertEqual(self.upload(b'').status_code, 400)
        self.assertEqual(self.upload(b'(footprint "Broken" (bogus').status_code, 400)
        with patch('kicad_api.MAX_PART_BYTES', 10):
            self.assertEqual(self.upload(FOOTPRINT.encode()).status_code, 413)
        self.assertEqual(list(self.service.parts.folder.glob('*')), [])

    def test_other_sites_cannot_upload_or_read_parts(self):
        part = self.upload(FOOTPRINT.encode()).json()['parts'][0]
        evil = {'Origin': 'http://evil.example'}

        self.assertEqual(self.upload(FOOTPRINT.encode(), headers=evil).status_code, 403)
        self.assertEqual(self.client.get(f"/parts/{part['part_id']}/preview", headers=evil).status_code, 403)
        for bad in ('../x', 'z' * 64, 'a' * 64):
            self.assertEqual(self.client.get(f'/parts/{bad}/preview').status_code, 404)

    def test_runs_carry_the_imported_files_and_validate_them(self):
        part = self.upload(FOOTPRINT.encode()).json()['parts'][0]

        self.plan('Import it', 'import_footprint p1 as Mine')
        run_id = self.post_run(request='ajoute cette empreinte', part_ids=[part['part_id']])
        view = self.wait(run_id)

        self.assertEqual(view['status'], 'awaiting_validation', view.get('error') or view)
        self.assertIn('p1 footprint Odd_Name', self.prompts[-1])
        self.assertEqual(view['review']['actions'][0]['value'], part['part_id'])
        bad = self.client.post('/runs', json={'schematic': str(self.file), 'request': 'x', 'part_ids': ['a' * 64]})
        self.assertEqual(bad.status_code, 404)
        no_request = self.client.post('/runs', json={'schematic': str(self.file), 'part_ids': [part['part_id']]})
        self.assertEqual(no_request.status_code, 400)
        malformed = self.client.post('/runs', json={'schematic': str(self.file), 'request': 'x', 'part_ids': ['nope']})
        self.assertEqual(malformed.status_code, 404)

    def test_boards_do_not_take_imported_files(self):
        part = self.upload(FOOTPRINT.encode()).json()['parts'][0]
        board = Path(self.temp.name, 'demo.kicad_pcb')
        board.write_text('(kicad_pcb)', encoding='utf-8')

        response = self.client.post('/runs', json={'schematic': str(board), 'request': 'x', 'part_ids': [part['part_id']]})

        self.assertEqual(response.status_code, 400)
