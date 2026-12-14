from __future__ import annotations

import hashlib
import json
import sys
import urllib.request
from pathlib import Path


def main() -> None:
    manifest_path = Path(__file__).with_name('manifest.json')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    repo_id = manifest['repo_id']
    revision = manifest['revision']
    destination = Path(sys.argv[1] if len(sys.argv) > 1 else '/opt/models/multilingual-e5-small')
    for relative, expected_sha256 in manifest['files'].items():
        url = f'https://huggingface.co/{repo_id}/resolve/{revision}/{relative}'
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=120) as response, target.open('wb') as output:
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
                output.write(chunk)
        actual = digest.hexdigest()
        if actual != expected_sha256:
            target.unlink(missing_ok=True)
            raise RuntimeError(f'SHA-256 mismatch for {relative}: expected {expected_sha256}, got {actual}')


if __name__ == '__main__':
    main()
