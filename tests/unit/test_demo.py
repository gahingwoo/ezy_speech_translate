"""The demo edition (app/core/edition.py, app/demo): its script in every
language a listener can choose, line for line; translations looked up and
nothing else; the console taking only the script; and none of it in
EzySpeech itself. The edition is read once, at import, so what runs as the
demo runs in a process of its own."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app import demo
from app.core import edition

ROOT = Path(__file__).resolve().parents[2]


def run(code, demo_edition=True):
    env = {**os.environ, 'PYTHONPATH': str(ROOT)}
    env.pop('EZY_EDITION', None)
    if demo_edition:
        env['EZY_EDITION'] = 'demo'
    r = subprocess.run([sys.executable, '-c', code], env=env, cwd=ROOT,
                       capture_output=True, text=True, timeout=120)
    r.said = [line[2:] for line in r.stdout.splitlines() if line.startswith('@ ')]
    return r


def test_the_script_is_written_in_every_language_a_listener_can_choose():
    page = (ROOT / 'app/templates/user.html').read_text(encoding='utf-8')
    select = re.search(r'<select id="targetLang".*?</select>', page, re.S).group(0)
    choices = set(re.findall(r'value="([^"]+)"', select))
    assert choices and choices <= set(demo.languages())


def test_every_language_has_every_line_and_no_line_is_english_left_over():
    english = demo.lines()
    assert len(english) >= 20
    for lang, lines in demo.script()[1:]:
        assert len(lines) == len(english), lang
        same = [i + 1 for i, (a, b) in enumerate(zip(english, lines)) if a == b]
        assert not same, f'{lang}.txt lines {same} are the English'


def test_a_line_is_looked_up_and_anything_else_is_not():
    first = demo.lines()[0]
    assert demo.translation(first, 'zh') == demo.script()[-2][1][0]   # zh, before zh-tw
    assert demo.translation(first, 'zh-CN') == demo.translation(first, 'zh')
    assert demo.translation(first, 'en') == first
    assert demo.translation('  ' + first.replace(' ', '  ') + ' ', 'ko')    # spacing aside
    assert demo.translation('Something else entirely', 'zh') is None
    assert demo.translation(first, 'xx') is None


def test_several_lines_one_a_row_as_a_transcript_asks():
    a, b = demo.lines()[:2]
    assert demo.translation(a + '\n' + b, 'fr').split('\n') == [demo.translation(a, 'fr'),
                                                               demo.translation(b, 'fr')]
    assert demo.translation(a + '\nnot in the script', 'fr') is None


def test_the_console_may_say_a_line_or_the_start_of_one():
    line = demo.lines()[2]
    assert demo.accepts(line, True)
    assert demo.accepts(' '.join(line.split()[:4]), False)
    assert not demo.accepts(' '.join(line.split()[:4]), True)      # not as a whole line
    assert not demo.accepts('Anything I like', False)
    assert not demo.accepts('', False)
    # whole words only: a half-line is never cut inside a word
    assert not demo.accepts(line.split()[0] + ' ' + line.split()[1][:2], False)


def test_the_repository_is_ezyspeech_not_the_demo():
    # EDITION is written into the demo's package only (ops/make-release.sh).
    assert not (ROOT / 'EDITION').exists()
    assert edition.edition_from(ROOT, {}) == 'full'


def test_the_package_file_makes_the_demo_and_nothing_undoes_it(tmp_path):
    assert edition.edition_from(tmp_path, {}) == 'full'
    assert edition.edition_from(tmp_path, {'EZY_EDITION': 'demo'}) == 'demo'
    (tmp_path / 'EDITION').write_text('demo\n')
    assert edition.edition_from(tmp_path, {}) == 'demo'
    assert edition.edition_from(tmp_path, {'EZY_EDITION': 'full'}) == 'demo'


def test_the_demo_translates_only_by_its_script_whatever_the_settings_say():
    r = run("""
from app.services.translation.backends import build_backends
from app.services.translation import get_translation_service
from app import demo
names = [b.name for b in build_backends(None, lambda k, d=None: 'google_web,deepl')]
print('@', names)
s = get_translation_service()
ok, text, _ = s.translate(demo.lines()[3], 'ja', glossary=[
    {'source_term': 'God', 'translation': 'X', 'case_sensitive': False}])
print('@', ok, text == demo.translation(demo.lines()[3], 'ja'))
ok, text, _ = s.translate('A line of my own', 'ja')
print('@', ok)
""")
    assert r.returncode == 0, r.stderr
    assert r.said == ["['demo']", 'True True', 'False']


def test_the_console_says_only_the_script_and_changes_nothing_else():
    r = run("""
from app.user import core
from app.user import sockets
from app import demo
sockets.is_admin = lambda sid: True       # a signed-in console, for this test
admin = core.socketio.test_client(core.app, query_string='type=admin&client_id=demo-admin&room=main')
listener = core.socketio.test_client(core.app, query_string='client_id=demo-listener&room=main')
admin.get_received(); listener.get_received()
def said(event, data):
    admin.emit(event, data)
    refused = [m for m in admin.get_received() if m['name'] == 'error']
    heard = [m['name'] for m in listener.get_received()]
    return 'refused' if refused else ('heard' if heard else 'nothing')
line = demo.lines()[0]
print('@', said('new_transcription', {'text': 'A line of my own', 'is_final': True}))
print('@', said('new_transcription', {'text': line, 'is_final': True}))
print('@', said('new_transcription', {'text': ' '.join(line.split()[:3]), 'is_final': False}))
print('@', said('new_transcription', {'text': line[:6], 'is_final': False}))
print('@', said('correct_translation', {'id': 0, 'corrected_text': 'Changed'}))
print('@', said('import_transcription', {'original': 'x', 'corrected': 'x'}))
print('@', said('send_announcement', {'text': 'Anything at all', 'duration': 0}))
print('@', said('delete_items', {'ids': [1]}))
""")
    assert r.returncode == 0, r.stderr
    assert r.said == ['refused', 'heard', 'heard', 'refused',
                      'refused', 'refused', 'refused', 'refused']


def test_the_demo_stores_nothing_of_its_own_over_http_and_always_asks_to_sign_in():
    r = run("""
from app.user import core
from app.user import routes_pages, routes_translate, routes_admin, sockets, transcripts
core.get_config = lambda *keys, default=None: False if keys == ('authentication', 'enabled') else default
print('@', core.auth_enabled())
c = core.app.test_client()
for method, path in [('POST', '/api/config/raw'), ('POST', '/api/config/fields'),
                     ('POST', '/api/rooms'), ('DELETE', '/api/rooms/main'),
                     ('POST', '/api/glossary'), ('PUT', '/api/glossary/1'),
                     ('DELETE', '/api/glossary/1'),
                     ('DELETE', '/api/transcripts/main/2026-12-20')]:
    res = c.open(path, method=method, json={})
    print('@', res.status_code, (res.get_json() or {}).get('code'))
print('@', c.get('/api/rooms').status_code)
""")
    assert r.returncode == 0, r.stderr
    assert r.said[0] == 'True'
    assert r.said[1:9] == ['403 demo_only'] * 8
    assert r.said[9] == '200'


def test_ezyspeech_itself_still_uses_the_providers_it_is_given():
    r = run("""
from app.services.translation.backends import build_backends
print('@', [b.name for b in build_backends(None, lambda k, d=None: 'echo')])
""", demo_edition=False)
    assert r.returncode == 0, r.stderr
    assert r.said == ["['echo']"]


def _init_module():
    import importlib.util
    path = Path(__file__).resolve().parents[2] / 'docker' / 'init.py'
    spec = importlib.util.spec_from_file_location('ezy_init_for_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_demo_signs_in_as_admin_admin_and_ezyspeech_makes_a_strong_one(tmp_path, monkeypatch):
    init = _init_module()
    monkeypatch.delenv('EZY_ADMIN_PASSWORD', raising=False)
    monkeypatch.setattr(init, 'SECRETS', tmp_path / 'secrets.key')
    monkeypatch.setattr(init, 'APP', tmp_path)          # no EDITION file: EzySpeech
    monkeypatch.delenv('EZY_EDITION', raising=False)
    made = init.ensure_secrets()
    assert made != 'admin' and len(made) >= 16
    with pytest.raises(SystemExit):
        init.ensure_secrets(new_password='admin')

    (tmp_path / 'EDITION').write_text('demo\n')
    (tmp_path / 'secrets.key').unlink()
    assert init.ensure_secrets() == 'admin'
    assert init.ensure_secrets(new_password='abc') == 'abc'   # any length in the demo


PAGES = """
from app.user import core
from app.user import routes_pages, routes_translate, routes_admin, sockets, transcripts
c = core.app.test_client()
for path in ('/', '/projection'):
    body = c.get(path).get_data(as_text=True)
    print('@', path, 'mabc-mark' in body, 'mabc.org.nz' in body, 'apple-touch-icon' in body)
print('@', 'icons' in c.get('/manifest.webmanifest').get_json())
"""


def test_the_demo_shows_no_church_mark_and_ezyspeech_still_does():
    demo_run, full_run = run(PAGES), run(PAGES, demo_edition=False)
    assert demo_run.returncode == 0, demo_run.stderr
    assert full_run.returncode == 0, full_run.stderr
    assert demo_run.said == ['/ False False False', '/projection False False False', 'False']
    assert full_run.said == ['/ True True True', '/projection True False False', 'True']


def test_the_demo_listener_page_links_to_its_console():
    code = """
from app.user import core
from app.user import routes_pages, routes_translate, routes_admin, sockets, transcripts
S = {('admin_server', 'port'): 2916, ('admin_server', 'use_https'): False}
get = lambda *keys, default=None: S.get(keys, default)
core.get_config = routes_pages.get_config = get
c = core.app.test_client()
def page(): return c.get('/', headers={'Host': 'demo.example:1915'}).get_data(as_text=True)
print('@', 'href="http://demo.example:2916/login"' in page())
S[('admin_server', 'external_url')] = 'https://console.example/'
print('@', 'href="https://console.example/login"' in page())
S[('admin_server', 'external_url')] = 'javascript:alert(1)'
print('@', 'javascript:alert' in page())
"""
    r = run(code)
    assert r.returncode == 0, r.stderr
    assert r.said == ['True', 'True', 'False']
    full = run(code, demo_edition=False)
    assert full.returncode == 0, full.stderr
    assert full.said == ['False', 'False', 'False']


def test_the_sign_in_page_shows_only_the_demos_own_password():
    code = """
from secure_loader import client_hash, make_verifier
import app.core.config as config
real = config.get_config
config.get_config = lambda *keys, default=None: (
    make_verifier(client_hash(%r)) if keys == ('authentication', 'admin_password_hash')
    else 'admin' if keys == ('authentication', 'admin_username') else real(*keys, default=default))
from app.admin import server
print('@', server.DEMO_SIGN_IN, flush=True)
print('@', 'demo-sign-in' in server.app.test_client().get('/login').get_data(as_text=True), flush=True)
import os; os._exit(0)
"""
    own = run(code % 'admin')
    assert own.said == ["{'username': 'admin', 'password': 'admin'}", 'True'], own.stderr
    assert run(code % 'another').said == ['None', 'False']
    assert run(code % 'admin', demo_edition=False).said == ['None', 'False']
