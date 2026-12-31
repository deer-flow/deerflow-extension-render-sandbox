# Copyright (c) 2026 Render
# SPDX-License-Identifier: MIT

"""Opt-in test against a real, billable Render sandbox."""

from __future__ import annotations

import os

import pytest

ROOT = "/mnt/user-data"


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("DEER_FLOW_RUN_LIVE_TESTS") != "1", reason="set DEER_FLOW_RUN_LIVE_TESTS=1 to run live tests")
@pytest.mark.skipif(not (os.environ.get("RENDER_API_KEY") and os.environ.get("RENDER_WORKSPACE_ID")), reason="needs RENDER_API_KEY and RENDER_WORKSPACE_ID")
def test_real_sandbox(make_provider):
    provider = make_provider(options={"max_duration": 900})
    sid = provider.acquire("live-thread", user_id="live-user")
    box = provider.get(sid)
    assert box.execute_command("echo $HELLO", env={"HELLO": "world"}).strip() == "world"
    assert "Exit Code: 124" in box.execute_command("sleep 30", timeout=2)
    box.write_file(f"{ROOT}/workspace/a.txt", "one\n")
    box.write_file(f"{ROOT}/workspace/a.txt", "two\n", append=True)
    assert box.read_file(f"{ROOT}/workspace/a.txt") == "one\ntwo\n"
    box.update_file(f"{ROOT}/outputs/b.bin", bytes(range(256)))
    assert box.download_file(f"{ROOT}/outputs/b.bin") == bytes(range(256))
    assert f"{ROOT}/workspace/a.txt" in box.list_dir(f"{ROOT}/workspace")
    assert box.glob(ROOT, "**/*.txt")[0] == [f"{ROOT}/workspace/a.txt"]
    assert [m.line_number for m in box.grep(f"{ROOT}/workspace", "two")[0]] == [2]
    # The sandbox-side filters keep unrelated files out of the result cap.
    box.execute_command(f"mkdir {ROOT}/many && cd {ROOT}/many && for i in $(seq 200); do echo needle > $i.js; done")
    box.write_file(f"{ROOT}/outputs/report:2026.md", "needle\n")
    assert box.glob(ROOT, "**/*.md", max_results=1) == ([f"{ROOT}/outputs/report:2026.md"], False)
    assert [(m.path, m.line_number) for m in box.grep(ROOT, "needle", glob="*.md", max_results=1)[0]] == [(f"{ROOT}/outputs/report:2026.md", 1)]
    box.write_file(f"{ROOT}/workspace/digits.txt", "ddd\n123\n")
    assert [m.line for m in box.grep(f"{ROOT}/workspace/digits.txt", r"^\d+$")[0]] == ["123"]
    provider.release(sid)
    assert provider.acquire("live-thread", user_id="live-user") == sid
