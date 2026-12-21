"""Sending on Socket.IO's WebSockets under real threads, without a thread
for each listener.

Copyright (C) 2025-2026 Ga Hing Woo (Jiaxing Hu). AGPL-3.0-or-later; see LICENSE.
The handler below is python-engineio's Socket._websocket_handler (MIT,
Miguel Grinberg), changed only where it starts the writer.

Under eventlet, a line said to 300 listeners is 300 green threads woken one
after another in one OS thread. Under threading, python-engineio gives every
WebSocket its own writer thread waiting on its own queue, so the same line
wakes 300 OS threads, each taking the GIL in turn and framing its message
with wsproto. On a small machine that is twice eventlet's CPU and three
times its slowest lines (docs/EVENTLET_MIGRATION.md, "Sending").

Here the thread that sends (the speaker's handler, a translation) writes the
frame to each socket itself, the way eventlet's writers do one after another:
a frame of a few hundred bytes goes into the socket's buffer without waiting.
Only when it would wait (the listener's phone is not taking what it is
sent, or the message is large, a service's history on joining) does that
socket get a thread of its own until it has caught up, so one slow phone
holds up only itself. Each socket's messages still go in order, one sender
at a time.

The frames are written here rather than by wsproto: a server's text frame is
two to ten bytes of header and the text, and is sent uncompressed (allowed
when compression was agreed: RFC 7692 lets either side send a message
uncompressed), which is cheaper than compressing a short line per listener.
What the listener sends is still read by simple-websocket.

install() is called once, under threading only, and does nothing on a
python-engineio it was not checked against (it says so in the log, and
python-engineio's own writer threads are used).
"""
from __future__ import annotations

import collections
import logging
import select
import socket
import sys
import threading

_log = logging.getLogger(__name__)

# The python-engineio releases this handler was copied from and checked against.
CHECKED = ('4.15.1',)

# A frame larger than this is not tried on the spot (a service's history on
# joining): it goes by the socket's own thread.
_SMALL = 8192

_installed = False


def frame(data) -> bytes:
    """One unmasked, final WebSocket frame: text for str, binary for bytes."""
    if isinstance(data, (bytes, bytearray)):
        op, body = 0x82, bytes(data)
    else:
        op, body = 0x81, data.encode('utf-8')
    n = len(body)
    if n < 126:
        head = bytes((op, n))
    elif n < 65536:
        head = bytes((op, 126)) + n.to_bytes(2, 'big')
    else:
        head = bytes((op, 127)) + n.to_bytes(8, 'big')
    return head + body


# Bytes the socket's buffer holds that the listener has not yet taken:
# SIOCOUTQ on Linux, SO_NWRITE on macOS. With it, a frame is only written on
# the spot when it surely fits, so the write cannot wait, TLS included (a
# TLS record is written whole or waited for).
if sys.platform.startswith('linux'):
    import fcntl
    import struct
    import termios

    def _queued(sock) -> int:
        return struct.unpack('i', fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b'\0\0\0\0'))[0]
elif sys.platform == 'darwin':
    def _queued(sock) -> int:
        return sock.getsockopt(socket.SOL_SOCKET, 0x1024)       # SO_NWRITE
else:                                                            # pragma: no cover
    _queued = None


def _room(sock, n: int) -> bool:
    """Whether n bytes go into the socket's buffer now without waiting."""
    if n > _SMALL:
        return False
    try:
        if _queued is not None:
            # A quarter of the buffer as the line: the kernel counts its own
            # bookkeeping against the buffer too (Linux reports it doubled).
            return _queued(sock) + n <= sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) // 4
        p = select.poll()
        p.register(sock.fileno(), select.POLLOUT)
        return bool(p.poll(0))
    except (OSError, ValueError):
        return False


# Pushed after the last message: close the WebSocket once all before it is sent.
CLOSE = object()


class _Raw(bytes):
    """Bytes already framed (simple-websocket's own), waiting their turn."""


def _bytes(item) -> bytes:
    return item if isinstance(item, _Raw) else frame(item)


class Outbox:
    """What is waiting to go to one WebSocket, and who is sending it.

    Any thread may push. Whoever gets the lock sends what is waiting; the
    others leave theirs for it, and it looks again after letting go, so
    nothing pushed is left behind. When a send would wait, the socket goes
    to a thread of its own (slow) until all that is waiting has gone.
    """

    def __init__(self, sock, close_ws, on_error):
        self.sock = sock
        self.waiting = collections.deque()
        self.lock = threading.RLock()      # simple-websocket's close writes through it too
        self.slow = False
        self.closed = False
        self.ending = False                # closing: nothing more is taken
        self.done = threading.Event()      # set once closed
        self._rest = b''                   # the part of a frame not yet sent
        self._close_ws = close_ws
        self._on_error = on_error

    def push(self, data) -> None:
        if self.closed or self.ending:
            return
        self.waiting.append(data)
        self.try_now()

    def try_now(self) -> None:
        while self.waiting and not self.slow and not self.closed \
                and self.lock.acquire(blocking=False):
            try:
                self._send_ready()
            finally:
                self.lock.release()

    def _send_ready(self) -> None:
        """With the lock: send what goes without waiting; hand off the rest."""
        while self.waiting and not self.closed:
            item = self.waiting[0]
            if item is CLOSE:
                if not _room(self.sock, 16):
                    self._go_slow()
                    return
                self.waiting.popleft()
                self._finish()
                return
            data = _bytes(item)
            if not _room(self.sock, len(data)):
                self._go_slow()
                return
            try:
                sent = self.sock.send(data)
            except OSError as exc:
                self._fail(exc)
                return
            self.waiting.popleft()
            if sent < len(data):
                self._rest = data[sent:]
                self._go_slow()
                return

    def _go_slow(self) -> None:
        self.slow = True
        threading.Thread(target=self._catch_up, daemon=True,
                         name='ws-catch-up').start()

    def _catch_up(self) -> None:
        """Its own thread: send everything waiting, waiting as long as it takes."""
        with self.lock:
            try:
                if self._rest:
                    self.sock.sendall(self._rest)
                    self._rest = b''
                while self.waiting and not self.closed:
                    item = self.waiting.popleft()
                    if item is CLOSE:
                        self._finish()
                        break
                    self.sock.sendall(_bytes(item))
            except OSError as exc:
                self._fail(exc)
            self.slow = False
        self.try_now()                     # anything pushed while it let go

    def _finish(self) -> None:
        """With the lock: the closing frame (simple-websocket's, through
        send_raw) as the last thing written, then nothing more."""
        self.ending = True
        self.waiting.clear()
        try:
            self._close_ws()
        except Exception:
            pass
        self.closed = True
        self.waiting.clear()
        self.done.set()

    def _fail(self, exc) -> None:
        self.closed = True
        self.waiting.clear()
        try:
            self._on_error(exc)
        except Exception:
            pass
        self.done.set()

    def send_raw(self, data: bytes) -> None:
        """simple-websocket's own writes (a pong, the closing frame), in turn
        with ours, so no frame is cut into by another. Never waits: while
        another is sending, or anything is waiting, or it would not fit, it
        joins the queue, for whoever is sending or the socket's own thread."""
        if self.closed:
            return
        if self.lock.acquire(blocking=False):
            try:
                if self.ending:            # the closing frame, from _finish
                    self.sock.sendall(data)
                    return
                if not (self.slow or self._rest or self.waiting) and _room(self.sock, len(data)):
                    self.sock.sendall(data)
                    return
                self.waiting.append(_Raw(data))
                if not self.slow:
                    self._go_slow()
                return
            finally:
                self.lock.release()
        self.waiting.append(_Raw(data))
        self.try_now()


class _LockedSocket:
    """The socket simple-websocket writes to, with its writes taken in turn
    with the outbox's. Everything else (recv, close) goes straight through."""

    def __init__(self, sock, outbox):
        self._sock = sock
        self._outbox = outbox

    def send(self, data, *args):
        self._outbox.send_raw(data)
        return len(data)

    def sendall(self, data, *args):
        self._outbox.send_raw(data)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def install() -> bool:
    """Patch python-engineio's WebSocket sending; True when done."""
    global _installed
    if _installed:
        return True
    import engineio
    from engineio import exceptions, packet
    from engineio import socket as eio_socket

    version = getattr(engineio, '__version__', None)
    if version is None:
        try:
            from importlib.metadata import version as _v
            version = _v('python-engineio')
        except Exception:
            version = '?'
    if version not in CHECKED:
        _log.warning('python-engineio %s is not one this was checked against (%s): '
                     'its writer thread for each WebSocket is used', version, ', '.join(CHECKED))
        return False

    original_send = eio_socket.Socket.send

    def send(self, pkt):
        outbox = self.__dict__.get('_ezy_outbox')
        if outbox is None:
            return original_send(self, pkt)
        if self.closed:
            raise exceptions.SocketIsClosedError()
        outbox.push(pkt.encode())

    def _websocket_handler(self, ws):
        """Engine.IO handler for websocket transport."""
        def websocket_wait():
            data = ws.wait()
            if data and len(data) > self.server.max_http_buffer_size:
                raise ValueError('packet is too large')
            return data

        inner = ws.ws                            # the simple_websocket.Server
        sock = inner.sock
        # A phone gone without a word is noticed by its reads and writes
        # timing out, as python-engineio means to (its own attempt looks for
        # the socket under names this wrapper does not have).
        sock.settimeout(self.server.ping_interval + self.server.ping_timeout)

        if self.connected:
            # the socket was already connected, so this is an upgrade
            self.upgrading = True  # hold packet sends during the upgrade

            pkt = websocket_wait()
            decoded_pkt = packet.Packet(encoded_packet=pkt)
            if decoded_pkt.packet_type != packet.PING or \
                    decoded_pkt.data != 'probe':
                self.server.logger.info(
                    '%s: Failed websocket upgrade, no PING packet', self.sid)
                self.upgrading = False
                return []
            ws.send(packet.Packet(packet.PONG, data='probe').encode())
            self.queue.put(packet.Packet(packet.NOOP))  # end poll

            pkt = websocket_wait()
            decoded_pkt = packet.Packet(encoded_packet=pkt)
            if decoded_pkt.packet_type != packet.UPGRADE:
                self.upgraded = False
                self.server.logger.info(
                    ('%s: Failed websocket upgrade, expected UPGRADE packet, '
                     'received %s instead.'),
                    self.sid, pkt)
                self.upgrading = False
                return []
            self.upgraded = True
            self.upgrading = False
        else:
            self.connected = True
            self.upgraded = True

        # In place of the writer thread: an outbox the senders write through.
        def close_ws():
            try:
                ws.close()
            except Exception:
                pass

        def failed(exc):
            self.server.logger.info('%s: send failed (%s), closing', self.sid, exc)
            close_ws()
        outbox = Outbox(sock, close_ws, failed)
        inner.sock = _LockedSocket(sock, outbox)
        # What was queued before (the upgrade's NOOP, anything said during
        # the upgrade) goes first, in order.
        while True:
            try:
                pkt = self.queue.get_nowait()
            except Exception:
                break
            self.queue.task_done()
            if pkt is not None:
                outbox.waiting.append(pkt.encode())
        self._ezy_outbox = outbox
        outbox.try_now()

        self.server.logger.info(
            '%s: Upgrade to websocket successful', self.sid)

        while True:
            p = None
            try:
                p = websocket_wait()
            except Exception as e:
                # if the socket is already closed, we can assume this is a
                # downstream error of that
                if not self.closed:  # pragma: no cover
                    self.server.logger.info(
                        '%s: Unexpected error "%s", closing connection',
                        self.sid, str(e))
                break
            if p is None:
                # connection closed by client
                break
            pkt = packet.Packet(encoded_packet=p)
            try:
                self.receive(pkt)
            except exceptions.UnknownPacketError:  # pragma: no cover
                pass
            except exceptions.SocketIsClosedError:  # pragma: no cover
                self.server.logger.info('Receive error -- socket is closed')
                break
            except:  # noqa: E722  pragma: no cover
                # if we get an unexpected exception we log the error and exit
                # the connection properly
                self.server.logger.exception('Unknown receive error')
                break

        self.close(wait=False, abort=True,
                   reason=self.server.reason.TRANSPORT_CLOSE)
        outbox.push(CLOSE)                 # when the socket was closed first
        return []

    original_close = eio_socket.Socket.close

    def close(self, wait=True, abort=False, reason=None):
        """Close the socket connection (python-engineio's, ending with the
        outbox in place of its writer's queue)."""
        outbox = self.__dict__.get('_ezy_outbox')
        if outbox is None:
            return original_close(self, wait=wait, abort=abort, reason=reason)
        if not self.closed and not self.closing:
            self.closing = True
            self.server._trigger_event(
                'disconnect', self.sid,
                reason or self.server.reason.SERVER_DISCONNECT,
                run_async=False)
            if not abort:
                outbox.push(packet.Packet(packet.CLOSE).encode())
            self.closed = True
            outbox.push(CLOSE)
            if wait:
                outbox.done.wait(self.server.ping_interval + self.server.ping_timeout)

    eio_socket.Socket.send = send
    eio_socket.Socket._websocket_handler = _websocket_handler
    eio_socket.Socket.close = close

    _installed = True
    _log.info('WebSockets sent to by the sending thread (python-engineio %s)', version)
    return True
