# Copyright (c) 2026 Render
# SPDX-License-Identifier: MIT

from deerflow_extension_api import extension


@extension(api="0.2.0", name="render-sandbox")
def install(registry, config):
    """Register this extension's contributions."""
