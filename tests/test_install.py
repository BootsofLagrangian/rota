"""scripts/install-local.sh never removes a release that an open board runs from."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_install_keeps_the_release_a_running_board_uses(tmp_path):
    repo, home = tmp_path / "repo", tmp_path / "home"
    (repo / "scripts").mkdir(parents=True)
    (repo / "build/dist/rota").mkdir(parents=True)
    script = shutil.copy(Path(__file__).parent.parent / "scripts/install-local.sh", repo / "scripts")
    new = repo / "build/dist/rota/rota"
    new.write_text("#!/bin/sh\necho rota test\n")
    new.chmod(0o755)
    releases = home / ".local/lib/rota-releases"
    for age in range(5):  # r0 is the oldest
        release = releases / f"r{age}"
        release.mkdir(parents=True)
        shutil.copy(shutil.which("bash"), release / "rota")
        os.utime(release, (1_000_000 + age, 1_000_000 + age))
    board = subprocess.Popen([releases / "r0" / "rota", "-c", "read x"], stdin=subprocess.PIPE)
    try:
        env = {**os.environ, "HOME": str(home)}
        done = subprocess.run(["bash", script], env=env, capture_output=True, text=True, timeout=30)
    finally:
        still_open = board.poll() is None
        board.kill()
        board.communicate()
    assert still_open and done.returncode == 0, done.stderr
    left = {p.name for p in releases.iterdir()}
    assert {"r0", "r3", "r4"} < left and not {"r1", "r2"} & left and len(left) == 4
