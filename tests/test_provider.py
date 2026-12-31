# Copyright (c) 2025 Bytedance Ltd. and/or its affiliates
# Copyright (c) 2025-2026 DeerFlow Authors
# Copyright (c) 2026 Render
# SPDX-License-Identifier: MIT

"""Provider configuration and lifecycle, driven through the real Render SDK."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time

import pytest
from conftest import OPTIONS, USE
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.reflection import resolve_class
from deerflow.sandbox.sandbox_provider import SandboxProvider
from render.sandbox import SandboxNotRunningError

from deerflow_extension_render_sandbox import install
from deerflow_extension_render_sandbox import provider as provider_module
from deerflow_extension_render_sandbox.provider import RenderSandboxProvider

# ── packaging and configuration ─────────────────────────────────────────


def test_install_registers_nothing():
    assert install(object(), {}) is None


def test_host_resolves_the_provider_as_isolated():
    cls = resolve_class(USE, SandboxProvider)
    assert cls is provider_module.RenderSandboxProvider
    assert cls.supports_isolated_bash is True


def test_entry_point_does_not_import_the_harness_or_sdk():
    code = "import sys, deerflow_extension_render_sandbox; print([m for m in ('deerflow', 'render') if m in sys.modules])"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "[]"


def test_all_options_reach_the_api(api, make_provider):
    provider = make_provider(
        image="my-image",
        environment={"PYTHONUNBUFFERED": "1"},
        options={**OPTIONS, "plan": "2c-4g", "sandbox_group_id": "sbg-1", "network_policy": "deny-all", "max_duration": 900},
    )
    sid = provider.acquire("t", user_id="u")
    created = api.created[0]
    assert created["ownerId"] == "tea-test"
    assert created["name"] == f"deer-flow-{sid}"
    assert created["plan"] == "2c-4g"
    assert created["sandboxGroupId"] == "sbg-1"
    assert created["networkPolicy"]["type"] == "deny-all"
    assert created["timeoutSeconds"] == 900
    assert created["env"] == {"PYTHONUNBUFFERED": "1"}
    assert "my-image" in created.values()
    assert api.auth == {"Bearer rnd_test"} and api.owners == {"tea-test"}


@pytest.mark.parametrize(("options", "expected"), [({}, provider_module.DEFAULT_MAX_DURATION), ({"max_duration": 0}, None)])
def test_default_and_zero_max_duration(api, make_provider, options, expected):
    make_provider(options={**OPTIONS, **options}).acquire("t", user_id="u")
    assert api.created[0].get("timeoutSeconds") == expected


def test_credentials_fall_back_to_the_environment(api, make_provider, monkeypatch):
    monkeypatch.setenv("RENDER_API_KEY", "rnd_env")
    monkeypatch.setenv("RENDER_WORKSPACE_ID", "tea-env")
    make_provider(options={}).acquire("t", user_id="u")
    assert api.auth == {"Bearer rnd_env"} and api.owners == {"tea-env"}


@pytest.mark.parametrize(
    ("sandbox", "message"),
    [
        ({"options": {**OPTIONS, "max_durations": 1}}, "max_durations"),
        ({"options": {}, "api_key": "rnd_test"}, "sandbox.options: api_key"),
        ({"options": {**OPTIONS, "network_policy": {"type": "deny-all"}}}, "network_policy"),
        ({"environment": {"bad-key": "x"}}, "bad-key"),
    ],
)
def test_invalid_configuration_fails_at_construction(make_provider, sandbox, message):
    with pytest.raises(ValueError, match=message) as error:
        make_provider(**sandbox)
    assert "rnd_test" not in str(error.value)


def test_config_schema_accepts_options():
    assert SandboxConfig(use=USE, options=OPTIONS).options == OPTIONS


# ── lifecycle ───────────────────────────────────────────────────────────


def test_acquire_bootstraps_and_reuses(api, make_provider):
    provider = make_provider()
    sid = provider.acquire("t", user_id="u")
    assert {p.name for p in api.path("sbx-1", "/mnt/user-data").iterdir()} == {"workspace", "uploads", "outputs"}
    assert provider.acquire("t", user_id="u") == sid
    assert provider.acquire("t", user_id="other") != sid
    assert len(api.created) == 2


def test_release_parks_and_reacquire_reclaims(api, make_provider):
    provider = make_provider()
    sid = provider.acquire("t", user_id="u")
    provider.release(sid)
    assert provider.get(sid) is None
    assert provider.acquire("t", user_id="u") == sid
    assert len(api.created) == 1 and api.terminated == []


def test_dead_warm_sandbox_is_replaced(api, make_provider):
    provider = make_provider()
    sid = provider.acquire("t", user_id="u")
    provider.release(sid)
    api.statuses["sbx-1"] = "terminated"
    assert provider.acquire("t", user_id="u") == sid
    assert provider.get(sid).remote_id == "sbx-2"


def test_replica_cap_evicts_the_oldest_warm_sandbox(api, make_provider):
    provider = make_provider(replicas=2)
    for thread in ("a", "b"):
        provider.release(provider.acquire(thread, user_id="u"))
    provider.acquire("c", user_id="u")
    assert api.terminated == ["sbx-1"]


def test_readiness_failure_terminates_the_new_sandbox(api, make_provider):
    api.next_status = "errored"
    with pytest.raises(SandboxNotRunningError):
        make_provider().acquire("t", user_id="u")
    assert api.terminated == ["sbx-1"]


def test_ended_sandbox_is_evicted_and_recreated(api, make_provider):
    provider = make_provider()
    sid = provider.acquire("t", user_id="u")
    api.statuses["sbx-1"] = "terminated"
    provider.get(sid).execute_command("x")
    assert provider.get(sid) is None
    provider.acquire("t", user_id="u")
    assert provider.get(sid).remote_id == "sbx-2"


def test_failed_termination_is_retried(api, make_provider):
    provider = make_provider()
    provider.acquire("t", user_id="u")
    api.intercept = lambda request: api.error(503, "unavailable")
    with pytest.raises(RuntimeError, match="incomplete"):
        provider.shutdown()
    api.intercept = lambda request: None
    provider.shutdown()
    assert api.terminated == ["sbx-1"]


def test_failed_termination_is_retried_without_an_idle_timeout(api, make_provider, monkeypatch):
    monkeypatch.setattr(RenderSandboxProvider, "IDLE_CHECK_INTERVAL", 0.05)
    provider = make_provider(replicas=1, idle_timeout=0)
    provider.release(provider.acquire("a", user_id="u"))
    refused = threading.Event()

    def refuse_once(request):
        if request.url.path.endswith("/terminate") and not refused.is_set():
            refused.set()
            return api.error(503, "unavailable")
        return None

    api.intercept = refuse_once
    provider.release(provider.acquire("b", user_id="u"))
    deadline = time.monotonic() + 5
    while not api.terminated and time.monotonic() < deadline:
        time.sleep(0.01)
    assert refused.is_set()
    # Only the failed termination is retried; the warm sandbox never expires.
    time.sleep(0.2)
    assert api.terminated == ["sbx-1"]


def test_shutdown_terminates_active_and_warm(api, make_provider):
    provider = make_provider()
    provider.release(provider.acquire("a", user_id="u"))
    provider.acquire("b", user_id="u")
    provider.shutdown()
    assert sorted(api.terminated) == ["sbx-1", "sbx-2"]
    with pytest.raises(RuntimeError):
        provider.acquire("c", user_id="u")


def test_acquire_async_keeps_the_sdk_off_the_event_loop(api, make_provider):
    """Cold creation and warm reclaim both send every request from a worker thread."""
    provider = make_provider()
    threads: set[int] = set()

    def record(request):
        threads.add(threading.get_ident())

    api.intercept = record

    async def run() -> int:
        first, second = await asyncio.gather(*(provider.acquire_async("t", user_id="u") for _ in range(2)))
        assert first == second and len(api.created) == 1
        assert threads
        cold = len(api.commands)
        provider.release(first)
        assert await provider.acquire_async("t", user_id="u") == first
        assert len(api.commands) > cold and len(api.created) == 1
        return threading.get_ident()

    assert asyncio.run(run()) not in threads
