import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import threading
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

import kicad_agent
from image_store import EXTENSIONS, MAX_IMAGE_BYTES, ImageError, ImageStore, sniff
from kicad_planner import describe_action
from kicad_workflow import build_graph
from part_libraries import clean_name
from part_parse import drafts_from_upload, footprint_svg
from part_store import MAX_PART_BYTES, PART_ID, PartError, PartStore
from pcb_actions import PcbAction
from pcb_planner import SYNC_REQUEST, describe_pcb_action
from pcb_workflow import build_pcb_graph
from schematic_actions import Action
from schematic_revert import undo_problems, undo_target

LIST_LIMIT = 50
HISTORY_LIMIT = 20
LOOPBACK_HOSTS = ['127.0.0.1', 'localhost']
PHOTO_REQUEST = 'Reproduce in this schematic the circuit read from the photo.'
PREVIEW_NAME = re.compile(r'[0-9a-f]{16}-(?:before|after)-[1-4]\.svg')
DOCUMENT_SUFFIXES = ('.kicad_sch', '.kicad_pcb')
WEB_DIR = Path(__file__).with_name('web')
PAGES = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/app.css': ('app.css', 'text/css; charset=utf-8'),
}
SECURITY_HEADERS = {
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'no-referrer',
    'Cache-Control': 'no-store',
}


class RunRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    schematic: str = Field(min_length=1, max_length=500)
    request: str = Field(default='', max_length=2000)
    analyze: bool = False
    undo_run_id: str = Field(default='', pattern=r'^[0-9a-f]{32}$|^$', max_length=32)
    image_id: str = Field(default='', pattern=r'^[0-9a-f]{64}$|^$', max_length=64)
    image_only: bool = False
    reread: bool = False
    part_ids: list[str] = Field(default_factory=list, max_length=16)


class Decision(BaseModel):
    model_config = ConfigDict(extra='forbid')

    approved: bool
    proposal_id: str = Field(min_length=8, max_length=64)
    accept_editor_risk: bool = False


class RunError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


class RunService:
    """Runs the LangGraph workflow in background threads; progress lives in a SQLite checkpointer."""

    def __init__(self, database: Path, cli: str, roots: list[Path], model: str | None = None, workers: int = 2,
                 images: Path | None = None, parts: Path | None = None):
        if not roots:
            raise ValueError('At least one allowed root folder is required')
        self.cli, self.model = cli, model
        self.images = ImageStore(images or database.with_name(database.name + '-images'))
        self.parts = PartStore(parts or database.with_name(database.name + '-parts'))
        self.roots = [root.resolve(strict=True) for root in roots]
        self.checkpoints = sqlite3.connect(database, check_same_thread=False, timeout=30)
        self.checkpoints.execute('PRAGMA journal_mode=WAL')
        saver = SqliteSaver(self.checkpoints)
        self.previews = database.with_name(database.name + '-previews')
        self.graph = build_graph(saver, self.previews)
        self.pcb_graph = build_pcb_graph(saver, self.previews)
        self.runs = sqlite3.connect(database, check_same_thread=False, timeout=30)
        self.runs.execute('CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, '
                          'schematic TEXT NOT NULL, request TEXT NOT NULL, error TEXT)')
        columns = {row[1] for row in self.runs.execute('PRAGMA table_info(runs)')}
        if 'exchange' not in columns:
            self.runs.execute('ALTER TABLE runs ADD COLUMN exchange TEXT')
        if 'image_id' not in columns:
            self.runs.execute('ALTER TABLE runs ADD COLUMN image_id TEXT')
        self.runs.execute('CREATE TABLE IF NOT EXISTS image_readings (image_id TEXT PRIMARY KEY, reading TEXT NOT NULL)')
        self.runs.commit()
        self.lock = threading.RLock()
        self.active: dict[str, Future] = {}
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='kicad-run')

    def close(self) -> None:
        self.pool.shutdown(wait=True)
        self.runs.close()
        self.checkpoints.close()

    def resolve_schematic(self, value: str) -> Path:
        try:
            path = Path(value).resolve(strict=True)
        except (OSError, ValueError):
            raise RunError(400, 'The file does not exist')
        if not path.is_file() or path.suffix.lower() not in DOCUMENT_SUFFIXES:
            raise RunError(400, 'Expected a .kicad_sch or .kicad_pcb file')
        if not any(path.is_relative_to(root) for root in self.roots):
            raise RunError(403, 'The file is outside the folders this server may edit')
        return path

    def graph_for(self, document: str):
        return self.pcb_graph if document.lower().endswith('.kicad_pcb') else self.graph

    def _config(self, run_id: str) -> dict:
        return {'configurable': {'thread_id': run_id}}

    def _record(self, run_id: str, schematic: str | None = None, request: str = '', error: str | None = None,
                image_id: str = '') -> None:
        with self.lock:
            if schematic is not None:
                self.runs.execute('INSERT INTO runs (run_id, created_at, schematic, request, image_id) '
                                  'VALUES (?, ?, ?, ?, ?)',
                                  (run_id, datetime.now(timezone.utc).isoformat(timespec='seconds'), schematic,
                                   request, image_id or None))
            if error is not None:
                self.runs.execute('UPDATE runs SET error = ? WHERE run_id = ?', (error, run_id))
            self.runs.commit()

    def _submit(self, run_id: str, payload) -> None:
        future = self.pool.submit(self._invoke, run_id, payload)
        self.active[run_id] = future

    def _invoke(self, run_id: str, payload) -> None:
        try:
            self.graph_for(self._row(run_id)[0]).invoke(payload, self._config(run_id))
            self._cache_reading(run_id)
            self._remember(run_id)
        except Exception as error:
            self._record(run_id, error=f'{type(error).__name__}: {str(error)[:400]}')
        finally:
            with self.lock:
                self.active.pop(run_id, None)

    def _cache_reading(self, run_id: str) -> None:
        """A photo is read once: asking to analyze, then to reproduce it, reuses the same reading."""
        image_id = self._row(run_id)[4]
        if not image_id:
            return
        values = self.graph.get_state(self._config(run_id)).values
        if values and values.get('reading'):
            with self.lock:
                self.runs.execute('INSERT OR REPLACE INTO image_readings (image_id, reading) VALUES (?, ?)',
                                  (image_id, json.dumps(values['reading'])))
                self.runs.commit()

    def cached_reading(self, image_id: str) -> dict | None:
        with self.lock:
            row = self.runs.execute('SELECT reading FROM image_readings WHERE image_id = ?', (image_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def add_image(self, data: bytes) -> dict:
        try:
            image_id, media_type = self.images.save(data)
        except ImageError as error:
            raise RunError(400, str(error))
        return {'image_id': image_id, 'media_type': media_type, 'bytes': len(data)}

    def add_part(self, data: bytes, filename: str) -> list[dict]:
        """Store the footprints, symbols and 3D models found in an uploaded file (an archive gives several)."""
        try:
            drafts = drafts_from_upload(data, filename, self.cli)
            found = []
            for draft in drafts:
                part_id = self.parts.save(draft.data, draft.kind, draft.name, **draft.meta)
                found.append({'part_id': part_id, 'kind': draft.kind, 'name': draft.name,
                              'summary': draft.meta.get('summary', '')})
        except (PartError, subprocess.TimeoutExpired, OSError) as error:
            raise RunError(400, str(error) if isinstance(error, PartError) else 'KiCad could not check the file')
        return found

    def part_preview(self, part_id: str) -> bytes:
        if not self.parts.exists(part_id):
            raise RunError(404, 'Unknown part')
        data, meta = self.parts.load(part_id)
        if meta['kind'] != 'footprint':
            raise RunError(404, 'Only footprints have a drawing')
        svg = footprint_svg(self.cli, data.decode('utf-8'), clean_name(meta['name']))
        if svg is None:
            raise RunError(404, 'KiCad cannot draw this footprint')
        return svg

    def _remember(self, run_id: str) -> None:
        """Keep a compact record of a finished exchange; it feeds the model's memory and the undo checks."""
        snapshot = self.graph_for(self._row(run_id)[0]).get_state(self._config(run_id))
        values = snapshot.values
        if not values or snapshot.next or 'outcome' not in values:
            return
        outcome = values['outcome']
        describe = ((lambda action: describe_pcb_action(PcbAction(**action))) if 'board' in values
                    else (lambda action: describe_action(Action(**action))))
        exchange = {
            'request': values.get('request', ''), 'summary': values.get('summary', ''),
            'outcome_status': outcome['status'],
            'commands': [describe(action) for action in values.get('actions', [])],
            'changes': outcome.get('changes') or [], 'question': outcome.get('question', ''),
            'reason': outcome.get('reason') or outcome.get('error') or '', 'backup': outcome.get('backup'),
            'before_sha256': outcome.get('before_sha256'), 'after_sha256': outcome.get('after_sha256'),
            'files': outcome.get('files'),
            'undone_run_id': outcome.get('undone_run_id'), 'image': bool(self._row(run_id)[4]),
            'reading_summary': (values.get('reading') or {}).get('summary', ''),
        }
        with self.lock:
            self.runs.execute('UPDATE runs SET exchange = ? WHERE run_id = ?', (json.dumps(exchange), run_id))
            self.runs.commit()

    def history_for(self, schematic: str) -> list[dict]:
        with self.lock:
            rows = self.runs.execute(
                'SELECT run_id, exchange FROM runs WHERE schematic = ? AND exchange IS NOT NULL '
                'ORDER BY created_at DESC, rowid DESC LIMIT ?', (schematic, HISTORY_LIMIT)).fetchall()
        return [{'run_id': run_id, **json.loads(exchange)} for run_id, exchange in reversed(rows)]

    def undo_status(self, run_id: str, schematic: str) -> dict:
        history = self.history_for(schematic)
        if any(item.get('undone_run_id') == run_id for item in history):
            return {'available': False, 'reason': 'This modification was already undone.'}
        target, reason = undo_target(history, run_id)
        if target is None:
            return {'available': False, 'reason': reason}
        problems = undo_problems(Path(schematic), target)
        return {'available': not problems, 'reason': ' '.join(problems)}

    def start(self, body: RunRequest) -> str:
        schematic = self.resolve_schematic(body.schematic)
        history = self.history_for(str(schematic))
        if body.undo_run_id and not any(item['run_id'] == body.undo_run_id for item in history):
            raise RunError(404, 'That modification is not in the history of this schematic')
        image_path = ''
        is_pcb = schematic.suffix.lower() == '.kicad_pcb'
        if is_pcb and (body.image_id or body.image_only or body.analyze):
            raise RunError(400, 'Photos and Copilot analysis are only available for schematics')
        if body.image_id:
            found = self.images.find(body.image_id)
            if found is None:
                raise RunError(404, 'Unknown image; upload it again')
            if body.undo_run_id:
                raise RunError(400, 'An undo cannot carry a photo')
            image_path = str(found)
        elif body.image_only:
            raise RunError(400, 'Analyzing a photo needs a photo')
        request = body.request.strip()
        if body.part_ids:
            if is_pcb:
                raise RunError(400, 'Importing footprints, 3D models and symbols is only available for schematics')
            if body.undo_run_id:
                raise RunError(400, 'An undo cannot carry imported files')
            if not request:
                raise RunError(400, 'Say what to do with the imported files')
            for part_id in body.part_ids:
                if not PART_ID.fullmatch(part_id) or not self.parts.exists(part_id):
                    raise RunError(404, 'Unknown imported file; import it again')
        if body.image_id and not body.image_only and not request:
            request = PHOTO_REQUEST
        if is_pcb and not request and not body.undo_run_id:
            request = SYNC_REQUEST
        run_id = uuid4().hex
        self._record(run_id, schematic=str(schematic), request=request, image_id=body.image_id)
        if is_pcb:
            initial = {'board': str(schematic), 'cli': self.cli, 'socket': None, 'model': self.model,
                       'request': request, 'history': history, 'undo_run_id': body.undo_run_id}
        else:
            initial = {'schematic': str(schematic), 'cli': self.cli, 'socket': None, 'analyze': body.analyze,
                       'question': kicad_agent.DEFAULT_QUESTION, 'model': self.model, 'request': request,
                       'history': history, 'undo_run_id': body.undo_run_id,
                       'image_path': image_path, 'image_only': body.image_only,
                       'parts_dir': str(self.parts.folder), 'part_ids': list(dict.fromkeys(body.part_ids))}
        if image_path and not body.reread:
            initial['reading'] = self.cached_reading(body.image_id)
        with self.lock:
            self._submit(run_id, initial)
        return run_id

    def _row(self, run_id: str) -> tuple:
        with self.lock:
            rows = self.runs.execute('SELECT schematic, request, error, created_at, image_id FROM runs '
                                     'WHERE run_id = ?', (run_id,)).fetchall()
        if not rows:
            raise RunError(404, 'Unknown run')
        return rows[0]

    def view(self, run_id: str, with_undo: bool = True) -> dict:
        schematic, request, error, created_at, image_id = self._row(run_id)
        view = {'run_id': run_id, 'created_at': created_at, 'schematic': schematic, 'request': request}
        if image_id:
            view['image_id'] = image_id
        with self.lock:
            running = run_id in self.active
        if running:
            return {**view, 'status': 'running'}
        if error:
            return {**view, 'status': 'failed', 'error': error}
        snapshot = self.graph_for(schematic).get_state(self._config(run_id))
        for task in snapshot.tasks:
            for interrupt in task.interrupts:
                return {**view, 'status': 'awaiting_validation', 'review': interrupt.value}
        if snapshot.values and not snapshot.next and 'outcome' in snapshot.values:
            outcome = snapshot.values['outcome']
            view = {**view, 'status': 'finished', 'outcome': outcome}
            if with_undo and outcome['status'] == 'applied':
                view['undo'] = self.undo_status(run_id, schematic)
            return view
        return {**view, 'status': 'stalled', 'error': 'The run was interrupted before it finished (server restart?)'}

    def decide(self, run_id: str, body: Decision) -> dict:
        with self.lock:
            current = self.view(run_id)
            if current['status'] != 'awaiting_validation':
                raise RunError(409, f"This run is {current['status']}, not awaiting validation")
            if not secrets.compare_digest(current['review']['proposal_id'], body.proposal_id):
                raise RunError(409, 'The proposal changed; reload the run and review it again')
            self._submit(run_id, Command(resume={'approved': body.approved,
                                                 'accept_editor_risk': body.accept_editor_risk}))
        return {'run_id': run_id, 'status': 'running'}

    def list_runs(self) -> list[dict]:
        with self.lock:
            ids = [row[0] for row in self.runs.execute(
                'SELECT run_id FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?', (LIST_LIMIT,))]
        return [{key: value for key, value in self.view(run_id, with_undo=False).items()
                 if key not in ('review', 'outcome')} for run_id in ids]


def static_page(path: Path, media_type: str):
    def page() -> FileResponse:
        return FileResponse(path, media_type=media_type)

    return page


def create_app(service: RunService, allowed_hosts: list[str] | None = None) -> FastAPI:
    missing = [name for name, _ in PAGES.values() if not (WEB_DIR / name).is_file()]
    if missing:
        raise FileNotFoundError(f'Web interface files missing from {WEB_DIR}: {", ".join(missing)}')
    app = FastAPI(title='KiCad agent', docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts or LOOPBACK_HOSTS)

    @app.middleware('http')
    async def security_headers(request, call_next):
        # No token: a page from another site must not be able to drive this local server through the browser.
        origin = request.headers.get('origin')
        if origin is not None and origin != f'http://{request.headers.get("host", "")}':
            return JSONResponse({'detail': 'Cross-origin requests are refused'}, status_code=403)
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    for route, (name, media_type) in PAGES.items():
        app.add_api_route(route, static_page(WEB_DIR / name, media_type), methods=['GET'], include_in_schema=False)

    def guarded(call, *args):
        try:
            return call(*args)
        except RunError as error:
            raise HTTPException(error.status, error.detail)

    @app.get('/health')
    def health() -> dict:
        return {'status': 'ok'}

    @app.post('/runs', status_code=202)
    def create_run(body: RunRequest) -> dict:
        return {'run_id': guarded(service.start, body), 'status': 'running'}

    @app.get('/runs')
    def list_runs() -> list[dict]:
        return service.list_runs()

    @app.get('/runs/{run_id}')
    def get_run(run_id: str) -> dict:
        return guarded(service.view, run_id)

    @app.post('/runs/{run_id}/decision', status_code=202)
    def decide(run_id: str, body: Decision) -> dict:
        return guarded(service.decide, run_id, body)

    @app.post('/images', status_code=201)
    async def upload_image(request: Request) -> dict:
        kind = request.headers.get('content-type', '').split(';')[0].strip().lower()
        if kind not in (*EXTENSIONS, 'application/octet-stream'):
            raise HTTPException(415, 'Send the image bytes with an image content type')
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_IMAGE_BYTES:
                raise HTTPException(413, f'The image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB')
            chunks.append(chunk)
        return guarded(service.add_image, b''.join(chunks))

    @app.post('/parts', status_code=201)
    async def upload_part(request: Request) -> dict:
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_PART_BYTES:
                raise HTTPException(413, f'The file is larger than {MAX_PART_BYTES // (1024 * 1024)} MB')
            chunks.append(chunk)
        # The name only suggests a library name; the kind always comes from the bytes themselves.
        return {'parts': guarded(service.add_part, b''.join(chunks), request.query_params.get('name', 'Part')[:120])}

    @app.get('/parts/{part_id}/preview')
    def part_preview(part_id: str) -> Response:
        if not PART_ID.fullmatch(part_id):
            raise HTTPException(404, 'Unknown part')
        return Response(guarded(service.part_preview, part_id), media_type='image/svg+xml')

    @app.get('/images/{image_id}')
    def get_image(image_id: str) -> FileResponse:
        path = service.images.find(image_id)
        if path is None:
            raise HTTPException(404, 'Unknown image')
        return FileResponse(path, media_type=sniff(path.read_bytes()))

    @app.get('/previews/{name}')
    def get_preview(name: str) -> FileResponse:
        if not PREVIEW_NAME.fullmatch(name) or not (service.previews / name).is_file():
            raise HTTPException(404, 'Unknown preview')
        return FileResponse(service.previews / name, media_type='image/svg+xml')

    return app


def main() -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description='Local API to plan, review and apply KiCad schematic edits.')
    parser.add_argument('--root', type=Path, action='append', required=True,
                        help='Folder the server may edit schematics in (repeatable)')
    parser.add_argument('--cli', default='kicad-cli', help='Path or command name for kicad-cli')
    parser.add_argument('--db', type=Path, default=Path('kicad-agent.sqlite'), help='SQLite file for run state')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--model', help='Optional Copilot model override')
    args = parser.parse_args()

    service = RunService(args.db, args.cli, args.root, args.model)
    print(f'Listening on http://127.0.0.1:{args.port} (loopback only); the web interface is at the same address')
    try:
        uvicorn.run(create_app(service), host='127.0.0.1', port=args.port, log_level='info')
    finally:
        service.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
