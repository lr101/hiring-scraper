from __future__ import annotations

import io
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

EXTENSION_SOURCE = Path(__file__).resolve().parents[2] / 'extensions' / 'application-companion'
EXTENSION_ARCHIVE_NAME = 'radius-application-companion.zip'
EXTENSION_RUNTIME_FILES = (
    'manifest.json',
    'autofill.js',
    'radius-client.js',
    'popup.html',
    'popup.css',
    'popup.js',
    'icons/radius.svg',
    'icons/16.png',
    'icons/32.png',
    'icons/48.png',
    'icons/128.png',
)


def build_extension_archive_bytes(source: Path = EXTENSION_SOURCE) -> bytes:
    """Build the reproducible extension ZIP in memory from the allowlisted runtime files."""
    if not (source / 'manifest.json').is_file():
        raise FileNotFoundError(f'Missing extension manifest in {source}')
    entries = {f'extension/{name}': source / name for name in EXTENSION_RUNTIME_FILES}
    readme = source / 'README.md'
    if readme.is_file():
        entries['INSTALL.md'] = readme
    buf = io.BytesIO()
    with ZipFile(buf, 'w', compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, path in sorted(entries.items()):
            info = ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compresslevel=9)
    return buf.getvalue()
