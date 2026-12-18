import argparse
import asyncio
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Literal
from xml.etree import ElementTree

from copilot import CopilotClient, RuntimeConnection
from pydantic import BaseModel, ConfigDict

from copilot_probe import load_token
from schematic_inventory import check_document, editor_status, read_schematic

DEFAULT_QUESTION = 'Review this schematic inventory and point out likely design issues.'


class Finding(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    severity: Literal['info', 'warning', 'error']
    references: list[str]
    observation: str


class Analysis(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    summary: str
    findings: list[Finding]


def erc_violations(report: dict) -> list[dict]:
    return [
        {
            'sheet': sheet.get('path', ''),
            'severity': violation['severity'],
            'type': violation['type'],
            'description': violation['description'],
            'items': [item['description'] for item in violation.get('items', [])],
        }
        for sheet in report['sheets'] for violation in sheet.get('violations', [])
    ]


def build_prompt(inventory: dict, question: str, violations: list[dict] | None = None) -> str:
    components = [
        f"{item['reference']}|{item['value']}|{item['footprint']}" for item in inventory['components']
    ]
    nets = {
        net['name']: [f"{node['reference']}.{node['pin']}" for node in net['connections']]
        for net in inventory['nets']
    }
    erc = '' if violations is None else (
        f'\n\nERC violations reported by KiCad for the saved file (authoritative; explain them, '
        f'do not contradict them):\n{json.dumps(violations)}'
    )
    return (
        'You analyze a KiCad schematic using only the data below, exported from the saved '
        'file. It cannot include unsaved editor changes. Do not invent components, nets or pins; '
        'every entry in "references" must be a component reference or net name from the inventory '
        'or a symbol reference cited by an ERC violation. '
        'If the data is insufficient, say so in the summary.\n\n'
        f'Question: {question}\n\n'
        f'Components (reference|value|footprint):\n{json.dumps(components)}\n\n'
        f'Nets (name: pins):\n{json.dumps(nets)}{erc}'
    )


def ungrounded_references(analysis: Analysis, inventory: dict,
                          violations: list[dict] | None = None) -> list[str]:
    known = {item['reference'] for item in inventory['components']}
    known |= {net['name'] for net in inventory['nets']}
    for violation in violations or []:
        for item in violation['items']:
            known |= set(re.findall(r'Symbol (\S+)', item))
    return sorted({
        reference for finding in analysis.findings for reference in finding.references
        if reference not in known
    })


async def analyze(token: str, prompt: str, model: str | None,
                  response_type: type[BaseModel] = Analysis, attachments: list | None = None) -> BaseModel:
    with TemporaryDirectory(prefix='kicad-agent-') as working_directory:
        async with CopilotClient(
            mode='empty', github={'token': token, 'use_logged_in_user': False},
            runtime=RuntimeConnection.for_default(base_directory=working_directory),
        ) as client:
            async with await client.create_session(
                model=model,
                working_directory=working_directory,
                enable_config_discovery=False,
                tools={'available_tools': []},
            ) as session:
                return await session.send_and_wait_typed(prompt, response_type, attachments=attachments, timeout=180)


def main() -> int:
    parser = argparse.ArgumentParser(description='Ask Copilot to review a saved KiCad schematic.')
    parser.add_argument('schematic', type=Path, help='Root schematic file')
    parser.add_argument('--question', default=DEFAULT_QUESTION)
    parser.add_argument('--cli', default='kicad-cli', help='Path or command name for kicad-cli')
    parser.add_argument('--model', help='Optional Copilot model override')
    parser.add_argument('--socket', help='Override the KiCad IPC socket URI')
    parser.add_argument('--with-erc', action='store_true', help='Also run ERC on the saved file and send its violations')
    parser.add_argument('--dry-run', action='store_true', help='Print what would be sent; send nothing')
    args = parser.parse_args()

    violations = None
    try:
        inventory = read_schematic(args.schematic, args.cli)
        if args.with_erc:
            violations = erc_violations(check_document(args.schematic, args.cli, 'erc')['report'])
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired,
            ElementTree.ParseError, KeyError) as error:
        print(f'KiCad read failed: {error}', file=sys.stderr)
        return 1
    prompt = build_prompt(inventory, args.question, violations)
    sent = {'components': len(inventory['components']), 'nets': len(inventory['nets']),
            'erc_violations': None if violations is None else len(violations),
            'prompt_characters': len(prompt)}
    if args.dry_run:
        print(json.dumps({'would_send': sent, 'prompt': prompt}, indent=2))
        return 0

    token = load_token()
    if not token:
        print('Set COPILOT_GITHUB_TOKEN in .env before running the agent.', file=sys.stderr)
        return 2
    try:
        analysis = asyncio.run(analyze(token, prompt, args.model))
    except Exception as error:
        print(f'Copilot analysis failed ({type(error).__name__}).', file=sys.stderr)
        return 1

    print(json.dumps({
        'provenance': {
            'source': inventory['source'],
            'includes_unsaved_changes': inventory['includes_unsaved_changes'],
            'schematic': inventory['schematic'],
            'editor': editor_status(args.schematic.resolve(), args.socket),
        },
        'sent_to_copilot': sent,
        'analysis': analysis.model_dump(),
        'ungrounded_references': ungrounded_references(analysis, inventory, violations),
    }, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
