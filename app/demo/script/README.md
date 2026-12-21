# The demo edition's sermon

`en.txt` is what the console says, one line per line. Every other file is the
same sermon in one language a listener can choose, written beforehand: line
*n* of `zh.txt` is the translation of line *n* of `en.txt`, and so on. The
demo edition shows these and nothing else (`app/demo/__init__.py`).

To change a line, change it in `en.txt` and in every other file at the same
place; `tests/unit/test_demo.py` fails if any file has a different number of
lines, still has an English line, or a listener's language has no file.

Written for the demo by the author of this code, not by native speakers. The
Samoan (`sm`), Tongan (`to`), Māori (`mi`), Tamil (`ta`) and Tagalog (`tl`)
most need a native speaker's reading before the demo is shown to speakers of
those languages.
