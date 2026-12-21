"""app/core/ws_out.py: frames as a WebSocket client reads them, every
message in order from many senders at once, a listener not reading holding
up nobody but itself, and closing after the last message."""
import socket
import threading
import time

import pytest

from app.core import ws_out
from app.core.ws_out import CLOSE, Outbox, frame


def pair():
    """Two ends of a real TCP connection on this machine."""
    server = socket.create_server(('127.0.0.1', 0))
    a = socket.create_connection(server.getsockname())
    b, _ = server.accept()
    server.close()
    return b, a          # (the server's end, the listener's)


def read_frames(sock, count, timeout=20):
    """count frames off sock: [(opcode, payload)]."""
    sock.settimeout(timeout)
    buf, out = b'', []
    while len(out) < count:
        while True:
            if len(buf) >= 2:
                n, at = buf[1] & 0x7f, 2
                if n == 126 and len(buf) >= 4:
                    n, at = int.from_bytes(buf[2:4], 'big'), 4
                elif n == 127 and len(buf) >= 10:
                    n, at = int.from_bytes(buf[2:10], 'big'), 10
                if n < 126 or at > 2:
                    if len(buf) >= at + n:
                        assert buf[0] & 0x80, 'not final'
                        assert not buf[1] & 0x80, 'a server does not mask'
                        out.append((buf[0] & 0x0f, buf[at:at + n]))
                        buf = buf[at + n:]
                        if len(out) == count:
                            break
                        continue
            chunk = sock.recv(65536)
            assert chunk, f'closed after {len(out)} frames'
            buf += chunk
            break
    return out


@pytest.mark.parametrize('size', [0, 1, 125, 126, 65535, 65536, 200000])
def test_a_frame_has_the_length_a_client_reads(size):
    server, client = pair()
    text = 'x' * size
    server.sendall(frame(text) + frame(b'\x00\x01'))
    (op, body), (op2, body2) = read_frames(client, 2)
    assert (op, body) == (1, text.encode())
    assert (op2, body2) == (2, b'\x00\x01')


def test_text_is_utf8():
    server, client = pair()
    server.sendall(frame('神爱世人 ✝'))
    assert read_frames(client, 1) == [(1, '神爱世人 ✝'.encode())]


def test_every_message_arrives_in_its_senders_order_with_many_sending():
    server, client = pair()
    box = Outbox(server, lambda: None, lambda exc: None)
    senders, each = 6, 1500

    def send(k):
        for i in range(each):
            box.push(f'{k}:{i}:' + 'y' * (i % 300))

    threads = [threading.Thread(target=send, args=(k,)) for k in range(senders)]
    for t in threads:
        t.start()
    got = read_frames(client, senders * each)
    for t in threads:
        t.join()
    seen = {k: [] for k in range(senders)}
    for _, body in got:
        k, i, _ = body.decode().split(':')
        seen[int(k)].append(int(i))
    assert all(seen[k] == list(range(each)) for k in seen)


def test_a_listener_not_reading_holds_up_no_one_sending():
    server, client = pair()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    box = Outbox(server, lambda: None, lambda exc: None)
    count = 3000
    start = time.monotonic()
    for i in range(count):                    # ~3 MB: far more than the buffers hold
        box.push(f'{i}:' + 'z' * 1000)
    took = time.monotonic() - start
    assert took < 2, f'pushing waited {took:.1f}s for a listener not reading'
    assert box.slow                           # its own thread is waiting on it
    got = read_frames(client, count)          # and when it reads, all of it, in order
    assert [int(b.split(b':')[0]) for _, b in got] == list(range(count))


def test_a_large_message_keeps_its_place():
    server, client = pair()
    box = Outbox(server, lambda: None, lambda exc: None)
    box.push('before')
    box.push('L' * 100000)                   # past _SMALL: by its own thread
    box.push('after')
    got = read_frames(client, 3)
    assert [b[:6] for _, b in got] == [b'before', b'LLLLLL', b'after']


def test_closing_comes_after_the_last_message():
    server, client = pair()
    closed = []
    box = Outbox(server, lambda: closed.append(len(closed)), lambda exc: None)
    for i in range(50):
        box.push(str(i))
    box.push(CLOSE)
    assert box.done.wait(5)
    assert closed == [0]
    assert [b for _, b in read_frames(client, 50)] == [str(i).encode() for i in range(50)]
    box.push('too late')                       # ignored, not an error
    assert not box.waiting


@pytest.mark.parametrize('slow', [False, True])
def test_the_closing_frame_is_the_last_thing_sent(slow):
    server, client = pair()
    box = Outbox(server, lambda: box.send_raw(b'\x88\x02\x03\xe8'), lambda exc: None)
    count = 3000 if slow else 20
    if slow:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    for i in range(count):
        box.push(f'{i}:' + 'c' * (1000 if slow else 10))
    box.push(CLOSE)
    got = read_frames(client, count + 1)
    assert box.done.wait(5)
    assert [op for op, _ in got[:-1]] == [1] * count
    assert got[-1] == (8, b'\x03\xe8')


def test_a_listener_gone_is_reported_once_and_then_ignored():
    server, client = pair()
    errors = []
    box = Outbox(server, lambda: None, errors.append)
    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b'\x01\x00\x00\x00\x00\x00\x00\x00')
    client.close()                            # reset, not a polite close
    deadline = time.monotonic() + 5
    while not errors and time.monotonic() < deadline:
        box.push('x' * 100)
        time.sleep(0.01)
    assert len(errors) == 1 and box.done.is_set()
    box.push('more')
    assert len(errors) == 1


def test_simple_websockets_own_writes_go_between_frames_not_into_them():
    server, client = pair()
    box = Outbox(server, lambda: None, lambda exc: None)
    stop = threading.Event()
    pongs = []

    def ponger():                              # the reader thread's pongs
        while not stop.is_set() and len(pongs) < 300:
            box.send_raw(b'\x8a\x00')          # an empty pong frame
            pongs.append(1)

    t = threading.Thread(target=ponger)
    t.start()
    for i in range(2000):
        box.push(f'{i}:' + 'p' * 500)
    t.join()
    stop.set()
    got = read_frames(client, 2000 + len(pongs))
    texts = [b for op, b in got if op == 1]
    assert [int(b.split(b':')[0]) for b in texts] == list(range(2000))
    assert sum(1 for op, _ in got if op == 0x0a) == len(pongs)


def test_room_is_measured_from_the_socket():
    server, client = pair()
    assert ws_out._room(server, 100)
    assert not ws_out._room(server, ws_out._SMALL + 1)
