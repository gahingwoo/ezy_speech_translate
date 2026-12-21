#!/usr/bin/env python3
"""Smoke test: an installed demo edition, from the outside.

    demo.py --password PW

The pages say they are the demo; a line of the console's own is refused and
reaches no one; a line of the script reaches a listener with the
translation written for it (app/demo/script); the translation API answers
the script and nothing else; and the service's transcript is in the
translations written for it too. Exits non-zero, saying what was wrong, on
the first thing that is.

Copyright (C) 2025-2026 Ga Hing Woo (Jiaxing Hu)
This file is part of EzySpeech, and is free software under the GNU Affero
General Public License, version 3 or later. See LICENSE and TRADEMARK.md.
"""
import argparse
import hashlib
import pathlib
import queue
import sys
import time

import requests
import socketio

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'app' / 'demo' / 'script'


def fail(message):
    print(f'FAIL: {message}')
    sys.exit(1)


def ok(message):
    print(f'ok    {message}')


def wait_for(q, what, timeout=20, match=lambda d: True):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = q.get(timeout=max(0.1, deadline - time.time()))
        except queue.Empty:
            break
        if match(data):
            return data
    fail(f'no {what} within {timeout}s')


def written(lang):
    return [line.strip() for line in (SCRIPT / f'{lang}.txt').read_text(encoding='utf-8').splitlines()
            if line.strip()]


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('--base', default='http://127.0.0.1')
    p.add_argument('--port', type=int, default=1915)
    p.add_argument('--admin-port', type=int, default=1916)
    p.add_argument('--user', default='admin')
    p.add_argument('--password', required=True)
    a = p.parse_args()
    listener_url, console_url = f'{a.base}:{a.port}', f'{a.base}:{a.admin_port}'
    english, chinese, korean = written('en'), written('zh'), written('ko')

    for url, name in ((listener_url + '/', 'listener page'), (console_url + '/login', 'sign-in page')):
        r = requests.get(url, timeout=10, verify=False)  # nosec B501
        if r.status_code != 200 or 'data-edition="demo"' not in r.text:
            fail(f'{name}: {r.status_code}, {"is" if "data-edition" in r.text else "has no edition, not"} the demo')
    ok('the pages say they are the demo edition')

    r = requests.post(f'{console_url}/api/login', timeout=10, verify=False,  # nosec B501
                      json={'username': a.user,
                            'password_hash': hashlib.sha256(a.password.encode()).hexdigest()})
    if r.status_code != 200 or not r.json().get('token'):
        fail(f'sign-in: {r.status_code} {r.text[:200]}')
    token = r.json()['token']
    ok('signed in')

    heard = {name: queue.Queue() for name in ('ready', 'new_translation', 'line_translated')}
    reader = socketio.Client(reconnection=False)
    for name, q in heard.items():
        reader.on(name, lambda data, q=q: q.put(data))
    reader.connect(f'{listener_url}?type=user&client_id=demo-smoke-{time.time_ns()}&room=main',
                   transports=['websocket', 'polling'])
    wait_for(heard['ready'], 'ready from the listener server')
    reader.emit('reading_language', {'lang': 'zh'})

    said = {name: queue.Queue() for name in ('admin_connected', 'error')}
    console = socketio.Client(reconnection=False)
    for name, q in said.items():
        console.on(name, lambda data, q=q: q.put(data))
    console.connect(f'{listener_url}?type=admin&client_id=demo-smoke-console',
                    transports=['websocket', 'polling'])
    console.emit('admin_connect', {'token': token, 'room': 'main'})
    if not wait_for(said['admin_connected'], 'admin_connected').get('success'):
        fail('the console was refused')
    ok('console connected')

    own = 'A line of my own, not in the script'
    console.emit('new_transcription', {'text': own, 'is_final': True, 'language': 'en', 'temp_id': 'x'})
    refused = wait_for(said['error'], 'a refusal of a line not in the script')
    if refused.get('code') != 'demo_only':
        fail(f'refused with {refused}')
    time.sleep(2)
    while not heard['new_translation'].empty():
        if heard['new_translation'].get().get('original') == own:
            fail('a line not in the script reached the listener')
    ok('a line not in the script is refused and reaches no one')

    i = 2
    console.emit('new_transcription', {'text': english[i], 'is_final': True, 'language': 'en', 'temp_id': 'y'})
    wait_for(heard['new_translation'], 'the line at the listener',
             match=lambda d: d.get('original') == english[i])
    done = wait_for(heard['line_translated'], 'its translation', timeout=30,
                    match=lambda d: d.get('source') == english[i])
    if done.get('translated') != chinese[i]:
        fail(f'translated {done.get("translated")!r}, expected {chinese[i]!r}')
    ok('a line of the script reaches the listener in the Chinese written for it')

    def api(text):
        return requests.post(f'{listener_url}/api/translate', timeout=20, verify=False,  # nosec B501
                             json={'text': text, 'target_lang': 'ko', 'room': 'main'}).json()
    if api(english[0]).get('translated') != korean[0]:
        fail(f'the API on a line of the script: {api(english[0])}')
    if api(own).get('success'):
        fail(f'the API translated a line not in the script: {api(own)}')
    ok('the translation API answers the script and nothing else')

    r = requests.get(f'{listener_url}/api/transcripts', timeout=10, verify=False,  # nosec B501
                     headers={'Authorization': 'Bearer ' + token})
    service = next((s for s in r.json().get('services', []) if s.get('room_id') == 'main'), None)
    if not service:
        fail(f'no transcript: {r.status_code} {r.text[:200]}')
    page = requests.get(f'{listener_url}{service["path"]}&lang=ko', timeout=60, verify=False)  # nosec B501
    if page.status_code != 200 or korean[i] not in page.text:
        fail(f'the transcript in Korean: {page.status_code}, line {"found" if korean[i] in page.text else "missing"}')
    ok('the transcript is in the Korean written for it')

    # Nothing else the console could say or change: an announcement, taking
    # lines away, the settings (sign-in among them), rooms, the glossary,
    # deleting a service.
    for event, data in (('send_announcement', {'text': own, 'duration': 0}),
                        ('delete_items', {'ids': [1]})):
        console.emit(event, data)
        refused = wait_for(said['error'], f'a refusal of {event}')
        if refused.get('code') != 'demo_only':
            fail(f'{event} answered {refused}')
    auth = {'Authorization': 'Bearer ' + token}
    for method, path, body in (
            ('POST', '/api/config/fields', {'fields': {'authentication.enabled': False}}),
            ('POST', '/api/config/raw', {'content': 'authentication:\n  enabled: false\n'}),
            ('POST', '/api/rooms', {'display_name': own}),
            ('POST', '/api/glossary', {'source': 'God', 'target': own, 'lang': 'zh'}),
            ('DELETE', f'/api/transcripts/main/{service["day"]}' if service.get('day')
             else '/api/transcripts/main/2000-01-01', None)):
        r = requests.request(method, console_url + path, json=body, headers=auth,
                             timeout=10, verify=False)  # nosec B501
        if r.status_code != 403 or (r.json() or {}).get('code') != 'demo_only':
            fail(f'{method} {path} answered {r.status_code} {r.text[:200]}')
    time.sleep(1)
    while not heard['new_translation'].empty():
        if heard['new_translation'].get().get('original') == own:
            fail('text of the console\'s own reached the listener')
    ok('announcements, deleting, settings, rooms and the glossary are refused')

    console.disconnect()
    reader.disconnect()


if __name__ == '__main__':
    main()
