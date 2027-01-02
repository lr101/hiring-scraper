"""Build a reproducible Chrome companion install package from an explicit runtime allowlist."""
from __future__ import annotations

import argparse
import hashlib
import io
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'extensions' / 'application-companion'
ARCHIVE_NAME = 'radius-application-companion.zip'
RUNTIME_FILES = (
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


def build_archive_bytes(source: Path = SOURCE) -> bytes:
    """Build the reproducible extension ZIP in memory from the allowlisted files."""
    entries = {f'extension/{name}': source / name for name in RUNTIME_FILES}
    readme = source / 'README.md'
    if readme.is_file():
        entries['INSTALL.md'] = readme
    buffer = io.BytesIO()
    with ZipFile(buffer, 'w', compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, path in sorted(entries.items()):
            info = ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compresslevel=9)
    return buffer.getvalue()


def build(output: Path, source: Path = SOURCE) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    archive_path = output / ARCHIVE_NAME
    data = build_archive_bytes(source)
    archive_path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    archive_path.with_suffix('.zip.sha256').write_text(f'{digest}  {archive_path.name}\n', encoding='utf-8')
    return archive_path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'dist' / 'extension')
    print(build(parser.parse_args().output))
