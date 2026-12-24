"""Terminal input that is not text must not end the board.

Textual 8.2 decodes everything the terminal sends as strict UTF-8 and dies on the first byte that is not
(`UnicodeDecodeError … byte 0x8a in position 4`, seen 2026-12-24). The bytes are legacy X10 mouse reports,
`ESC [ M` plus button, column and row as raw bytes, which stop being ASCII from column 96 on. A terminal sends them
while mouse reporting is on and the SGR form is not: Textual switches the two on one after the other, so moving the
mouse during start-up is enough. The position is worthless by then, so the report is dropped.
"""

from __future__ import annotations

import codecs
import re
import sys

_X10 = re.compile(rb"\x1b\[M[\x00-\xff]{3}", re.S)
_X10_CUT = re.compile(rb"\x1b\[M[\x00-\xff]{0,2}\Z", re.S)  # the rest comes with the next read


class InputDecoder:
    """What Textual expects of an incremental UTF-8 decoder, minus the crash."""

    def __init__(self, errors: str = "ignore"):
        self._text = codecs.getincrementaldecoder("utf-8")(errors)
        self._held = b""

    def decode(self, data: bytes, final: bool = False) -> str:
        data = _X10.sub(b"", self._held + data)
        cut = None if final else _X10_CUT.search(data)
        self._held = data[cut.start() :] if cut else b""
        return self._text.decode(data[: cut.start()] if cut else data, final)


def install() -> None:
    """Give Textual's terminal drivers this decoder. They look the factory up by name when input starts."""
    if sys.platform == "win32":
        return  # reads key events, not bytes
    from textual.drivers import linux_driver, linux_inline_driver

    for module in (linux_driver, linux_inline_driver):
        module.getincrementaldecoder = lambda encoding: InputDecoder
