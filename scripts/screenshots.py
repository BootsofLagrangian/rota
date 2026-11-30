"""Regenerate the demo screenshots in docs/: `uv run python scripts/screenshots.py docs` (150x42, 80x24, 300x44 with Pulse)."""

import asyncio
import sys
import tempfile
from pathlib import Path

from rota.engine.monitor import Monitor
from rota.providers.demo import providers, seed_history
from rota.ui import MonitorApp

OUT = Path(sys.argv[1])
SIZES = {
    "board-demo": (150, 42),
    "board-demo-80x24": (80, 24),
    "board-demo-60x20": (60, 20),
    "board-demo-pulse": (300, 44),
}


async def shoot(name, size):
    with tempfile.TemporaryDirectory() as tmp:
        monitor = Monitor(providers(), Path(tmp), ledger=False)
        seed_history(monitor)
        app = MonitorApp(monitor, demo=True)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause(0.5)
            svg = app.export_screenshot(title="rota --demo")
            (OUT / f"{name}.svg").write_text(svg)


async def main():
    for name, size in SIZES.items():
        await shoot(name, size)


asyncio.run(main())
