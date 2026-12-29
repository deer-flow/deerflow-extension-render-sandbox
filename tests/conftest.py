# Copyright (c) 2026 Render
# SPDX-License-Identifier: MIT

from __future__ import annotations

import sys
from pathlib import Path

import httpx2
import pytest

sys.path.insert(0, str(Path(__file__).parent))

from deerflow.config.sandbox_config import SandboxConfig  # noqa: E402
from fake_render import FakeRender  # noqa: E402

from deerflow_extension_render_sandbox import provider as provider_module  # noqa: E402

USE = "deerflow_extension_render_sandbox:RenderSandboxProvider"
OPTIONS = {"api_key": "rnd_test", "workspace_id": "tea-test"}


@pytest.fixture
def api(tmp_path, monkeypatch) -> FakeRender:
    """Route every request the Render SDK sends to a fake API."""
    for name in ("RENDER_API_KEY", "RENDER_WORKSPACE_ID", "RENDER_REGION", "RENDER_USE_LOCAL_DEV", "RENDER_LOCAL_DEV_URL"):
        monkeypatch.delenv(name, raising=False)
    fake = FakeRender(tmp_path / "sandboxes")
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda self, request: fake.handle(request))
    return fake


@pytest.fixture
def make_provider(monkeypatch):
    """Build providers from a real SandboxConfig and shut them down afterwards."""
    providers = []
    monkeypatch.setattr(provider_module.atexit, "register", lambda fn: None)

    def make(**sandbox):
        sandbox = {"use": USE, "idle_timeout": 0, "options": OPTIONS, **sandbox}
        config = type("Config", (), {"sandbox": SandboxConfig(**sandbox)})()
        monkeypatch.setattr(provider_module, "get_app_config", lambda: config)
        provider = provider_module.RenderSandboxProvider()
        providers.append(provider)
        return provider

    yield make
    for provider in providers:
        provider.shutdown()
