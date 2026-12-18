import hashlib
from pathlib import Path
import re
import tempfile

MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_ID = re.compile(r'[0-9a-f]{64}')
EXTENSIONS = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}


class ImageError(ValueError):
    pass


def sniff(data: bytes) -> str:
    """The media type from the file's own signature; the type a client declares is never trusted."""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    raise ImageError('Only PNG, JPEG or WebP images are accepted')


class ImageStore:
    """Photos kept in one server-owned folder, named by their SHA-256; clients only ever hold the hash."""

    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder.resolve(strict=True)

    def save(self, data: bytes) -> tuple[str, str]:
        if not data:
            raise ImageError('The image is empty')
        if len(data) > MAX_IMAGE_BYTES:
            raise ImageError(f'The image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB')
        media_type = sniff(data)
        image_id = hashlib.sha256(data).hexdigest()
        target = self.folder / f'{image_id}.{EXTENSIONS[media_type]}'
        if not target.exists():
            with tempfile.NamedTemporaryFile(dir=self.folder, suffix='.tmp', delete=False) as handle:
                handle.write(data)
            Path(handle.name).replace(target)
        return image_id, media_type

    def find(self, image_id: str) -> Path | None:
        if not IMAGE_ID.fullmatch(image_id):
            return None
        for extension in EXTENSIONS.values():
            path = self.folder / f'{image_id}.{extension}'
            if path.is_file():
                return path
        return None

    def load(self, image_id: str) -> tuple[bytes, str] | None:
        path = self.find(image_id)
        if path is None:
            return None
        data = path.read_bytes()
        return data, sniff(data)
