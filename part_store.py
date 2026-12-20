"""Footprints, 3D models and symbols kept in one server-owned folder, named by their SHA-256."""
import hashlib
import json
from pathlib import Path
import re
import tempfile

PART_ID = re.compile(r'[0-9a-f]{64}')
MAX_PART_BYTES = 20 * 1024 * 1024
KINDS = ('footprint', 'model', 'symbol')


class PartError(ValueError):
    pass


class PartStore:
    """A part is one footprint, one symbol or one 3D model; clients and plans only ever hold its hash."""

    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder.resolve(strict=True)

    def save(self, data: bytes, kind: str, name: str, **meta) -> str:
        if kind not in KINDS:
            raise PartError(f'unknown part kind {kind!r}')
        if not data:
            raise PartError('The file is empty')
        if len(data) > MAX_PART_BYTES:
            raise PartError(f'The file is larger than {MAX_PART_BYTES // (1024 * 1024)} MB')
        part_id = hashlib.sha256(data).hexdigest()
        self._write(self.folder / f'{part_id}.part', data, replace=False)
        self._write(self.folder / f'{part_id}.json', json.dumps({**meta, 'kind': kind, 'name': name}).encode(),
                    replace=True)
        return part_id

    def _write(self, target: Path, data: bytes, replace: bool) -> None:
        if target.exists() and not replace:
            return
        with tempfile.NamedTemporaryFile(dir=self.folder, suffix='.tmp', delete=False) as handle:
            handle.write(data)
        Path(handle.name).replace(target)

    def exists(self, part_id: str) -> bool:
        return bool(PART_ID.fullmatch(part_id)) and (self.folder / f'{part_id}.part').is_file() \
            and (self.folder / f'{part_id}.json').is_file()

    def meta(self, part_id: str) -> dict:
        if not self.exists(part_id):
            raise PartError('Unknown part; import it again')
        return json.loads((self.folder / f'{part_id}.json').read_text(encoding='utf-8'))

    def load(self, part_id: str) -> tuple[bytes, dict]:
        meta = self.meta(part_id)
        return (self.folder / f'{part_id}.part').read_bytes(), meta
