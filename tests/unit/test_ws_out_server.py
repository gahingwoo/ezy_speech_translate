"""app/core/ws_out.py in a real server under threading (gunicorn, as
concurrency.serve runs it), with real Socket.IO clients: messages in order,
the server closing a listener (python-engineio waits for that), and a
listener going; and python-engineio's own writers when asked for."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import socketio

ROOT = Path(__file__).resolve().parents[2]

SERVER = r"""
import sys, threading
from flask import Flask, request
from flask_socketio import SocketIO, disconnect
from app.core import concurrency
app = Flask(__name__)
sio = SocketIO(app, async_mode='threading', ping_interval=5, ping_timeout=5)
gone = []

@sio.on('burst')
def burst(n):
    for i in range(n):
        sio.emit('m', i, to=request.sid)

@sio.on('kick')
def kick():
    started = threading.Event()
    def later(sid):
        t = __import__('time').monotonic()
        sio.server.disconnect(sid)                 # python-engineio waits on this
        sio.emit('kicked', round(__import__('time').monotonic() - t, 2))
    threading.Thread(target=later, args=(request.sid,)).start()

@sio.on('disconnect')
def went(reason=None):
    gone.append(request.sid)

@sio.on('gone')
def how_many():
    return len(gone)

@sio.on('writers')
def writers():
    from engineio import socket as s
    return s.Socket.send.__module__

concurrency.serve(app, '127.0.0.1', int(sys.argv[1]))
"""


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture(params=['ws_out', 'engineio'])
def server(request, tmp_path):
    port = free_port()
    env = {**os.environ, 'PYTHONPATH': str(ROOT), 'EZY_CONCURRENCY': 'threading'}
    if request.param == 'engineio':
        env['EZY_WS_WRITERS'] = 'engineio'
    else:
        env.pop('EZY_WS_WRITERS', None)
    script = tmp_path / 'server.py'
    script.write_text(SERVER)
    proc = subprocess.Popen([sys.executable, str(script), str(port)], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f'http://127.0.0.1:{port}'
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            socket.create_connection(('127.0.0.1', port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.2)
    yield request.param, url
    proc.terminate()
    proc.wait(10)


def client(url):
    c = socketio.Client(reconnection=False)
    got = []
    c.on('m', got.append)
    c.connect(url, transports=['websocket'], wait_timeout=10)
    return c, got


def until(check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def test_the_writers_are_the_ones_asked_for(server):
    kind, url = server
    c, _ = client(url)
    module = c.call('writers', timeout=10)
    assert module == ('app.core.ws_out' if kind == 'ws_out' else 'engineio.socket')
    c.disconnect()


def test_messages_arrive_all_and_in_order(server):
    _, url = server
    c, got = client(url)
    c.emit('burst', 2000)
    assert until(lambda: len(got) == 2000), len(got)
    assert got == list(range(2000))
    c.disconnect()


def test_many_listeners_each_get_everything(server):
    _, url = server
    clients = [client(url) for _ in range(20)]
    for c, _ in clients:
        c.emit('burst', 200)
    assert until(lambda: all(len(g) == 200 for _, g in clients), 20)
    assert all(g == list(range(200)) for _, g in clients)
    for c, _ in clients:
        c.disconnect()


def test_the_server_closing_a_listener_does_not_wait_for_ever(server):
    _, url = server
    c, _ = client(url)
    watcher, _ = client(url)
    took = []
    watcher.on('kicked', took.append)
    c.emit('kick')
    assert until(lambda: took, 15), 'disconnect never returned'
    assert took[0] < 5
    assert until(lambda: not c.connected, 10)
    watcher.disconnect()


def test_a_listener_going_is_noticed(server):
    _, url = server
    watcher, _ = client(url)
    before = watcher.call('gone', timeout=10)
    c, _ = client(url)
    c.disconnect()
    assert until(lambda: watcher.call('gone', timeout=10) == before + 1)
    watcher.disconnect()
