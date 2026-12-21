# Moving off eventlet: a plan

Status: steps 1 to 4 done (4.2.11 to 4.2.14). Written October 2026, against 4.1.13.

## Why

Both servers run on eventlet: it monkey-patches the standard library into
green threads, serves HTTP with `eventlet.wsgi`, and is Flask-SocketIO's
`async_mode`. eventlet is in maintenance: its own documentation asks
projects to move away, new Python releases are supported late if at all,
and monkey-patching is the kind of thing that breaks quietly (an import
made before the patch leaves a lock or a socket un-greened, and nothing
says so until a deadlock under load).

It is not urgent. eventlet 0.40.3 was checked on Python 3.14 (Ubuntu
26.04's, and GitHub's `ubuntu-latest` from 19 October 2026): `monkey_patch`,
`wsgi.server`, `GreenPool` and `tpool` all work. The Docker and Podman images
pin Python 3.12. The move should be made before a Python release eventlet
does not support becomes what a supported distribution ships.

## What uses it

| Where | What | For |
|---|---|---|
| `app/user/server.py`, `app/admin/server.py` | `monkey_patch()`, `listen`, `wrap_ssl`, `wsgi.server` | serving HTTP(S) and WebSocket |
| `app/user/core.py` | `SocketIO(async_mode='eventlet')` | Socket.IO's transport |
| `app/user/core.py` `_push_translations` | `GreenPool(8)`, `spawn_n` | one line into every language at once |
| `app/user/sockets.py` | `spawn_n` ×3, `sleep` | translation off the event handler; the heartbeat sweep |
| `app/user/server.py` | `spawn` | starting the heartbeat sweep |
| `app/auth/passwords.py` | `tpool.execute` | PBKDF2 off the hub, so a sign-in does not stall everyone |

That is the whole of it: about twenty lines, in five files.

## Where to

**Flask-SocketIO's `threading` mode, with `simple-websocket`, served by
gunicorn's threaded worker** (`gunicorn -w 1 --threads 200`): real threads,
no patching, all maintained. One worker, as Socket.IO needs without sticky
sessions; a church's few hundred listeners are well within one process's
threads. gunicorn takes `--certfile`/`--keyfile` for the self-signed HTTPS
mode.

Considered and not chosen:

- **gevent**: maintained, and the smallest code change (the same calls under
  other names), but monkey-patching all the same, so the reason for moving
  stays.
- **asyncio (ASGI, python-socketio's async server, uvicorn)**: the most
  modern, but every handler and the translation service become `async`;
  a rewrite of both servers, for a load that does not need it.

## The real work: shared state under real threads

With green threads, code ran uninterrupted between I/O calls, so
`_rooms[...]['history'].append(...)` followed by a counter update was, in
practice, atomic. Real threads switch anywhere. Before switching, every
piece of shared mutable state needs a lock or a thread-safe structure:

- the rooms: history, listeners, reading languages, `next_id`
- `admin_sessions`, `sid_to_client_key`, the recording lock
- the rate-limiting and blocked-IP dicts, login attempt counts
- the counters on `S` (`S._total_words += ...` is a read-modify-write)
- caches: the Bible languages, the client-side translation metadata

The translation service already holds a `Lock` for its in-flight map. The
database layer (`app/db.py`) already serialises with `_lock`.

## Steps

Each is shipped on its own, with the Tests workflow (all three ways of
installing) passing.

1. **One place for concurrency.** `app/core/concurrency.py` with `spawn`,
   `spawn_n`, `sleep`, `run_all(fn, items, n)`, `run_blocking(fn, ...)` and
   `serve(app, host, port, certfile=, keyfile=)`; the twenty lines above call
   it instead of eventlet. Behaviour is unchanged: it is eventlet underneath.
   *Done in 4.2.11.*
2. **Locks.** The audit above, one structure at a time, each with a test
   that hammers it from threads. Harmless under eventlet, needed after.
   *Done in 4.2.12:* `state_lock` in `app/user/core.py` covers the rooms,
   who is connected, the tokens and the counters, held only while they
   change, never while sending, translating or writing the database; what a
   socket arriving or leaving changes is one function each
   (`listener_joined`, `client_left`); lines are sent as copies
   (`history_snapshot`, `update_line`), since sending a line while another
   thread adds its translation fails half-way. The blocking tables of both
   servers have their own lock. `tests/unit/test_threads.py` hammers each
   from eight threads; with the locks taken out, six or seven of its eleven
   tests fail. (The others count numbers, which Python 3.12's GIL happens to
   keep whole; they are there for a Python without it.) The caches that
   are only ever replaced whole (the Bible languages, the gzip cache) are
   left as they are: at worst a value is worked out twice.
3. **A threading implementation** of the same module, chosen by
   `EZY_CONCURRENCY=threading` (eventlet stays the default). gunicorn and
   simple-websocket join requirements.txt; the systemd units, the container
   entrypoint and the Quadlet file start gunicorn when it is chosen.
   *Done in 4.2.13,* a little differently: `concurrency.serve` runs gunicorn's
   gthread worker in-process, so every way of installing still starts
   `python app/…/server.py` and only the environment differs. The native
   units carry `Environment=EZY_CONCURRENCY=`, Docker and Podman read it from
   `.env`; `ezyspeech concurrency threading|eventlet` sets it and restarts
   (and goes back if the servers are not healthy). gunicorn forks its worker
   and threads do not cross a fork, so the background loops started before
   serving wait and start in the worker. Measured with 300 listeners for a
   minute on a Mac: no line missed, a line in 33 ms at the median, 55 at
   the 95th centile (eventlet: 33 and 38); the worker grows from 31 to 110 MB,
   about four threads to each open WebSocket. A stop takes three seconds
   while a phone is listening (`graceful_timeout`).
4. **Both in CI.** The Tests matrix gains the concurrency mode, so every
   install way is exercised both ways; a load script (300 Socket.IO clients
   reading two languages, a line a second for ten minutes) is run against
   each, comparing memory, latency to the listener, and errors.
   *Done in 4.2.14:* six jobs, each way of installing serving each way; the
   smoke check makes both servers say which way they serve
   (`/api/health` and `/health` report `concurrency`), and the browser
   pages run against both on the native install. Every job then has 300
   listeners for a minute (not ten: the release workflow runs these first,
   and ten minutes would hold up every release; the ten-minute run is for a
   machine of one's own) and fails on a line missed, a disconnect, or a
   line slower than two seconds at the 95th centile; latency and memory go
   in the job's summary, to compare. The first run, a line to the listener
   in ms at the median / 95th / 99th centile:

   | | eventlet | threading |
   |---|---|---|
   | native | 37 / 50 / 52 | 44 / 570 / 989 (run again: 29 / 136 / 197) |
   | Docker | 26 / 34 / 49 | 54 / 69 / 80 |
   | Podman | 23 / 40 / 47 | 30 / 37 / 39 |

   No line missed and no disconnect in any. Threading's tail on the native
   install is longer and varies from run to run (the runner is shared, and
   300 listeners there is thirty times a Sunday's); it is what to watch.

**Sending (4.2.17).** Measured on a Mac's efficiency cores (a small
machine), threading used twice eventlet's CPU at 300 listeners and its
slowest lines took three times as long. Most of it was python-engineio's
design under threads: every WebSocket has a writer thread waiting on its own
queue, so one line said to 300 listeners woke 300 OS threads, each taking
the GIL in turn and framing its message with wsproto. `app/core/ws_out.py`
replaces that writer (and only under threading):

- The thread that sends (the speaker's handler, a translation) writes each
  listener's frame itself, when it surely fits the socket's buffer: the
  bytes not yet taken (SIOCOUTQ on Linux, SO_NWRITE on macOS) plus the frame
  within a quarter of SO_SNDBUF, so the write cannot wait, TLS included.
  Otherwise (a phone not taking what it is sent, a frame over 8 KB such as a
  service's history on joining) that socket gets a thread of its own until
  it has caught up, so one slow phone holds up only itself. Each socket's
  messages go in order, one sender at a time; simple-websocket's own writes
  (a pong, the closing frame) take their turn with them and never wait.
- Frames are written there, uncompressed: RFC 7692 lets either side send a
  message uncompressed when compression was agreed, and compressing a short
  line once per listener costs more than it saves.
- python-engineio's `close` waits on the writer's queue (`queue.join()`),
  which nothing reads any more, so it is replaced too: the closing packet
  and then the WebSocket's closing frame go through the outbox, after the
  last message.
- It is a copy of python-engineio's handler, so python-engineio is pinned
  (4.15.1) and `ws_out.CHECKED` names the versions it was checked against;
  on any other it logs a warning and leaves python-engineio's writers. So
  does `EZY_WS_WRITERS=engineio` in the environment.

Two smaller things showed up on the way. The glossary was read from SQLite
for every line into every language, and under threads that read could wait
on the line being written (SQLite's busy wait sleeps 1, 2, 5 ms...): 12 ms
at the median on 10 listeners. It is now kept in memory and read again
after any change (every write to the glossary is in `app/db.py`, in this
process). And `run_all` made a thread pool, and started and stopped its
threads, for every line; one pool is kept now, with the call's last item run
in the calling thread.

Also found: on macOS a process gunicorn forks is killed by the system if it
asks the configuration daemon for anything, and requests asks it for the
proxies on every request. The worker died at its first translation, with a
"Python quit unexpectedly" report and no line sent. The proxies are now read
before the fork into the environment (`http_proxy`, `no_proxy`), so the
worker never asks. Linux, Docker and Podman were not affected.

Before and after, a line to the listener in ms, median / 95th centile, 300
listeners for a minute in CI (three runs each; "before" is 4.2.16's runs):

| | eventlet | threading, before | threading, after |
|---|---|---|---|
| native | 22–36 / 30–48 | 21–26 / 28–32 | 14–22 / 21–34 |
| Docker | 24–45 / 32–100 | 24–33 / 31–41 | 14–16 / 20–21 |
| Podman | 23–32 / 31–150 | 26–49 / 32–65 | 14–15 / 20–22 |

On the Mac's efficiency cores, with a busy machine around it, threading's
median was the lowest of the three at 10, 30 and 300 listeners; its CPU at
300 is down by a quarter from python-engineio's writers but still above
eventlet's, and its slowest lines there depend on what else the machine is
doing. With a translation provider that takes 150 ms, as a real one does,
the two ways are the same at 10 and 30 listeners (threading a few ms ahead).

**Before step 5:** threading has to have served a real Sunday, on the
church's own server, without a restart (`sudo ezyspeech concurrency
threading`; `sudo ezyspeech concurrency eventlet` to go back). Step 5 changes
what every install runs at its next update: an install made before 4.2.13
has no EZY_CONCURRENCY of its own, so it takes the default.
5. **Threading by default**, eventlet still selectable for one release.
6. **eventlet removed**, with the monkey-patching and its import-order rules.

## Done when

No `eventlet` import anywhere; the Tests workflow and the load script pass
on the oldest and newest Python the installer accepts; a service with the
church's usual number of listeners runs a full Sunday without a restart.
