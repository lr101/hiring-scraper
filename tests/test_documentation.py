import re
import subprocess
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]


def guides():
    for directory in (ROOT, ROOT / 'docs', ROOT / '.github', ROOT / 'tests/eval/public', ROOT / 'fixtures/demo-application'):
        yield from directory.glob('*.md')


class DocumentationTests(unittest.TestCase):
    def test_local_links_and_headings(self):
        for guide in guides():
            for link in re.findall(r'\]\(([^ )]+)\)', guide.read_text()):
                url = urlsplit(link)
                if url.scheme or url.netloc:
                    continue
                with self.subTest(guide=guide.name, link=link):
                    target = guide.parent / unquote(url.path) if url.path else guide
                    self.assertTrue(target.exists(), link)
                    if url.fragment and target.suffix == '.md':
                        headings = re.findall(r'^#+ (.+)$', target.read_text(), re.MULTILINE)
                        anchors = {re.sub(r'[^\w -]', '', title.lower()).replace(' ', '-') for title in headings}
                        self.assertIn(unquote(url.fragment), anchors)

    def test_shell_examples_and_repository_entry_points(self):
        for guide in guides():
            source = guide.read_text()
            self.assertEqual(len(re.findall(r'^\s*```', source, re.MULTILINE)) % 2, 0, guide)
            for block in re.findall(r'^```(?:bash|sh)\n(.*?)^```', source, re.MULTILINE | re.DOTALL):
                with self.subTest(guide=guide.name, command=block.splitlines()[0]):
                    result = subprocess.run(['bash', '-n'], input=block, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    for script in re.findall(r'\b(scripts/[\w./-]+\.(?:py|sh))\b', block):
                        self.assertTrue((ROOT / script).is_file(), script)
                    for module in re.findall(r'python -m (hiring_scraper\.[\w.]+)', block):
                        path = ROOT.joinpath(*module.split('.'))
                        self.assertTrue(path.with_suffix('.py').is_file() or (path / '__main__.py').is_file(), module)
