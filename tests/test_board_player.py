"""The DeskBuddy board's own stream player (host build) against the real view.

Optional: set BOARD_PLAYER to a binary that takes "<url> <milliseconds>" and prints the
firmware's statistics; the board code itself lives in the DeskBuddy project.
"""
import asyncio
import json
import os

import pytest

PLAYER = os.environ.get("BOARD_PLAYER")


@pytest.mark.skipif(not PLAYER, reason="BOARD_PLAYER not set")
@pytest.mark.parametrize("gap", [1.5, 7, 11])
async def test_board_plays_the_view(rig, gap, tmp_path):
    rig.device.faults = [{"gap": gap}]
    video = await rig.start_live(seconds=int(gap) + 8)
    url = str(rig.client.make_url(video["path"]))
    env = {**os.environ, "ASAN_OPTIONS": "detect_leaks=0"}
    proc = await asyncio.create_subprocess_exec(
        PLAYER, url, str((int(gap) + 12) * 1000), stdout=asyncio.subprocess.PIPE, cwd=tmp_path, env=env
    )
    out = (await proc.communicate())[0].decode()
    print(out)
    stats = json.loads(out.rsplit("end ", 1)[1])
    assert proc.returncode == 0
    assert stats["frames_shown"] > 40 and stats["bad_frames"] == 0
