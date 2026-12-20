"""The board workflow: read the saved board, plan with the model, prove the plan on a copy, ask, then write."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

import kicad_agent
from copilot_probe import load_token
from kicad_planner import Plan, format_history
from kicad_workflow import EDITOR_CLOSED, MAX_SIMULATION_BYTES, folder_size
from pcb_actions import PcbAction
from pcb_execute import (check_board, execute_pcb, project_rules, read_board_netlist, restore_pcb, schematic_for)
from pcb_model import read_board
from pcb_planner import SYNC_REQUEST, build_pcb_prompt, describe_board, parse_pcb_plan
from previews import board_preview
from schematic_fix import approval_token, copy_project, digest, read_text
from schematic_inventory import editor_status, input_file
from schematic_revert import undo_problems, undo_target as find_undo_target

MAX_PLAN_ATTEMPTS = 3  # geometry is easy to get wrong; each failure comes back to the model with KiCad's reason


class PcbState(TypedDict, total=False):
    board: str
    cli: str
    socket: str | None
    model: str | None
    request: str
    history: list
    undo_run_id: str
    undo_target: dict
    file_digest: str
    facts: list
    editor: dict
    summary: str
    actions: list
    attempts: int
    plan_error: str
    plan_errors: list
    syntax_rejected: bool
    clarification: str
    simulation: dict | None
    decision: dict
    outcome: dict


def read(state: PcbState) -> dict:
    board = input_file(Path(state['board']), '.kicad_pcb')
    text = read_text(board)
    parsed = read_board(text)
    netlist = read_board_netlist(board, state['cli'])
    report = check_board(board, state['cli'], text)
    return {
        'board': str(board), 'file_digest': digest(board),
        'facts': describe_board(parsed, report, netlist, project_rules(board)),
        'editor': editor_status(board, state.get('socket')),
    }


def plan(state: PcbState) -> dict:
    attempts = state.get('attempts', 0) + 1
    base = {'attempts': attempts, 'plan_error': '', 'clarification': '', 'syntax_rejected': False}
    if state.get('undo_run_id'):
        return {**base, 'summary': 'Undo the last modification the agent applied to this board.',
                'actions': [PcbAction(kind='undo_last', text=state['undo_run_id']).model_dump()]}
    if state.get('request') == SYNC_REQUEST:
        if schematic_for(Path(state['board'])) is None:
            return {**base, 'actions': [], 'plan_error': 'There is no schematic next to this board to update it from.'}
        return {**base, 'summary': 'Update the board from the schematic: missing footprints and pad nets.',
                'actions': [PcbAction(kind='sync_from_schematic').model_dump()]}
    token = load_token()
    if not token:
        return {'attempts': attempts, 'actions': [], 'plan_error': 'COPILOT_GITHUB_TOKEN is not set in .env'}
    prompt = build_pcb_prompt(state['facts'], state['request'], state.get('plan_errors'),
                              format_history(state.get('history') or []))
    try:
        result = asyncio.run(kicad_agent.analyze(token, prompt, state.get('model'), Plan))
    except Exception as error:
        return {'attempts': attempts, 'actions': [], 'plan_error': f'Copilot planning failed ({type(error).__name__})'}
    actions, syntax_errors = parse_pcb_plan(result.actions)
    if syntax_errors:
        return {'attempts': attempts, 'actions': [], 'plan_error': '', 'clarification': '',
                'plan_errors': syntax_errors, 'syntax_rejected': True}
    return {**base, 'summary': result.summary, 'clarification': result.clarification,
            'actions': [action.model_dump() for action in actions]}


def after_plan(state: PcbState) -> str:
    if state.get('plan_error'):
        return 'plan_failed'
    if state.get('syntax_rejected'):
        return 'plan' if state['attempts'] < MAX_PLAN_ATTEMPTS else 'plan_failed'
    if state['actions']:
        return 'simulate'
    return 'needs_clarification' if state.get('clarification') else 'plan_failed'


def simulate_undo(state: PcbState, board: Path, actions: list[PcbAction], previews: Path | None = None) -> dict:
    if len(actions) != 1:
        return {'simulation': None, 'plan_errors': ['undo must be the only command of a plan']}
    target, reason = find_undo_target(state.get('history') or [], actions[0].text)
    if target is None:
        return {'simulation': None, 'plan_errors': [reason]}
    problems = undo_problems(board, target)
    if problems:
        return {'simulation': None, 'plan_errors': problems}
    with TemporaryDirectory(prefix='kicad-simulation-') as temp:
        copy = Path(temp) / 'project'
        copy_project(board.parent, copy)
        result = restore_pcb(copy / board.name, target, state['cli'], make_backup=False)
        if not result['applied']:
            return {'simulation': None, 'plan_errors': result.get('errors') or [result['error']]}
        preview = board_preview(state['cli'], board, copy / board.name, previews,
                                approval_token(state['file_digest'], state['actions']))
    return {'undo_target': target, 'plan_errors': [],
            'simulation': {key: result[key] for key in ('changes', 'drc_before', 'drc_after', 'new_violations')}
                          | {'preview': preview}}


def make_simulate(previews: Path | None):
    def simulate(state: PcbState) -> dict:
        """Run the plan on a throwaway copy of the project so the user reviews results KiCad has checked."""
        board = Path(state['board'])
        if folder_size(board.parent) > MAX_SIMULATION_BYTES:
            return {'simulation': None, 'plan_error': 'The project folder is too large to simulate on a copy.'}
        actions = [PcbAction(**action) for action in state['actions']]
        if any(action.kind == 'undo_last' for action in actions):
            return simulate_undo(state, board, actions, previews)
        with TemporaryDirectory(prefix='kicad-simulation-') as temp:
            copy = Path(temp) / 'project'
            copy_project(board.parent, copy)
            result = execute_pcb(copy / board.name, actions, state['cli'], make_backup=False)
            if not result['applied']:
                return {'simulation': None, 'plan_errors': result.get('errors') or [result['error']]}
            preview = board_preview(state['cli'], board, copy / board.name, previews,
                                    approval_token(state['file_digest'], state['actions']))
        return {'simulation': {key: result[key] for key in ('changes', 'drc_before', 'drc_after', 'new_violations')}
                              | {'preview': preview},
                'plan_errors': []}
    return simulate


def after_simulate(state: PcbState) -> str:
    if state.get('plan_error'):
        return 'plan_failed'
    if not state['plan_errors']:
        return 'review'
    return 'plan' if state.get('request') and state['attempts'] < MAX_PLAN_ATTEMPTS else 'plan_failed'


def review(state: PcbState) -> dict:
    # The graph stops here until a person answers; nothing has been written yet.
    simulation = state['simulation']
    decision = interrupt({
        'domain': 'pcb',
        'schematic': state['board'],
        'request': state.get('request', ''),
        'undo': bool(state.get('undo_target')),
        'summary': state['summary'],
        'actions': state['actions'],
        'proposal_id': approval_token(state['file_digest'], state['actions']),
        'changes': simulation['changes'],
        'drc_before': simulation['drc_before'],
        'drc_after': simulation['drc_after'],
        'new_violations': simulation['new_violations'],
        'preview': simulation.get('preview'),
        'editor': state['editor'],
        'editor_risk': state['editor']['status'] != EDITOR_CLOSED,
    })
    return {'decision': decision}


def apply(state: PcbState) -> dict:
    board = Path(state['board'])
    if digest(board) != state['file_digest']:
        return {'outcome': {'status': 'refused',
                            'reason': 'The file changed after the proposal was made; run the workflow again.'}}
    if state['editor']['status'] != EDITOR_CLOSED and not state['decision'].get('accept_editor_risk'):
        return {'outcome': {'status': 'refused',
                            'reason': 'An editor may have this project open and the risk was not accepted.'}}
    if state.get('undo_target'):
        result = restore_pcb(board, state['undo_target'], state['cli'], make_backup=True)
        if result.get('errors'):
            return {'outcome': {'status': 'refused', 'reason': ' '.join(result['errors'])}}
        return {'outcome': {'status': 'undone' if result['applied'] else 'rolled_back', **result}}
    result = execute_pcb(board, [PcbAction(**action) for action in state['actions']], state['cli'], make_backup=True)
    return {'outcome': {'status': 'applied' if result['applied'] else 'rolled_back', **result}}


def declined(state: PcbState) -> dict:
    return {'outcome': {'status': 'declined', 'detail': 'The proposal was not validated; no file was written.'}}


def needs_clarification(state: PcbState) -> dict:
    return {'outcome': {'status': 'needs_clarification', 'question': state['clarification']}}


def plan_failed(state: PcbState) -> dict:
    return {'outcome': {'status': 'plan_failed',
                        'reason': (state.get('plan_error') or '; '.join(state.get('plan_errors', []))
                                   or 'The model proposed no command.'),
                        'detail': 'No file was written.'}}


TERMINAL_NODES = (apply, declined, needs_clarification, plan_failed)


def build_pcb_graph(checkpointer=None, previews: Path | None = None):
    graph = StateGraph(PcbState)
    simulate = make_simulate(previews)
    for node in (read, plan, review, *TERMINAL_NODES):
        graph.add_node(node.__name__, node)
    graph.add_node('simulate', simulate)
    graph.add_edge(START, 'read')
    graph.add_edge('read', 'plan')
    graph.add_conditional_edges('plan', after_plan, ['plan', 'simulate', 'needs_clarification', 'plan_failed'])
    graph.add_conditional_edges('simulate', after_simulate, ['review', 'plan', 'plan_failed'])
    graph.add_conditional_edges(
        'review', lambda state: 'apply' if state['decision'].get('approved') is True else 'declined',
        ['apply', 'declined'])
    for node in TERMINAL_NODES:
        graph.add_edge(node.__name__, END)
    return graph.compile(checkpointer=checkpointer or InMemorySaver())
