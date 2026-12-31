# deerflow-extension-render-sandbox

Runs each [DeerFlow](https://github.com/bytedance/deer-flow) sandbox as a
[Render sandbox](https://render.com/docs/sandboxes): an isolated VM with its own
kernel, created through Render's API.

This package is not on PyPI yet. It needs a DeerFlow host with
`deerflow.sandbox.warm_pool` and `sandbox.options`. DeerFlow 2.2.0 does not
have them; CI pins the development host it is tested against.

## Install

From `backend/` in a DeerFlow checkout:

```bash
uv run --frozen --no-group extensions deerflow extensions install \
  "git+https://github.com/deer-flow/deerflow-extension-render-sandbox" --yes
```

Installing the package does not change the sandbox DeerFlow uses. Select the
provider in `config.yaml`:

```yaml
sandbox:
  use: deerflow_extension_render_sandbox:RenderSandboxProvider
  image: my-image                 # optional; Render base image when omitted
  replicas: 3                     # active + warm sandbox cap per gateway process
  idle_timeout: 600               # warm sandbox idle seconds before terminate; 0 disables
  environment:                    # exported before every command
    PYTHONUNBUFFERED: "1"
  options:
    api_key: $RENDER_API_KEY      # falls back to the RENDER_API_KEY env var
    workspace_id: tea-...         # falls back to the RENDER_WORKSPACE_ID env var
    plan: 1c-2g                   # optional; Render default when omitted
    sandbox_group_id: sbg-...     # optional; workspace default group when omitted
    network_policy: deny-all      # optional; workspace default policy when omitted
    max_duration: 14400           # sandbox lifetime in seconds; 0 uses Render's default
```

Unknown keys under `options`, and Render settings left directly under `sandbox`,
are rejected at startup.

Create the API key in the Render Dashboard under **Account Settings → API Keys**.
A key scoped to sandboxes limits what a prompt-injected agent could do with a
leaked Gateway credential. The workspace ID (`tea-...`) is on the workspace's
settings page. Render bills for sandboxes while they run, including warm ones.

## Behavior

**Lifecycle.** The provider keeps one sandbox per user and thread. After each
agent turn it goes into an in-process warm pool, and the thread's next turn
reclaims it after a health check. If the sandbox has ended, the next acquire
creates a new one. Files do not survive that.

**Commands.** Render's exec API takes neither environment variables nor a
timeout, so the adapter exports the environment and wraps the command in
coreutils `timeout`. A timed-out command keeps its partial output and reports
`Exit Code: 124`. A background process that leaves the process group
(`setsid cmd &`) can hold the stream open, so the adapter also stops reading 30
seconds after the timeout and its kill grace. Commands are never retried,
because they may not be idempotent. Commands that DeerFlow runs without a
timeout have no such bound. The adapter's own scripts, such as searches and
download staging, fail after 120 seconds.

**Custom images.** An image needs bash, coreutils, `find` and GNU grep
with `-P` support.

**Regex search.** `grep` patterns run as Perl-compatible regexes. A Python-only
construct that `grep -P` rejects returns an invalid-pattern error.

**Files.** Downloads are capped inside the sandbox before they are copied out.
Appends are concatenated inside the sandbox.

**Not supported yet.** The provider does not sync uploads from the Gateway into
the sandbox, or mirror outputs back for previews. Read outputs with `read_file`
or `download_file`.

## Develop

Install this package and `pytest` into a DeerFlow backend environment, then run
from this directory:

```bash
python -m pytest tests -q
```

These tests use the real Render SDK against a fake API and need no credentials.
The live test creates one billable sandbox and terminates it:

```bash
DEER_FLOW_RUN_LIVE_TESTS=1 RENDER_API_KEY=rnd_... RENDER_WORKSPACE_ID=tea-... \
  python -m pytest tests/test_live.py -q
```

## License

MIT. The provider was first written for DeerFlow and keeps its copyright
notices; see [LICENSE](LICENSE).
