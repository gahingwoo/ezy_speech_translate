# Tests

| Where | What | Runs in CI |
|---|---|---|
| `unit/` | The code on its own: the database, translation, passwords and tokens, that every language has every string, the sockets (a listener counted and forgotten), the live state hammered from real threads (`test_threads.py`), the concurrency module each way, the database written after the sending (`test_db_writer.py`), and the WebSockets written to under threading (`test_ws_out.py` on a real TCP connection: every message in order from many senders, a listener not reading holding up no one, closing last; `test_ws_out_server.py` in a real gunicorn server with Socket.IO clients, both ways of writing) | the `code` job: `python -m pytest tests/unit` |
| `smoke/check.py` | An installed EzySpeech used from outside, as a speaker, a listener and an admin do; and passages of Scripture found, named and read out; and somebody not signed in is refused | after each of the three installs |
| `smoke/demo.py` | An installed demo edition: its pages say so, a line not in its script is refused, a line of it reaches a listener in the translation written for it, and the API and transcript give only those | the `demo` job, after installing the demo through the installer from a release served from files: `install-demo.sh` natively, `install.sh --demo` in Docker and in Podman |
| `browser/pages.py` | The pages in Chromium: listener, console, past services, a transcript, the projection screen | after the native install |

The `code` job also re-runs every generator (the templates, the language
files) and fails if the output differs from what is committed.

Locally:

```bash
python -m pytest -q tests/unit             # needs requirements.txt and pytest; node for the strings
```
