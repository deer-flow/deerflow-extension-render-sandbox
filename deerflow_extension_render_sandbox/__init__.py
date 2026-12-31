# Copyright (c) 2026 Render
# SPDX-License-Identifier: MIT

"""Render Sandboxes provider for DeerFlow.

Select it in ``config.yaml`` with
``sandbox.use: deerflow_extension_render_sandbox:RenderSandboxProvider``.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from deerflow_extension_api import extension

if TYPE_CHECKING:
    from .provider import RenderSandboxProvider
    from .sandbox import RenderSandbox

__all__ = ["RenderSandbox", "RenderSandboxProvider", "install"]

_EXPORTS = {"RenderSandbox": ".sandbox", "RenderSandboxProvider": ".provider"}


@extension(api="0.2.0", name="render-sandbox")
def install(registry, config):
    """Register nothing: DeerFlow loads the provider through ``sandbox.use``."""


def __getattr__(name: str) -> Any:
    # Lazy, so loading the extension entry point imports neither the DeerFlow
    # harness nor the Render SDK.
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(_EXPORTS[name], __name__), name)
    globals()[name] = value
    return value
