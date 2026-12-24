# Importing tools into agos

agos finds tools by itself. A tool placed in the tools directory, an MCP server added by the owner, or an installed
package that declares the `agos.tools` entry point becomes a registered tool after discovery, with a schema, a
default tier and an entry in the manifest. Every call still goes through `tool_registry.call`, which applies the
tier, the contract and a signed receipt. Agents receive matching tools automatically (`app/tool_select.py`).

Code: `app/bootstrap.py` (directory and key), `app/tool_loader.py` (discovery), `app/tool_registry.py` (gate),
`app/private_runner.py` (isolated execution), `app/tool_select.py` (choosing tools per task).

## The tools directory

`AGOS_TOOLS_DIR`, else the directory of `AGOS_VAULT_PATH` (production: `/data/vault`). It is created at start-up
when it is missing; agos never stays fail-closed because the directory is absent.

```
<tools dir>/
  tool_policy.json     tiers: owner overrides + the default tiers written by discovery
  tool_audit.json      every policy decision and refusal
  tool_manifest.json   every tool: description, input schema, source, tier, contract
  tool_discovery.json  runtime admission list: each discovered tool, its spec, spec_sha, status
  mcp_servers.json     MCP servers (owner-managed)
  receipts_system.jsonl  signed, hash-chained receipts of calls outside a run
  local/<name>.py      one-file tools
  oss/<project>/       imported open-source projects
```

### The signing key

| Mode | Key |
|---|---|
| Production (`AGOS_ENV=production`) | `AGOS_BYOK_KEK` (HKDF-derived per purpose) or the external key authority (`AGOS_KEY_AUTHORITY=vault-transit`, unchanged). Nothing is generated: a missing key is a configuration error that `/health` reports. |
| Development | If no key is configured, a random key is generated once into `<data dir>/dev_kek` (mode 600, outside git: `data/` is in `.gitignore`) and a `DEVELOPMENT KEY` warning is logged. It is reused across restarts so older receipts still verify. |

## Sources and names

| Prefix | Where | Runs in | Default tier |
|---|---|---|---|
| `local:<name>` | `local/<name>.py` | sandbox, toolsmith image or private runner; never the app host | `auto` (compute) |
| `oss:<project>.<tool>` | `oss/<project>/agos_tools.json` | private runner only | `auto` for read/compute, `approval` otherwise |
| `pip:<dist>.<tool>` | entry point group `agos.tools`, packages installed in the **private runner image** | private runner only (a child process, no network, no secrets, uid 10001); never the app process | `auto` for read/compute, `approval` otherwise |
| `mcp:<server>.<tool>` | `mcp_servers.json` | the MCP server | by side-effect class; money/message never auto |

Prefixes keep a discovered tool from ever shadowing a builtin or a tool from another source.

## pip tools: isolated on the private runner

Since directive 3, pip tools are **not** imported into the agos process at all (option a). They are installed in
the private runner image from `runner/pip_tools/` in
[`vxxxvy/All-hand-private`](https://github.com/vxxxvy/All-hand-private): third-party libraries pinned by sha256
(`--require-hashes`), plugin packages built from reviewed source. Discovery sends a signed `pip_list` job; the runner's
child process reads the `agos.tools` entry points and checks every installed file against its RECORD. The spec pins
`sha256:<record_sha>`. Each call is a signed `pip_tool` job: the runner checks the RECORD hash and the files again,
then calls the tool in a child process with no network (internal network, egress probed at start), no secrets (the
environment is PATH/HOME/LANG/TMPDIR/PYTHONDONTWRITEBYTECODE), a read-only root, all capabilities dropped and uid 10001.
Without a configured runner, agos has no pip tools. If the runner is unreachable during discovery, known pip tools
keep their state and the error is reported.

To add a pip tool: add the package under `runner/pip_tools/` (or its pinned wheel hash in `requirements.txt`), open a
pull request in the private repo, deploy the runner (`docs/RUNNER_DEPLOY.md`), then click "Discover now".

## Admission and changes

Discovery pins each tool's `spec_sha` (definition plus sha256 of its code or project tree). When the code changes,
the tool becomes `changed` and is refused until the owner accepts it. The hash is checked again on every call, so a
file edited after discovery never runs. A removed file makes the tool `missing`. Discovery writes only default tiers
(`by: discovery`) and never overwrites a tier the owner set.

## Running discovery

- At start-up (lifespan), before the tool contract snapshot.
- `POST /api/tools/discover` (header `X-Admin-Code`), body `{}` or `{"accept": ["local:word_count"]}`.
- Owner page, section "Discovered tools": the Discover button, accepting changed tools, importing from git.
- `GET /api/admin/tools/discovered` lists the tools with their status.

## Example 1: a data-analysis tool (oss project)

```
<tools dir>/oss/statkit/statkit.py
<tools dir>/oss/statkit/agos_tools.json
```

```python
# statkit.py
import statistics

def describe(args):
    xs = [float(x) for x in args["values"]]
    return {"n": len(xs), "mean": statistics.fmean(xs), "median": statistics.median(xs),
            "stdev": statistics.stdev(xs) if len(xs) > 1 else 0.0, "min": min(xs), "max": max(xs)}
```

```json
{"tools": [{"name": "describe", "description": "Descriptive statistics of a list of numbers",
            "entry": "statkit:describe", "side_effect": "compute",
            "schema": {"type": "object", "properties": {"values": {"type": "array", "items": {"type": "number"}}},
                       "required": ["values"]}}]}
```

To import from git instead of copying by hand:

```
POST /api/admin/tools/import
{"kind": "git", "url": "https://github.com/<owner>/<repo>", "project": "statkit", "ref": "v1.0"}
```

This runs a shallow clone with no hooks and no submodules into `oss/statkit/`, then discovery. The project becomes
tools only once it has an `agos_tools.json`.

**In production, git import is not available** (decision for directive 3, item 4, option b): the app image ships
without git, on purpose (no extra binary that can fetch code). The server reports `git_import: false` from
`GET /api/admin/tools/discovered`. The owner page then disables the URL field and the import button and shows:
«استيراد git غير متاح في الإنتاج. استخدم البديل: انسخ المشروع إلى `data/vault/oss/<project>/` ثم اضغط "اكتشف
الآن"». `POST /api/admin/tools/import {"kind": "git"}` answers 501 with the same text. There is no button that fails
when pressed (Playwright: `test_git_import_is_disabled_with_the_alternative_when_git_is_missing`). The alternative
on the server: `git clone` (or `git archive`) the project somewhere outside the app, copy it to
`/opt/agos-project/data/vault/oss/<project>/` owned by uid 10001 (the runner reads it read-only), then press
"Discover now". Call it like this:

```
POST /api/tools/oss:statkit.describe   {"args": {"values": [3, 5, 8, 13]}}
-> {"ok": true, "output": "{\"n\": 4, \"mean\": 7.25, \"median\": 6.5, ...}"}
```

## Example 2: a search tool (MCP server)

The private runner has no network, so a tool that needs the internet comes from an MCP server:

```
POST /api/admin/tools/import
{"kind": "mcp", "server": {"name": "search", "transport": "http", "url": "https://mcp.example.com/mcp",
                           "headers": {"Authorization": "Bearer ..."}}}
```

Header values go into the vault and are never written to `mcp_servers.json`. The server's tools are validated
(schema size and depth, names) and registered as `mcp:search.<tool>`. Discovery admits them with a tier that follows
their side-effect class, so read-only search can be made `auto` by the owner.

## Example 3: a one-file local tool

```python
# <tools dir>/local/word_count.py
@tool(name="word_count", description="Count the words and characters of a text",
      schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]})
def run(args):
    t = args.get("text", "")
    return {"words": len(t.split()), "chars": len(t)}
```

The file is parsed, never imported, and checked like a generated tool: a small import allowlist and no
eval/open/dunder. A literal `TOOL = {...}` works as well as the decorator.

## Tool orchestration

`app/tool_select.py suggest(task)` scores external `auto` read/compute tools against the task, using name,
description and Arabic/English stems. `agents.role_tools(role, can_exec, task)` adds the best matches to the agent's
tools, and the system prompt lists them. A task about counting words gets `local:word_count` with no configuration.

## Tests

`tests/test_tools_infra.py` covers the directory, the key in each mode, discovery of every source, refused files,
changed/missing tools, a call with a verified signed receipt, the runner client, and exec tools refused for
non-owners. `tests/test_router_classifier.py` covers the router classifier.
