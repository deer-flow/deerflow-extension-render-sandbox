# Copyright (c) 2025 Bytedance Ltd. and/or its affiliates
# Copyright (c) 2025-2026 DeerFlow Authors
# Copyright (c) 2026 Render
# SPDX-License-Identifier: MIT

"""The sandbox adapter, driven through the real Render SDK."""

from __future__ import annotations

import errno
import os
import re
import tempfile
import threading
import time
import warnings

import httpx2
import pytest
from deerflow.sandbox.download import DEFAULT_DOWNLOAD_LIMIT
from deerflow.sandbox.read_failure import ReadFailureText
from deerflow.sandbox.search import path_matches, should_ignore_path_under_root
from fake_render import PROXY_HOST, sse, stdout
from render import Render
from render.client.errors import RenderError
from render.sandbox import SandboxNotFoundError

from deerflow_extension_render_sandbox import sandbox as sandbox_module
from deerflow_extension_render_sandbox.sandbox import RenderSandbox, _build_command

ROOT = "/mnt/user-data"
SBX = "sbx-test"


@pytest.fixture
def evictions() -> list[str]:
    return []


@pytest.fixture
def box(api, evictions) -> RenderSandbox:
    api.add_sandbox(SBX)
    client = Render(token="rnd_test", owner_id="tea-test").sandboxes
    return RenderSandbox("sb", client, SBX, default_env={"A": "1", "B": "2"}, on_terminal_failure=lambda sid, reason: evictions.append(sid))


@pytest.fixture
def short_watchdog(monkeypatch):
    monkeypatch.setattr(sandbox_module, "_KILL_GRACE_SECONDS", 0)
    monkeypatch.setattr(sandbox_module, "_WATCHDOG_SLACK_SECONDS", 0.2)


def wait_for(condition, seconds: float = 5) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


# ── execute_command ─────────────────────────────────────────────────────


def test_build_command_exports_quoted_env_and_wraps_timeout():
    lines = _build_command("echo $A", {"A": "x y'z"}, 2.5).split("\n")
    assert lines == ["export A='x y'\"'\"'z'", "exec timeout -k 5s 3s bash -c 'echo $A'"]
    assert _build_command("ls", None, None) == "ls"


def test_env_layers_call_over_default(box):
    assert box.execute_command('printf "%s %s" "$A" "$B"', env={"B": "it's $HOME"}) == "1 it's $HOME"
    assert box.execute_command('printf %s "$B"', timeout=5) == "2"
    with pytest.raises(ValueError):
        box.execute_command("echo", env={"bad-key": "x"})


def test_streams_and_exit_codes_are_formatted(box):
    assert box.execute_command("printf out; printf err >&2; exit 2") == "out\nerr\nExit Code: 2"
    assert box.execute_command("exit 1") == "Command exited with code 1"
    assert box.execute_command("true") == "(no output)"


def test_timeout_keeps_partial_output(box):
    assert box.execute_command("printf partial; sleep 9", timeout=1) == "partial\nError: command timed out\nExit Code: 124"
    # Without a timeout, exit 124 is the command's own exit code.
    assert box.execute_command("exit 124") == "Command exited with code 124"


def test_transport_error_is_returned_and_does_not_evict(box, api, evictions):
    def drop(request):
        raise httpx2.ReadTimeout("read timed out", request=request)

    api.intercept = drop
    assert "read timed out" in box.execute_command("x")
    assert evictions == []


@pytest.mark.parametrize("status", ["terminated", "errored"])
def test_ended_sandbox_is_evicted(box, api, evictions, status):
    api.statuses[SBX] = status
    assert box.execute_command("x").startswith("Error:")
    assert evictions == ["sb"]


def test_missing_sandbox_is_evicted_on_copy(box, api, evictions):
    del api.statuses[SBX]
    with pytest.raises(SandboxNotFoundError):
        box.write_file(f"{ROOT}/a", "x")
    assert evictions == ["sb"]


# ── exec watchdog ───────────────────────────────────────────────────────


def test_watchdog_returns_partial_output_when_stream_never_ends(box, api, short_watchdog):
    release = threading.Event()

    def body(command):
        yield stdout("partial")
        release.wait(10)

    api.exec_body = body
    started = time.monotonic()
    try:
        assert box.execute_command("setsid sleep 999 &", timeout=0.1) == "partial\nError: command timed out\nExit Code: 124"
    finally:
        release.set()
    assert time.monotonic() - started < 5


def test_watchdog_expires_under_steady_output_and_then_closes_the_stream(box, api, short_watchdog):
    produced = 0
    give_up = time.monotonic() + 10

    def body(command):
        nonlocal produced
        while time.monotonic() < give_up:
            produced += 1
            yield stdout("x")

    api.exec_body = body
    started = time.monotonic()
    assert box.execute_command("yes", timeout=0.1).endswith("Error: command timed out\nExit Code: 124")
    assert time.monotonic() - started < 5
    # The abandoned stream is closed, not read to its end into a queue.
    assert wait_for(lambda: api.streams_closed == 1)
    settled = produced
    time.sleep(0.05)
    assert produced == settled


def test_deadline_applies_while_output_is_queued():
    def events():
        for _ in range(100_000):
            yield "x"

    seen = []
    for event in sandbox_module._bounded_events(events(), 0.1):
        seen.append(event)
        time.sleep(0.01)  # Slower than the producer, so the queue is never empty.
    assert seen[-1] is sandbox_module._WATCHDOG_EXPIRED
    assert len(seen) < 100


def test_stream_error_with_timeout_reaches_the_caller(box, api):
    api.exec_body = lambda command: iter([stdout("x"), sse("error", {"status": 500, "message": "agent failed"})])
    assert "agent failed" in box.execute_command("x", timeout=5)


# ── close ───────────────────────────────────────────────────────────────


def test_close_failure_stays_retryable_and_close_is_idempotent(box, api):
    api.intercept = lambda request: api.error(503, "unavailable")
    with pytest.raises(RenderError):
        box.close()
    assert not box.is_closed
    api.intercept = lambda request: None
    box.close()
    box.close()
    assert api.terminated == [SBX]
    assert box.execute_command("x") == "Error: sandbox has been closed"


def test_close_treats_missing_sandbox_as_gone(box, api):
    del api.statuses[SBX]
    box.close()
    assert box.is_closed


# ── files ───────────────────────────────────────────────────────────────


def test_files_round_trip(box, api):
    box.write_file(f"{ROOT}/new/dir/a.txt", "héllo\n2\n3\n4")
    assert box.read_file(f"{ROOT}/new/dir/a.txt") == "héllo\n2\n3\n4"
    assert box.read_file(f"{ROOT}/new/dir/a.txt", start_line=2, end_line=3) == "2\n3"
    box.update_file(f"{ROOT}/b.bin", bytes(range(256)))
    assert api.path(SBX, f"{ROOT}/b.bin").read_bytes() == bytes(range(256))
    assert box.download_file(f"{ROOT}/b.bin") == bytes(range(256))


def test_read_failures_are_marked(box, api, evictions):
    api.path(SBX, f"{ROOT}/dir").mkdir()
    for name in ("missing", "dir"):
        result = box.read_file(f"{ROOT}/{name}")
        assert isinstance(result, ReadFailureText) and result.startswith("Error:")
    # A missing file is a 404 too, but the sandbox is still alive.
    assert evictions == []


def test_read_file_raises_on_non_utf8(box, api):
    api.path(SBX, f"{ROOT}/x").write_bytes(b"\xff\xfe")
    with pytest.raises(UnicodeDecodeError):
        box.read_file(f"{ROOT}/x")


def test_append_concatenates_and_cleans_staging(box, api):
    box.write_file(f"{ROOT}/log", "a")
    box.write_file(f"{ROOT}/log", "b", append=True)
    box.write_file(f"{ROOT}/sub/it's new", "c", append=True)
    assert api.path(SBX, f"{ROOT}/log").read_text() == "ab"
    assert api.path(SBX, f"{ROOT}/sub/it's new").read_text() == "c"
    assert api.staged(SBX) == []


def test_failed_append_cleans_staging(box, api):
    failed = []

    def fail_first_exec(request):
        if request.url.host == PROXY_HOST and request.url.path.endswith("/stream") and not failed:
            failed.append(api.staged(SBX))
            raise httpx2.ConnectError("reset", request=request)
        return None

    api.intercept = fail_first_exec
    with pytest.raises(RenderError):
        box.write_file(f"{ROOT}/log", "b", append=True)
    assert len(failed[0]) == 1  # The file had been uploaded when exec failed.
    assert api.staged(SBX) == []


def test_append_reports_a_script_failure(box, api):
    api.path(SBX, f"{ROOT}/dir").mkdir()
    with pytest.raises(OSError, match="append to"):
        box.write_file(f"{ROOT}/dir", "x", append=True)
    assert api.staged(SBX) == []


@pytest.mark.parametrize("size", [0, 4, 5, 9])
def test_download_cap(box, api, size):
    api.path(SBX, f"{ROOT}/f").write_bytes(b"x" * size)
    if size > 4:
        with pytest.raises(OSError) as error:
            box.download_file(f"{ROOT}/f", max_bytes=4)
        assert error.value.errno == errno.EFBIG
    else:
        assert box.download_file(f"{ROOT}/f", max_bytes=4) == b"x" * size
    assert any("head -c 5 " in command for command in api.commands)
    assert api.staged(SBX) == []


@pytest.mark.parametrize("max_bytes", [None, DEFAULT_DOWNLOAD_LIMIT + 1])
def test_caller_cannot_raise_the_download_ceiling(box, api, max_bytes):
    api.path(SBX, f"{ROOT}/f").touch()
    box.download_file(f"{ROOT}/f", max_bytes=max_bytes)
    assert any(f"head -c {DEFAULT_DOWNLOAD_LIMIT + 1} " in command for command in api.commands)


@pytest.mark.parametrize("name", ['a"b.png', "$(touch pwned).png", "a'b c.png"])
def test_download_treats_the_filename_as_data(box, api, name):
    with pytest.raises(OSError) as error:
        box.download_file(f"{ROOT}/{name}")
    assert error.value.errno == errno.ENOENT
    assert name in str(error.value.strerror)
    api.path(SBX, f"{ROOT}/{name}").write_bytes(b"png")
    assert box.download_file(f"{ROOT}/{name}") == b"png"
    assert not (api.root / SBX / "pwned").exists()


def test_paths_are_guarded(box):
    with pytest.raises(PermissionError):
        box.write_file(f"{ROOT}/../etc/passwd", "x")
    for path in ("/etc/passwd", f"{ROOT}/../etc/passwd"):
        with pytest.raises(PermissionError):
            box.download_file(path)


def test_local_staging_directories_are_removed(box, tmp_path, monkeypatch):
    local = tmp_path / "local"
    local.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(local))
    box.write_file(f"{ROOT}/z", "z")
    box.write_file(f"{ROOT}/z", "z", append=True)
    box.read_file(f"{ROOT}/z")
    box.download_file(f"{ROOT}/z")
    assert os.listdir(local) == []


# ── search ──────────────────────────────────────────────────────────────


def test_search(box):
    box.write_file(f"{ROOT}/src/app.py", "import os\nx = 'a.b'\n")
    box.write_file(f"{ROOT}/src/notes.txt", "axb\n")
    assert f"{ROOT}/src/app.py" in box.list_dir(ROOT)
    assert box.glob(ROOT, "**/*.py") == ([f"{ROOT}/src/app.py"], False)
    assert box.glob(ROOT, "**/*", max_results=1)[1] is True
    hits, truncated = box.grep(ROOT, "IMPORT")
    assert [(h.path, h.line_number, h.line) for h in hits] == [(f"{ROOT}/src/app.py", 1, "import os")] and not truncated
    assert box.grep(ROOT, "IMPORT", case_sensitive=True) == ([], False)
    assert {h.path for h in box.grep(ROOT, "a.b")[0]} == {f"{ROOT}/src/app.py", f"{ROOT}/src/notes.txt"}
    assert {h.path for h in box.grep(ROOT, "a.b", literal=True)[0]} == {f"{ROOT}/src/app.py"}
    assert {h.path for h in box.grep(ROOT, "a.b", glob="src/*.txt")[0]} == {f"{ROOT}/src/notes.txt"}


def test_unrelated_files_do_not_use_up_the_search_cap(box, api):
    for directory in ("aaa", "node_modules/pkg", "zzz"):
        for i in range(60):
            path = api.path(SBX, f"{ROOT}/{directory}/n{i}.js")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("needle\n")
    target = f"{ROOT}/mid/src/target.py"
    box.write_file(target, "needle\n")
    for pattern in ("target.py", "**/target.py", "mid/**/*.py", "mid/src/t?rget.[p]y", "*/*/*.py"):
        assert box.glob(ROOT, pattern, max_results=1) == ([target], False), pattern
        hits, truncated = box.grep(ROOT, "needle", glob=pattern, max_results=1)
        assert ([h.path for h in hits], truncated) == ([target], False), pattern
    # Ignored directories do not count either, and real truncation is reported.
    assert box.glob(ROOT, "node_modules/**/*.js", max_results=1) == ([], False)
    assert box.grep(ROOT, "needle", glob="*.js", max_results=1)[1] is True
    # An ignored name hides nothing when it is the search root itself.
    assert len(box.glob(f"{ROOT}/node_modules", "*.js")[0]) == 60


@pytest.mark.parametrize(
    "pattern",
    ["*", "**", "**/*", "a/**", "**/b/*", "a/*/c.txt", "?.txt", "é*", "[!a]*.txt", "[x", "a+(b).txt", "./a/x.txt", "*.log", "logs/*", "**/.env", "x.txt/**", "**/x.txt/**", "x.txt/**/**", "**/**"],
)
def test_sandbox_filter_never_drops_a_match(box, pattern):
    """Compare with DeerFlow's own matcher applied to the whole tree."""
    names = ["x.txt", "é.txt", "[x", "a+(b).txt", "a/x.txt", "a/b/c.txt", "a/b/d/c.txt", "logs/y.log", ".env", "build/x.txt", "a/$x|y.txt"]
    for name in names:
        box.write_file(f"{ROOT}/{name}", "needle\n")
    expected = {f"{ROOT}/{n}" for n in names if path_matches(pattern, n) and not should_ignore_path_under_root(f"{ROOT}/{n}", ROOT, glob=pattern, user_data=True)}
    assert set(box.glob(ROOT, pattern)[0]) == expected
    assert {h.path for h in box.grep(ROOT, "needle", glob=pattern)[0]} == expected


@pytest.mark.parametrize(
    "pattern",
    [r"^\d+$", r"\bfoo\b", r"a+?b", r"(?:x|y)z", r"foo(?=bar)", r"(?P<c>.)(?P=c)", r"^a{,2}$", r"^[[:alpha:]]+$", r"[]x]", r"\[\{,", r"\s\S\w", r"it's"],
)
def test_grep_reads_patterns_as_python_does(box, pattern):
    lines = ["ddd", "123", "foo", "foobar", "aab", "xz", "a", "aaa", "a{,2}", "lah:", "]", "[{,", "q rs", "it's"]
    box.write_file(f"{ROOT}/lines.txt", "\n".join(lines) + "\n")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)  # "[[" may change meaning.
        expected = [line for line in lines if re.search(pattern, line, re.IGNORECASE)]
        assert [h.line for h in box.grep(ROOT, pattern)[0]] == expected


def test_pattern_the_sandbox_grep_rejects_is_a_regex_error(box):
    box.write_file(f"{ROOT}/f.txt", "x\n")
    with pytest.raises(re.error, match="grep -P"):
        box.grep(ROOT, r"\u0041")


@pytest.mark.parametrize("name", ["report:2026.txt", "report:7:x.txt"])
def test_grep_keeps_colons_in_filenames(box, name):
    path = f"{ROOT}/outputs/{name}"
    box.write_file(path, "a\nkey: value\n")
    for root in (ROOT, path):
        assert [(h.path, h.line_number, h.line) for h in box.grep(root, "key", glob="*.txt")[0]] == [(path, 2, "key: value")]


@pytest.mark.parametrize(
    "op",
    [
        lambda b: b.list_dir(ROOT),
        lambda b: b.glob(ROOT, "*"),
        lambda b: b.grep(ROOT, "x"),
        lambda b: b.download_file(f"{ROOT}/f"),
        lambda b: b.write_file(f"{ROOT}/f", "x", append=True),
    ],
    ids=["list_dir", "glob", "grep", "download", "append"],
)
def test_stalled_internal_script_times_out(box, api, short_watchdog, monkeypatch, op):
    monkeypatch.setattr(sandbox_module, "_INTERNAL_TIMEOUT", 0.1)
    release = threading.Event()
    stalled = []

    def stall_first(command):
        if stalled:  # The cleanup command still works.
            yield from api._run(SBX, command)
            return
        stalled.append(command)
        release.wait(10)

    api.exec_body = stall_first
    started = time.monotonic()
    try:
        with pytest.raises(OSError, match="did not finish"):
            op(box)
    finally:
        release.set()
    assert time.monotonic() - started < 5
    assert api.staged(SBX) == []


@pytest.mark.parametrize("op", [lambda b, p: b.glob(p, "*"), lambda b, p: b.grep(p, "x")])
def test_search_missing_root_raises(box, op):
    with pytest.raises(FileNotFoundError):
        op(box, f"{ROOT}/missing")
