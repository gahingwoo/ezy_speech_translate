"""ops/ezyspeech putting a folder of code in place (install --source DIR)."""
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / 'ops' / 'ezyspeech'


@pytest.fixture(scope='module')
def ops():
    loader = importlib.machinery.SourceFileLoader('ezyspeech_tool', str(TOOL))
    spec = importlib.util.spec_from_loader('ezyspeech_tool', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_a_folder_keeps_its_scripture_and_leaves_its_own_state(ops, tmp_path):
    source = tmp_path / 'code'
    kept = ['VERSION', 'app/data/bible/web_index.json', 'app/data/default_glossary.json',
            'app/static/data/bible_books.json']
    left = ['data/transcripts.db', 'logs/user.log', 'exports/a.txt', '.env', '.git/HEAD',
            'venv/bin/python', 'app/__pycache__/x.pyc', 'app/node_modules/x.js']
    for name in kept + left:
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text('1.0.0')
    work = tmp_path / 'home' / 'releases' / '1.0.0.new'
    work.parent.mkdir(parents=True)
    ops._stage({'mode': 'docker', 'home': str(tmp_path / 'home')}, str(source), '1.0.0', work)
    assert sorted(str(p.relative_to(work)) for p in work.rglob('*') if p.is_file()) \
        == sorted(kept + ['.ready'])
