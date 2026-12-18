import argparse
import asyncio
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from copilot import CopilotClient, RuntimeConnection
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict


class ProbeResult(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

    component_count: int


async def probe(token: str, model: str | None) -> ProbeResult:
    with TemporaryDirectory(prefix='kicad-copilot-probe-') as working_directory:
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
                return await session.send_and_wait_typed(
                    'This is a fictional inventory containing components R1 and C1. '
                    'Return the number of components as component_count.',
                    ProbeResult,
                    timeout=45,
                )


def load_token() -> str | None:
    env_path = Path(__file__).with_name('.env')
    token = (dotenv_values(env_path, interpolate=False).get('COPILOT_GITHUB_TOKEN') or '').strip()
    return None if not token or token == 'token' else token


def main() -> int:
    parser = argparse.ArgumentParser(description='Test structured Copilot output without project data.')
    parser.add_argument('--model', help='Optional Copilot model override')
    args = parser.parse_args()
    token = load_token()
    if not token:
        print('Set COPILOT_GITHUB_TOKEN in .env before running this probe.', file=sys.stderr)
        return 2

    try:
        result = asyncio.run(probe(token, args.model))
    except Exception as error:
        print(f'Copilot probe failed ({type(error).__name__}). Check token access and model availability.',
              file=sys.stderr)
        return 1
    if result.component_count != 2:
        print('Copilot probe returned an unexpected component count.', file=sys.stderr)
        return 1
    print(result.model_dump_json())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())