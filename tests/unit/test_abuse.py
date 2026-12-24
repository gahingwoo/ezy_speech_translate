"""What somebody who is not signed in can get at: guessing the password,
naming rooms, and the church's translation key."""
import pytest

from app.core.client_ip import client_ip
from app.user import core
from app.user import routes_admin, routes_pages, routes_translate  # noqa: F401  (the routes)

CF = '172.68.1.1'       # Cloudflare's
VISITOR = '8.8.4.4'


@pytest.mark.parametrize('peer, forwarded, expected', [
    (VISITOR, '', VISITOR),
    (VISITOR, '10.0.0.1', VISITOR),                     # not a proxy: what it says is not believed
    (CF, VISITOR, VISITOR),
    (CF, f'1.2.3.4, {VISITOR}', VISITOR),               # the left part came with the request
    ('127.0.0.1', f'1.2.3.4, {VISITOR}, {CF}', VISITOR),  # nginx behind Cloudflare
    ('127.0.0.1', '', '127.0.0.1'),
    ('::ffff:127.0.0.1', '2606:2800::5', '2606:2800::5'),
    (CF, 'nonsense', CF),
])
def test_whose_address_it_is(peer, forwarded, expected):
    environ = {'REMOTE_ADDR': peer, 'HTTP_X_FORWARDED_FOR': forwarded}
    assert client_ip(environ) == expected
    # and after ProxyFix has written the last hop over the peer
    environ.update({'werkzeug.proxy_fix.orig': {'REMOTE_ADDR': peer}, 'REMOTE_ADDR': '9.9.9.9'})
    assert client_ip(environ) == expected


def test_a_new_browser_each_time_does_not_buy_more_guesses():
    codes = [core.app.test_client().post(
        '/api/login', json={'username': 'admin', 'password_hash': '0' * 64},
        headers={'X-Forwarded-For': f'10.0.0.{i}'},
        environ_base={'REMOTE_ADDR': VISITOR}).status_code for i in range(8)]
    assert codes[:5] == [401] * 5 and set(codes[5:]) <= {403, 429}


def test_a_room_only_opened_is_not_listed(monkeypatch):
    monkeypatch.setattr(core, '_rooms', {})
    monkeypatch.setattr(routes_admin, 'db', None)
    core._room('main')
    core._room('Any_Slogan')
    core._room('youth')['history'].append({'id': 0, 'original': 'Welcome'})
    rooms = core.app.test_client().get('/api/rooms').get_json()['rooms']
    assert [r['room_id'] for r in rooms] == ['main', 'youth']


def test_the_demo_has_one_room(monkeypatch):
    monkeypatch.setattr(core._edition, 'DEMO', True)
    assert core.normalize_room_id('Any_Slogan') == 'main'


@pytest.fixture
def translated(monkeypatch):
    asked = []

    class Service:
        def translate(self, text, lang, glossary=None):
            asked.append(text)
            return True, f'[{lang}] {text}', False
    monkeypatch.setattr(routes_translate, 'get_translation_service', lambda: Service())
    monkeypatch.setattr(core, '_rooms', {})
    monkeypatch.setattr(core, '_interims', {})
    core._room('main')['history'].append(
        {'id': 0, 'original': 'Grace and piece, to you all', 'corrected': 'Grace &amp; peace, to you all'})
    core.note_interim('main', 'Please open your')
    return asked


def ask(text, **kw):
    return core.app.test_client().post('/api/translate', json={'text': text, 'target_lang': 'zh'}, **kw)


@pytest.mark.parametrize('text', ['Grace &amp; peace, to you all', 'Grace & peace,  to you all', 'to you all',
                                  'Grace and piece, to you all', 'Please open your'])
def test_what_was_said_is_translated_for_anyone(translated, text):
    assert ask(text).get_json()['success']


def test_anything_else_only_for_a_console(translated):
    assert ask('My homework').status_code == 403
    batch = core.app.test_client().post('/api/translate/batch', json={
        'texts': ['My homework', 'to you all'], 'target_lang': 'zh'}).get_json()
    assert [r['success'] for r in batch['translations']] == [False, True]
    assert translated == ['to you all']
    token = core.jwt.encode({'username': 'admin', 'role': 'admin'}, core.JWT_SECRET, algorithm='HS256')
    assert ask('My homework', headers={'Authorization': 'Bearer ' + token}).get_json()['success']
