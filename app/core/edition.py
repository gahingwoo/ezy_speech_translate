"""Which edition this is: EzySpeech, or the demo edition made to show it.

Copyright (C) 2025-2026 Ga Hing Woo (Jiaxing Hu). AGPL-3.0-or-later; see LICENSE.

The demo edition is the same code with a file EDITION at the top of the
package that says `demo` (ops/make-release.sh writes it into the demo
package). It installs and runs like EzySpeech, but says only the lines of
its own script (app/demo/script) and shows only the translations written
for them: no speech is heard, nothing is sent to a translation service, and
nothing new can be said, corrected or imported. What the edition is comes
from the package, not from a setting, so an install cannot be switched out
of it; EZY_EDITION=demo turns the full code into the demo for development
and tests, and nothing turns the demo package back.
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def edition_from(root: Path = ROOT, environ=os.environ) -> str:
    """'demo' or 'full'."""
    try:
        if (root / 'EDITION').read_text(encoding='utf-8').strip().lower() == 'demo':
            return 'demo'
    except OSError:
        pass
    return 'demo' if (environ.get('EZY_EDITION') or '').strip().lower() == 'demo' else 'full'


EDITION = edition_from()
DEMO = EDITION == 'demo'
