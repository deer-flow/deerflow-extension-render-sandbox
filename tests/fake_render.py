# Copyright (c) 2026 Render
# SPDX-License-Identifier: MIT

"""A fake Render API below the real SDK, at its HTTP transport.

The real ``render`` client builds every request and parses every response. Each
fake sandbox is a local directory: exec runs the command in local bash with the
sandbox paths rewritten into that directory, so the adapter's shell scripts are
executed for real.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import parse_qs

import httpx2

API_HOST = "api.render.com"
PROXY_HOST = "proxy.render.test"


def sse(name: str, payload: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode()


def stdout(data: str) -> bytes:
    return sse("output", {"stream": "stdout", "data": data})


class _Stream(httpx2.SyncByteStream):
    """A response body produced as it is read, recording when it is closed."""

    def __init__(self, chunks: Iterator[bytes], on_close: Callable[[], None]) -> None:
        self._chunks = chunks
        self._on_close = on_close

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks

    def close(self) -> None:
        self._on_close()


class FakeRender:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.created: list[dict] = []
        self.statuses: dict[str, str] = {}
        self.terminated: list[str] = []
        self.commands: list[str] = []
        self.auth: set[str] = set()
        self.owners: set[str] = set()
        self.streams_closed = 0
        # Status every new sandbox reports after creation.
        self.next_status = "running"
        # Return a response to override a request, or None for the default.
        self.intercept: Callable[[httpx2.Request], httpx2.Response | None] = lambda request: None
        # Body chunks to serve instead of running the command.
        self.exec_body: Callable[[str], Iterator[bytes]] | None = None

    # ── sandbox filesystem ──────────────────────────────────────────────

    def path(self, sandbox_id: str, remote: str) -> Path:
        return self.root / sandbox_id / remote.lstrip("/")

    def staged(self, sandbox_id: str) -> list[str]:
        return [p.name for p in (self.root / sandbox_id / "tmp").iterdir()]

    def add_sandbox(self, sandbox_id: str, status: str = "running") -> None:
        for name in ("tmp", "mnt/user-data"):
            (self.root / sandbox_id / name).mkdir(parents=True)
        self.statuses[sandbox_id] = status

    # ── HTTP ────────────────────────────────────────────────────────────

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        overridden = self.intercept(request)
        if overridden is not None:
            return overridden
        parts = request.url.path.strip("/").split("/")
        if request.url.host == PROXY_HOST:
            return self._proxy(request, parts)
        assert request.url.host == API_HOST, request.url
        self.auth.add(request.headers["authorization"])
        assert parts[:2] == ["v1", "sandboxes"], request.url
        if len(parts) == 2 and request.method == "POST":
            return self._create(json.loads(request.content))
        self.owners.add(parse_qs(request.url.query.decode())["ownerId"][0])
        sandbox_id, rest = parts[2], parts[3:]
        if sandbox_id not in self.statuses:
            return self.error(404, "not_found")
        if not rest:
            return httpx2.Response(200, json=self._detail(sandbox_id))
        if rest == ["terminate"]:
            self.statuses[sandbox_id] = "terminated"
            self.terminated.append(sandbox_id)
            return httpx2.Response(204)
        # /runs/{operation}/token and /files/{operation}/token
        assert rest[0] in {"runs", "files"} and rest[2] == "token", request.url
        if self.statuses[sandbox_id] in {"terminated", "errored"}:
            return self.error(409, "sandbox_not_running")
        method = {"stream": "POST", "upload": "PUT", "download": "GET"}[rest[1]]
        uri = httpx2.URL(f"https://{PROXY_HOST}/{sandbox_id}/{rest[1]}", params={"path": request.url.params.get("path", "")})
        return httpx2.Response(200, json={"token": "data-plane", "uri": str(uri), "method": method})

    @staticmethod
    def error(status: int, code: str) -> httpx2.Response:
        return httpx2.Response(status, json={"code": code, "message": code})

    def _create(self, body: dict) -> httpx2.Response:
        sandbox_id = f"sbx-{len(self.created) + 1}"
        self.created.append(body)
        self.add_sandbox(sandbox_id, self.next_status)
        return httpx2.Response(201, json={**self._detail(sandbox_id), "status": "creating"})

    def _detail(self, sandbox_id: str) -> dict:
        return {
            "id": sandbox_id,
            "status": self.statuses[sandbox_id],
            "plan": "1c-2g",
            "networkPolicy": {"type": "allow-all"},
            "region": "oregon",
            "timeoutSeconds": 14400,
            "idleTimeoutSeconds": 900,
            "createdAt": "2026-01-01T00:00:00Z",
        }

    def _proxy(self, request: httpx2.Request, parts: list[str]) -> httpx2.Response:
        assert request.headers["authorization"] == "Bearer data-plane"
        sandbox_id, operation = parts
        if operation == "stream":
            return self._exec(sandbox_id, json.loads(request.content)["command"])
        path = self.path(sandbox_id, request.url.params["path"])
        if operation == "upload":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(request.read())
            return httpx2.Response(204)
        if path.is_dir():
            archive = subprocess.run(["tar", "-cf", "-", "-C", str(path), "."], check=True, capture_output=True).stdout
            return httpx2.Response(200, content=archive, headers={"content-type": "application/x-tar"})
        if not path.exists():
            return self.error(404, "file_not_found")
        return httpx2.Response(200, content=path.read_bytes(), headers={"content-type": "application/octet-stream"})

    def _exec(self, sandbox_id: str, command: str) -> httpx2.Response:
        self.commands.append(command)
        chunks = self.exec_body(command) if self.exec_body else self._run(sandbox_id, command)

        def closed() -> None:
            self.streams_closed += 1

        return httpx2.Response(200, stream=_Stream(chunks, closed), headers={"content-type": "text/event-stream"})

    def _run(self, sandbox_id: str, command: str) -> Iterator[bytes]:
        base = str(self.root / sandbox_id)
        for prefix in ("/mnt/user-data", "/tmp/.deerflow"):
            command = command.replace(prefix, base + prefix)
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, cwd=base)
        yield b": keep-alive\n\n"
        for name in ("stdout", "stderr"):
            data = getattr(done, name).replace(base, "")
            if data:
                yield sse("output", {"stream": name, "data": data})
        yield sse("exit", {"exit_code": done.returncode})
