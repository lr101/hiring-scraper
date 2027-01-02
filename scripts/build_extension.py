"""Build a reproducible Chrome companion install package from an explicit runtime allowlist."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hiring_scraper.app.companion_archive import (
    EXTENSION_ARCHIVE_NAME as ARCHIVE_NAME,
    EXTENSION_RUNTIME_FILES as RUNTIME_FILES,
    EXTENSION_SOURCE as SOURCE,
    build_extension_archive_bytes as build_archive_bytes,
)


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
