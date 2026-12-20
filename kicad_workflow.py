import argparse
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Callable, TypedDict
from uuid import uuid4
from xml.etree import ElementTree

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

import kicad_agent
from circuit_reader import read_circuit
from copilot_probe import load_token
from image_store import ImageError, sniff
from kicad_planner import (PART_KINDS, Plan, PartQuery, build_part_query_prompt, build_plan_prompt, erc_fix_actions,
                           parse_plan, symbol_help)
from part_sources import assign_refs, clean_queries, format_parts, project_library_help, search_easyeda, search_stock
from part_store import PartError, PartStore
from previews import schematic_preview
from safe_fetch import Fetcher
from schematic_actions import Action, describe_components, execute, libraries, paper_dimensions
from schematic_fix import approval_token, copy_project, erc_summary, read_text
from schematic_hierarchy import hierarchy_digest, load_hierarchy
from schematic_inventory import check_document, editor_status, input_file, read_schematic
from schematic_revert import restore_backup, undo_problems, undo_target as find_undo_target

KICAD_ERRORS = (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired,
                ElementTree.ParseError, KeyError)
EDITOR_CLOSED = 'not_open_in_reachable_editor'
MAX_PLAN_ATTEMPTS = 2
MAX_PHOTO_PLAN_ATTEMPTS = 3
MAX_SIMULATION_BYTES = 200 * 1024 * 1024
PART_WORDS = re.compile(r'footprint|empreinte|3d|mod[eè]le|model|symbol|\.step|\.stp|\.wrl|\.kicad_mod|\.kicad_sym',
                        re.I)
SEARCH_WORDS = re.compile(r'trouve|cherche|recherche|find|search|look ?up|t[eé]l[eé]charg|download|fetch|easyeda|lcsc',
                          re.I)
DOWNLOAD_WORDS = re.compile(r't[eé]l[eé]charg|download|easyeda|lcsc|internet|en ligne|online|\bweb\b', re.I)


class State(TypedDict, total=False):
    schematic: str
    cli: str
    socket: str | None
    analyze: bool
    model: str | None
    question: str
    request: str
    history: list
    undo_run_id: str
    undo_target: dict
    image_path: str
    image_only: bool
    reading: dict | None
    parts_dir: str
    part_ids: list
    parts: list
    parts_help: str
    file_digest: str
    text: str
    inventory: dict
    components: list
    hierarchy: list
    report: dict
    violations: list
    erc_before: dict
    editor: dict
    analysis: dict | None
    summary: str
    actions: list
    skipped: list
    attempts: int
    plan_error: str
    plan_errors: list
    syntax_rejected: bool
    clarification: str
    simulation: dict | None
    decision: dict
    outcome: dict


def describe_sheets(sheets: dict) -> list[str]:
    lines = []
    for path, sheet in sheets.items():
        if path == '/':
            lines.append(f'/ ({sheet.file}, the top sheet)')
            continue
        parent = sheets.get(path.rsplit('/', 1)[0] or '/')
        symbol = next((item for item in parent.symbols if item['name'] == path.rsplit('/', 1)[1]), None) if parent else None
        pins = ', '.join(f"{pin['name']} {pin['shape']}" for pin in symbol['pins']) if symbol else ''
        shared = ', its file is shared by several sheets so it cannot be edited' if sheet.shared else ''
        lines.append(f'{path} ({sheet.file}{shared}) pins: {pins or "none"}')
    return lines


def read(state: State) -> dict:
    schematic = input_file(Path(state['schematic']), '.kicad_sch')
    report = check_document(schematic, state['cli'], 'erc')['report']
    sheets = load_hierarchy(schematic)
    return {
        'schematic': str(schematic),
        'file_digest': hierarchy_digest(schematic),
        'text': read_text(schematic),
        'inventory': read_schematic(schematic, state['cli']),
        'components': [{**item, 'sheet': path} for path, sheet in sheets.items()
                       for item in describe_components(sheet.text)],
        'hierarchy': describe_sheets(sheets),
        'report': report,
        'violations': [v for sheet in report['sheets'] for v in sheet.get('violations', [])],
        'erc_before': erc_summary(report),
        'editor': editor_status(schematic, state.get('socket')),
    }


def analyze(state: State) -> dict:
    if not state.get('analyze'):
        return {'analysis': None}
    token = load_token()
    if not token:
        return {'analysis': {'error': 'COPILOT_GITHUB_TOKEN is not set in .env'}}
    violations = kicad_agent.erc_violations(state['report'])
    prompt = kicad_agent.build_prompt(state['inventory'], state['question'], violations)
    try:
        result = asyncio.run(kicad_agent.analyze(token, prompt, state.get('model')))
    except Exception as error:
        return {'analysis': {'error': f'Copilot analysis failed ({type(error).__name__})'}}
    return {'analysis': {
        **result.model_dump(),
        'ungrounded_references': kicad_agent.ungrounded_references(result, state['inventory'], violations),
    }}


def read_image(state: State) -> dict:
    if not state.get('image_path') or state.get('reading'):
        return {}
    token = load_token()
    if not token:
        return {'plan_error': 'COPILOT_GITHUB_TOKEN is not set in .env'}
    try:
        data = Path(state['image_path']).read_bytes()
        reading = asyncio.run(read_circuit(token, data, sniff(data), state.get('model')))
    except ImageError as error:
        return {'plan_error': str(error)}
    except Exception as error:
        return {'plan_error': f'Reading the photo failed ({type(error).__name__})'}
    return {'reading': reading}


def after_read_image(state: State) -> str:
    if state.get('plan_error'):
        return 'plan_failed'
    if state.get('image_only'):
        return 'image_described'
    reading = state.get('reading')
    if reading and not reading['is_circuit']:
        return 'not_a_circuit'
    return 'find_parts'


def make_find_parts(fetcher: Fetcher | None = None):
    def find_parts(state: State) -> dict:
        """Look for footprints, 3D models and symbols the request needs; only code reaches the network."""
        uploaded = state.get('part_ids') or []
        request = state.get('request') or ''
        searching = bool(request and PART_WORDS.search(request) and SEARCH_WORDS.search(request))
        if state.get('undo_run_id') or not state.get('parts_dir') or not (uploaded or searching):
            return {}
        store = PartStore(Path(state['parts_dir']))
        parts, notes, stock = [], [], None
        for part_id in uploaded:
            try:
                parts.append({'part_id': part_id, **store.meta(part_id)})
            except PartError as error:
                notes.append(str(error))
        if searching:
            queries, hint = [], ''
            token = load_token()
            if token:
                try:
                    found = asyncio.run(kicad_agent.analyze(token, build_part_query_prompt(request),
                                                            state.get('model'), PartQuery))
                    queries, hint = clean_queries(found.queries), found.package_hint.strip()[:60]
                except Exception as error:
                    notes.append(f'The part numbers could not be extracted ({type(error).__name__})')
            if queries:
                libs = replace(libraries(state['cli']), project=Path(state['schematic']).parent)
                stock = search_stock(libs, queries, hint)
                if DOWNLOAD_WORDS.search(request) or not stock['footprints']:
                    downloaded, more = search_easyeda(fetcher or Fetcher(), store, queries)
                    parts += [part for part in downloaded if part['part_id'] not in {p['part_id'] for p in parts}]
                    notes += more
        parts = assign_refs(parts)
        return {'parts': parts, 'parts_help': format_parts(stock, parts, notes)}
    return find_parts


def max_attempts(state: State) -> int:
    return MAX_PHOTO_PLAN_ATTEMPTS if state.get('reading') else MAX_PLAN_ATTEMPTS


def plan(state: State) -> dict:
    attempts = state.get('attempts', 0) + 1
    if state.get('undo_run_id'):
        return {
            'attempts': attempts, 'skipped': [], 'clarification': '', 'plan_error': '', 'syntax_rejected': False,
            'summary': 'Undo the last modification the agent applied to this file.',
            'actions': [Action(kind='undo_last', value=state['undo_run_id']).model_dump()],
        }
    if not state.get('request'):
        actions, skipped = erc_fix_actions(state['text'], state['violations'])
        return {
            'attempts': attempts, 'skipped': skipped, 'clarification': '', 'plan_error': '',
            'summary': 'Add a PWR_FLAG on each power net that ERC reports as not driven.',
            'actions': [action.model_dump() for action in actions],
        }
    token = load_token()
    if not token:
        return {'attempts': attempts, 'actions': [], 'plan_error': 'COPILOT_GITHUB_TOKEN is not set in .env'}
    violations = kicad_agent.erc_violations(state['report'])
    nets = {net['name']: [f"{node['reference']}.{node['pin']}" for node in net['connections']]
            for net in state['inventory']['nets']}
    pin_tables = ''
    if state.get('reading'):
        earlier = [Action(**action).lib_id for action in state.get('actions') or []
                   if action['kind'] == 'add_component']
        pin_tables = symbol_help(libraries(state['cli']), earlier, state['reading']['components'])
    name, width, height = paper_dimensions(state['text'])
    prompt = build_plan_prompt(state['components'], nets, violations, state['request'],
                               state.get('plan_errors'), state.get('history'), state.get('reading'),
                               pin_tables, f'; the sheet is {name}, {width} x {height} mm, x grows to the right and y downwards',
                               state.get('hierarchy'), '\n'.join(filter(None, [
                                   state.get('parts_help', ''), project_library_help(Path(state['schematic']).parent)])))
    try:
        result = asyncio.run(kicad_agent.analyze(token, prompt, state.get('model'), Plan))
    except Exception as error:
        return {'attempts': attempts, 'actions': [],
                'plan_error': f'Copilot planning failed ({type(error).__name__})'}
    actions, syntax_errors = parse_plan(result.actions, state.get('parts'))
    if syntax_errors:
        return {'attempts': attempts, 'actions': [], 'plan_error': '', 'clarification': '',
                'plan_errors': syntax_errors, 'syntax_rejected': True}
    return {
        'attempts': attempts, 'skipped': [], 'plan_error': '', 'summary': result.summary,
        'clarification': result.clarification, 'syntax_rejected': False,
        'actions': [action.model_dump() for action in actions],
    }


def after_plan(state: State) -> str:
    if state.get('plan_error'):
        return 'plan_failed'
    if state.get('syntax_rejected'):
        return 'plan' if state['attempts'] < max_attempts(state) else 'plan_failed'
    if state['actions']:
        return 'simulate'
    return 'needs_clarification' if state.get('clarification') else 'nothing_to_fix'


def folder_size(folder: Path) -> int:
    return sum(path.stat().st_size for path in folder.rglob('*') if path.is_file())


def parts_store(state: State) -> PartStore | None:
    return PartStore(Path(state['parts_dir'])) if state.get('parts_dir') else None


def part_args(state: State, actions: list[Action]) -> dict:
    return {'parts': parts_store(state)} if any(action.kind in PART_KINDS for action in actions) else {}


def simulate_undo(state: State, schematic: Path, actions: list[Action], previews: Path | None = None) -> dict:
    if len(actions) != 1:
        return {'simulation': None, 'plan_errors': ['undo must be the only command of a plan']}
    target, reason = find_undo_target(state.get('history') or [], actions[0].value)
    if target is None:
        return {'simulation': None, 'plan_errors': [reason]}
    problems = undo_problems(schematic, target)
    if problems:
        return {'simulation': None, 'plan_errors': problems}
    with TemporaryDirectory(prefix='kicad-simulation-') as temp:
        copy = Path(temp) / 'project'
        copy_project(schematic.parent, copy)
        result = restore_backup(copy / schematic.name, target, state['cli'], make_backup=False)
        if not result['applied']:
            return {'simulation': None, 'plan_errors': result.get('errors') or [result['error']]}
        preview = schematic_preview(state['cli'], schematic, copy / schematic.name, previews,
                                    approval_token(state['file_digest'], state['actions']))
    return {'undo_target': target, 'plan_errors': [],
            'simulation': {key: result[key] for key in ('changes', 'erc_before', 'erc_after', 'new_violations')}
                          | {'preview': preview}}


def make_simulate(previews: Path | None):
    def simulate(state: State) -> dict:
        """Run the plan on a throwaway copy of the project so the user reviews proven results."""
        schematic = Path(state['schematic'])
        if folder_size(schematic.parent) > MAX_SIMULATION_BYTES:
            return {'simulation': None, 'plan_error': 'The project folder is too large to simulate on a copy.'}
        actions = [Action(**action) for action in state['actions']]
        if any(action.kind == 'undo_last' for action in actions):
            return simulate_undo(state, schematic, actions, previews)
        with TemporaryDirectory(prefix='kicad-simulation-') as temp:
            copy = Path(temp) / 'project'
            copy_project(schematic.parent, copy)
            result = execute(copy / schematic.name, actions, state['cli'], make_backup=False,
                             rollback_on_erc_worse=not state.get('request'), **part_args(state, actions))
            if not result['applied']:
                return {'simulation': None, 'plan_errors': result.get('errors') or [result['error']]}
            preview = schematic_preview(state['cli'], schematic, copy / schematic.name, previews,
                                        approval_token(state['file_digest'], state['actions']))
        return {'simulation': {key: result[key] for key in ('changes', 'erc_before', 'erc_after', 'new_violations')}
                              | {'preview': preview, 'imports': result.get('imports', [])},
                'plan_errors': []}
    return simulate


def after_simulate(state: State) -> str:
    if state.get('plan_error'):
        return 'plan_failed'
    if not state['plan_errors']:
        return 'review'
    return 'plan' if state.get('request') and state['attempts'] < max_attempts(state) else 'plan_failed'


def review(state: State) -> dict:
    # The graph stops here until a person answers; nothing has been written yet.
    simulation = state['simulation']
    decision = interrupt({
        'schematic': state['schematic'],
        'request': state.get('request', ''),
        'undo': bool(state.get('undo_target')),
        'summary': state['summary'],
        'actions': state['actions'],
        'proposal_id': approval_token(state['file_digest'], state['actions']),
        'changes': simulation['changes'],
        'erc_before': simulation['erc_before'],
        'erc_after': simulation['erc_after'],
        'new_violations': simulation['new_violations'],
        'preview': simulation.get('preview'),
        'imports': simulation.get('imports', []),
        'analysis': state.get('analysis'),
        'reading': state.get('reading'),
        'editor': state['editor'],
        'editor_risk': state['editor']['status'] != EDITOR_CLOSED,
    })
    return {'decision': decision}


def apply(state: State) -> dict:
    schematic = Path(state['schematic'])
    if hierarchy_digest(schematic) != state['file_digest']:
        return {'outcome': {
            'status': 'refused',
            'reason': 'The file changed after the proposal was made; run the workflow again.',
        }}
    if state['editor']['status'] != EDITOR_CLOSED and not state['decision'].get('accept_editor_risk'):
        return {'outcome': {
            'status': 'refused',
            'reason': 'An editor may have this project open and the risk was not accepted.',
        }}
    if state.get('undo_target'):
        result = restore_backup(schematic, state['undo_target'], state['cli'], make_backup=True)
        if result.get('errors'):
            return {'outcome': {'status': 'refused', 'reason': ' '.join(result['errors'])}}
        return {'outcome': {'status': 'undone' if result['applied'] else 'rolled_back', **result}}
    actions = [Action(**action) for action in state['actions']]
    result = execute(schematic, actions, state['cli'], make_backup=True,
                     rollback_on_erc_worse=not state.get('request'), **part_args(state, actions))
    return {'outcome': {'status': 'applied' if result['applied'] else 'rolled_back', **result}}


def declined(state: State) -> dict:
    return {'outcome': {'status': 'declined', 'detail': 'The proposal was not validated; no file was written.'}}


def nothing_to_fix(state: State) -> dict:
    return {'outcome': {'status': 'nothing_to_fix', 'skipped': state.get('skipped', [])}}


def needs_clarification(state: State) -> dict:
    return {'outcome': {'status': 'needs_clarification', 'question': state['clarification']}}


def image_described(state: State) -> dict:
    return {'outcome': {'status': 'image_analyzed', 'reading': state['reading'],
                        'detail': 'Nothing was changed; ask to reproduce it to get a proposal.'}}


def not_a_circuit(state: State) -> dict:
    return {'outcome': {'status': 'needs_clarification',
                        'question': f'The image does not look like a circuit diagram: {state["reading"]["summary"]}'}}


def plan_failed(state: State) -> dict:
    return {'outcome': {'status': 'plan_failed',
                        'reason': state.get('plan_error') or '; '.join(state.get('plan_errors', [])),
                        'detail': 'No file was written.'}}


TERMINAL_NODES = (apply, declined, nothing_to_fix, needs_clarification, plan_failed, image_described,
                  not_a_circuit)


def build_graph(checkpointer=None, previews: Path | None = None, fetcher: Fetcher | None = None):
    graph = StateGraph(State)
    for node in (read, analyze, read_image, plan, review, *TERMINAL_NODES):
        graph.add_node(node.__name__, node)
    graph.add_node('simulate', make_simulate(previews))
    graph.add_node('find_parts', make_find_parts(fetcher))
    graph.add_edge(START, 'read')
    graph.add_edge('read', 'analyze')
    graph.add_edge('analyze', 'read_image')
    graph.add_conditional_edges('read_image', after_read_image,
                                ['find_parts', 'plan_failed', 'image_described', 'not_a_circuit'])
    graph.add_edge('find_parts', 'plan')
    graph.add_conditional_edges(
        'plan', after_plan, ['plan', 'simulate', 'needs_clarification', 'nothing_to_fix', 'plan_failed'])
    graph.add_conditional_edges('simulate', after_simulate, ['review', 'plan', 'plan_failed'])
    graph.add_conditional_edges(
        'review', lambda state: 'apply' if state['decision'].get('approved') is True else 'declined',
        ['apply', 'declined'])
    for node in TERMINAL_NODES:
        graph.add_edge(node.__name__, END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())


def run(graph, initial: dict, ask: Callable[[dict], dict], thread_id: str | None = None) -> dict:
    config = {'configurable': {'thread_id': thread_id or str(uuid4())}}
    result = graph.invoke(initial, config)
    if result.get('__interrupt__'):
        # An empty resume value is ignored by LangGraph and would pause the graph again.
        answer = ask(result['__interrupt__'][0].value) or {'approved': False}
        result = graph.invoke(Command(resume=answer), config)
    if result.get('__interrupt__'):
        raise RuntimeError('The workflow asked for validation more than once')
    return result


def ask_user(payload: dict, input_fn: Callable[[str], str] = input, output: Callable[[str], None] = print) -> dict:
    def confirm(question: str) -> bool:
        try:
            return input_fn(f'{question} [oui/non] ').strip().lower() in {'oui', 'o', 'yes', 'y'}
        except EOFError:
            return False

    output(json.dumps(payload, indent=2))
    if not confirm('Valider ces modifications et les appliquer au fichier ?'):
        return {'approved': False}
    if payload['editor_risk'] and not confirm(
            'KiCad peut avoir ce projet ouvert : enregistrer depuis l\'éditeur écraserait la modification. '
            'Continuer ?'):
        return {'approved': False}
    return {'approved': True, 'accept_editor_risk': payload['editor_risk']}


def main() -> int:
    parser = argparse.ArgumentParser(
        description='LangGraph workflow: read, plan, simulate, wait for your validation, then edit. '
                    'Without --request it proposes ERC fixes; with --request Copilot plans your change.')
    parser.add_argument('schematic', type=Path, help='Root schematic file')
    parser.add_argument('--cli', default='kicad-cli', help='Path or command name for kicad-cli')
    parser.add_argument('--request', default='',
                        help='Change to make, e.g. "add a 10k resistor R2 between C1 pin 1 and GND"')
    parser.add_argument('--analyze', action='store_true',
                        help='Send the inventory and ERC violations to Copilot for a review first')
    parser.add_argument('--question', default=kicad_agent.DEFAULT_QUESTION)
    parser.add_argument('--model', help='Optional Copilot model override')
    parser.add_argument('--socket', help='Override the KiCad IPC socket URI')
    args = parser.parse_args()

    initial = {'schematic': str(args.schematic), 'cli': args.cli, 'socket': args.socket,
               'analyze': args.analyze, 'question': args.question, 'model': args.model,
               'request': args.request.strip()}
    try:
        result = run(build_graph(), initial, ask_user)
    except KICAD_ERRORS as error:
        print(f'Workflow failed: {error}', file=sys.stderr)
        return 1
    print(json.dumps({'outcome': result['outcome'], 'erc_before': result['erc_before']}, indent=2))
    return 0 if result['outcome']['status'] in {
        'applied', 'declined', 'nothing_to_fix', 'needs_clarification'} else 1


if __name__ == '__main__':
    raise SystemExit(main())
