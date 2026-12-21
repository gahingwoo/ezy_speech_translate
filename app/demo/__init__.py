"""The demo edition's script: a short sermon, line by line, in every
language a listener can read, written beforehand (app/demo/script/<lang>.txt,
one line per line of en.txt, in the same order).

Copyright (C) 2025-2026 Ga Hing Woo (Jiaxing Hu). AGPL-3.0-or-later; see LICENSE.

The demo edition translates only these lines, by looking them up here, and
takes from the console only these lines or the start of one (what the
speaker has said so far of it).
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent / 'script'
SOURCE = 'en'

# What a listener's language may be called, to the name of its file.
_ALIASES = {'zh-cn': 'zh', 'zh-hans': 'zh', 'zh-sg': 'zh', 'zh-hant': 'zh-tw',
            'zh-hk': 'yue', 'zh-mo': 'yue', 'fil': 'tl'}


def _norm(text: str) -> str:
    return ' '.join(str(text or '').split())


@lru_cache(maxsize=1)
def script() -> tuple:
    """((lang, [line, ...]), ...), English first; every language as long."""
    langs = {p.stem: [line.strip() for line in p.read_text(encoding='utf-8').splitlines() if line.strip()]
             for p in sorted(SCRIPT_DIR.glob('*.txt'))}
    source = langs.pop(SOURCE)
    for lang, lines in langs.items():
        if len(lines) != len(source):
            raise ValueError(f'demo script {lang}.txt has {len(lines)} lines, en.txt {len(source)}')
    return ((SOURCE, source),) + tuple(sorted(langs.items()))


def lines() -> list:
    """The script's lines in English, in order."""
    return list(script()[0][1])


def languages() -> list:
    """Every language the script is written in, English first."""
    return [lang for lang, _ in script()]


@lru_cache(maxsize=1)
def _table() -> dict:
    source = script()[0][1]
    table = {}
    for lang, written in script()[1:]:
        for en, there in zip(source, written):
            table[(_norm(en), lang)] = there
    return table


def lang_of(lang: str) -> str:
    lang = (lang or '').strip().lower()
    return _ALIASES.get(lang, lang)


def translation(text: str, lang: str):
    """The written translation of a line of the script (or of several, one a
    row), or None for anything else."""
    lang = lang_of(lang)
    rows = str(text or '').split('\n')
    out = []
    for row in rows:
        if lang == SOURCE:
            if _norm(row) not in _sources():
                return None
            out.append(row.strip())
            continue
        found = _table().get((_norm(row), lang))
        if found is None:
            return None
        out.append(found)
    return '\n'.join(out)


@lru_cache(maxsize=1)
def _sources() -> frozenset:
    return frozenset(_norm(line) for line in script()[0][1])


def accepts(text: str, final: bool) -> bool:
    """Whether the console may say this: a line of the script, or (while it
    is being said) the start of one."""
    said = _norm(text)
    if not said:
        return False
    if final:
        return said in _sources()
    # While a line is being said it shows whole words only, so a half-line
    # cannot be cut where it means something else ("God lo" of "God loves").
    return any(line == said or line.startswith(said + ' ') for line in _sources())
