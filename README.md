# UHB — Universal Harness Backend

> Your harness gives the body — the UI, the sessions, the automations.
> UHB gives it the brain: what a turn may do, which model answers, and where a write is allowed.

UHB is not another agent. It is the execution backend underneath one: **modes** that decide what
a turn may read, write and call; a **router** that decides which model answers, in which order,
without spending a token to decide; a **write gate** that refuses before touching a file; an
**approval gate** for the one action that runs code; and an optional **second brain** (RAG,
SiYuan, MARI). Any harness — UH, Hermes Agent, OpenClaw, your own CLI — drives it over HTTP or
the CLI.

```
UH / any harness / your CLI ──► UHB ──► modes ──► router ──► provider
                                     ├─► write gate ──► disk
                                     └─► approval ──► execute
```

Status: **0.4.0** (`uhb.__version__`, which `pyproject.toml` reads). Distribution name
`uhb-harness` on PyPI — `uhb` is taken by an unrelated project; the command is `uhb`.

- Python **3.10+**, one runtime dependency (`httpx`). CI runs Linux, macOS and Windows on 3.10 to
  3.13 (`.github/workflows/ci.yml`).
- A missing key is **skipped, never called**: the router stores the key's *variable name*.
- No credential is ever printed — `loaded` or `MISSING`, next to the variable name.

## Install

```bash
pip install uhb-harness            # CLI + panel + embedded manual
pip install "uhb-harness[yaml]"    # also enables `uhb config set`
uhb --version && uhb status
```

The `pip` line installs the latest **release on PyPI**, which is not necessarily this repository.
`Status: 0.4.0` above describes the code here: until 0.4.0 is published, a plain install still
serves the previous release and `uhb --version` will not print 0.4.0. Use the checkout below if you
want the code documented on this page.

From a checkout — no `sudo`, never writes outside the checkout, a no-op on a second run:

```bash
git clone --recurse-submodules https://github.com/Antoine-Thomas/UHB-Universal-Harness-Backend.git
cd UHB-Universal-Harness-Backend
./install.sh                       # .venv, install, `uhb --version` check
./install.sh --dry-run             # print the commands, change nothing
```

On Windows with Git Bash, the one-shot `--recurse-submodules` clone can fail with
`not a git repository: /tmp/...` — a quirk of the submodule helper, not of this repository.
Clone, then `git submodule update --init`, in two steps.

**Known discrepancy, stated rather than hidden:** `pyproject.toml` declares
`requires-python = ">=3.10"` and CI tests 3.10 to 3.13, while `install.sh` refuses anything below
3.11 (`PYTHON_MIN="3.11"`). Either the installer is too strict or the contract is too generous;
that arbitration is open, and this README follows `pyproject.toml`, which is what pip enforces.

## The CLI

```bash
uhb status                     # version, providers, routing policy, modes
uhb status --json              # the same, machine-readable
uhb modes list                 # name, tier, write scope, turn budget
uhb modes show review          # write: [] — the agent physically cannot edit your files
uhb config list|get|set        # every effective key; `set` refuses anything that looks secret
uhb run --mode dev --port 8101 # HTTP entrypoint (OpenAI and Anthropic shapes)
uhb execute --mode dev "..."   # one turn through the configured harness
uhb tools exec --mode dev -f chart.py   # run a snippet, report the images it wrote
uhb brain status|search        # RAG (8200), SiYuan (6806), MARI (55553)
uhb update [--dry-run]         # fetch, refuse a dirty tree, fast-forward only
uhb docs                       # path and URL of the embedded manual
```

`uhb update` has no `--force` and no `reset`: it fetches, refuses a dirty tree, fast-forwards
only, and reports the commit before and after. A diverged branch stops and says so.

The operational detail this page deliberately leaves out lives in [`uhb/README.md`](uhb/README.md):
the three shutdown targets and their three gates (`docker`, `local`, `self`, `X-UHB-Token`,
`{"confirm": true}`, `dry_run`, and the `STILL ALIVE` report for a process that survived the kill),
the six remote `:free` candidates with their policy ceilings and the `x-ratelimit-*` caveat, the
router's full measurement table (p95/p99, `classify()`), and the repository layout.

## Modes: fail-closed, not advisory

Four modes, each a JSON profile: `chat`, `dev`, `observe`, `review`. A mode's write scope is a
list of globs; **`deny` wins over everything**, an unknown key in a profile is a load error, and a
write path with no mode raises `ModeRequired` instead of assuming one.

A refused compile leaves every byte of the tree exactly as it was: every planned write is checked
first, and only then written — measured in the suite by comparing a byte-level snapshot of the
whole tree before and after a refused write.

## Routing that costs nothing to decide

The intent router classifies a request and plans a model chain **without a model call and without
spending a token**: same request, same policy, same chain. The decision is inspectable before
anything is spent — `POST /route` returns it, and UH's `uhb_route` tool shows it in the chat without
running it.

Measured on 2026-12-08 (Windows 10, Python 3.11.9), 2 000 calls per row, `time.perf_counter`,
percentiles nearest-rank — not a performance guarantee, and not extrapolated to another platform or
Python version:

| Measurement | p50 | p95 | p99 |
| --- | --- | --- | --- |
| `route()` — complete call, catalogue already cached | 0.2534 ms | 0.2812 ms | 0.4064 ms |
| `route()` — catalogue preloaded, planning only | 0.0254 ms | 0.0452 ms | 0.0692 ms |
| `classify()` | 0.0082 ms | 0.0111 ms | 0.0149 ms |

The complete call includes the trip through `load_catalog()`; the preloaded row isolates what is left
of `route()` once the policy is in hand. The difference is the cache hit, and it is not free: loading
the policy costs **0.3912 ms cold** (200 forced re-reads of the JSON) and **0.2071 ms cached** (p50).

Policy lives in three places, none of them code: how to reach a provider (`uhb/config.yaml` —
protocol, base URL, key **variable name**), when to pick which model (`router/catalog.json` —
tier, supported complexity), what a turn may do (`hub/modes/profiles/*.json`). Adding a vendor is
one entry; a catalogue entry no provider can serve is refused at load time, because a route
pointing nowhere is worse than no route.

The free tier ships six **remote** `:free` candidates across two OpenAI-compatible providers, plus
`ollama/qwen3:8b` as a seventh entry flagged `free` because it runs locally. `free_first:
true` starts the chain at the free tier before the mode's own tier, and `paid` stays governed by
`allow_paid`: `free_first` reorders the chain, it never opens the paid tier. With nothing free
left, `route_model` raises `PaidModelRefused` instead of spending quietly. A `429` is an ordinary
failure — recorded by exception class, never by payload — and the chain moves on.

The same lever applies to thinking models: a routed call sends `reasoning_effort: none` by default,
because extraction is not deliberation. The default is `none` (`uhb/hub/router/__init__.py`,
`_reasoning_effort()`), a test pins it, and a provider that rejects the field is left alone. One
historical run on `qwen3:8b` measured **0.7 s instead of 7.1 s** for a one-word reply; that figure
predates 2026-12-08 and was not re-measured for the table above.

## Architecture

```mermaid
flowchart TB
    subgraph Callers["Callers"]
        UH["UH cockpit<br/>uhb toolset — read-only, no token"]
        ANY["Any harness or CLI<br/>HTTP, OpenAI and Anthropic shapes"]
        RUN["uhb run<br/>spawns the harness"]
    end

    subgraph UHB["UHB — the policy engine"]
        ENTRY["entrypoints<br/>CLI · HTTP · fake claude shim"]
        MODES["modes<br/>what a turn may read, write, and which tools exist"]
        ROUTER["router<br/>classify → plan a tiered chain → execute with fallback"]
        GUARD["guard<br/>checks every planned write, then writes"]
        WIKI["wiki<br/>raw sources → compiled pages → schema + lint"]
    end

    subgraph Providers["providers — a missing key is skipped, never called"]
        OL["Ollama · local"]
        DS["DeepSeek"]
        KM["Kimi"]
        OA["OpenAI"]
        AN["Anthropic"]
    end

    UH -->|"GET /status · GET /modes · POST /route<br/>127.0.0.1:8101"| MODES
    ANY --> ENTRY
    RUN --> ENTRY
    ENTRY --> MODES
    MODES --> ROUTER
    ROUTER -->|"every planned write"| GUARD
    ROUTER -->|"the model that compiles"| WIKI
    ROUTER --> OL & DS & KM & OA & AN
```

Policy is the product: nothing reaches a provider or a file without passing a mode first. The router
does not pick a model and hope — it classifies the request, plans a tiered chain, and records every
attempt, so a failure is a report rather than a silence. The write gate refuses before touching the
disk, which is why an over-permissive mode is a bug and not a preference.

## The two gates

Two different questions, two different mechanisms. The **write gate** answers "may this turn
write there", from the mode's globs, before the first byte. The **approval gate** answers "may
this exact action run now", and it is the one that matters for code execution.

`execute_code` is where that shows. It must be in the mode's `tools` list — `chat`, `review` and
`observe` refuse before a byte is written — and `POST /tools/execute` refuses a body naming a
mode other than the one the server was started with, so `--mode chat` cannot be escalated by a
request. The child is scrubbed: allow-listed environment, the run directory as `HOME`,
`MPLBACKEND=Agg`, and every provider key in your shell dropped. Output stays honest: a truncated
stream says how many characters were dropped, an image above 1.5 MB is described by its path
instead of inlined, and a timeout kills the process tree.

It is **containment, not a security boundary**: the snippet runs as your user, with your
filesystem. That is the point — plot my data, check this regex — and it is why the route stays on
loopback.

### Approvals: a nonce that covers the state of the file

`POST /tools/approvals` mints a **single-use nonce** covering the action *and* the state of the
target file it names: `sha256:<64 hex>` of the content, or `absent`. At execution the fingerprint
is recomputed; a divergence answers `409 target_state_changed`, nothing runs, and the nonce is
burned even then. The target must be an absolute path — a relative one would resolve against the
server's working directory, not against where the snippet runs — and must stay inside the
workspace (`403 target_outside_workspace`). Capacity is bounded (`503 approval_capacity`),
expired nonces are purged on write, and a canonicalisation mismatch surfaces as
`409 canonical_payload_drift` rather than as a silent re-execution.

The two routes that run code also require the **operator's secret**, distinct from the shutdown
token on purpose, so one leaked token costs one capability instead of three. Resolution is
`$UHB_OPERATOR_TOKEN`, then `$UHB_OPERATOR_TOKEN_FILE`, then `~/.uhb/operator-token`; UHB never
creates it — a secret a program writes for itself protects nobody — and a missing secret means
*refuse*, never *skip the check*.

| HTTP | `code` | What it means |
| --- | --- | --- |
| 403 | `operator_token_not_configured` | no secret on the server: create the file (read per request, no restart) |
| 403 | `operator_token_missing` | the `X-UHB-Token` header is absent |
| 403 | `operator_token_invalid` | the header does not match this server's secret |

**The limit, written where it bites:** a process running under the same account and able to read
the secret file can reproduce these calls. This gate stops other users, sandboxed sessions,
network clients and accidents; it is not authentication of the person. Closing that case means a
different identity, or a container with an ACL on the socket — a separate change, not a longer
token.

## The tool catalogue

Every tool UHB can run is described once, in `uhb/tools/catalog.py`, built from the constants the
tool itself enforces (`MAX_TIMEOUT`, `MAX_CODE_CHARS`), so a limit cannot be described in one place
and applied in another. Who may call it is still the mode's `tools` list: the catalogue never
grants anything.

```bash
curl -s '127.0.0.1:8101/tools?mode=chat'    # what-if: available, and why not
```

`available` is information; `reason` is a code (`not_in_mode`, `disabled`) plus a hint, so a client
translates instead of parsing prose. `?mode=` changes nothing: the execute route re-checks the
mode the server was **started** with, so reading the menu never opens a door. In the chat, the
model reaches the same payload through the `describe_tools` tool of UH's `uhb` toolset.

## Main HTTP endpoints

| Endpoint | What it answers |
| --- | --- |
| `GET /status` | connected, version, mode, harness, providers with `key_loaded`, modes |
| `GET /modes` · `POST /route` | the profiles, and the plan UHB would follow (no token spent) |
| `GET /tools` · `GET /tools/<name>` | the catalogue, and one entry in detail |
| `POST /tools/approvals` · `POST /tools/execute` | the approval gate, then the run |
| `GET /runs` | the run journal: what ran, what it produced |
| `GET /` | a self-contained panel: status badge, the six commands that matter, the manual |
| `POST /shutdown` | stops the stack: token, `{"confirm": true}`, closed list of targets, `dry_run` first |

**Additional endpoints.** The server exposes 24 in all: the ten above, and these fourteen —
`/health`, `/healthz`, `/machine/profile`, `/machine/scan`, `/models/catalog`, `/models/pull`,
`/rag/status`, `/rag/reindex`, `/siyuan/blocks`, `/v1/models`, `/v1/chat/completions`,
`/v1/messages`, `/docs/manuel.pdf` and `/docs/manual.pdf`. They carry health checks, machine
discovery, model management, RAG, SiYuan, the two provider shapes and the embedded manual —
deliberately kept out of the table above, which lists only what a caller drives by hand.
`/tools/` and `/models/pull/` are trailing-slash forms of endpoints already counted, not extra ones.

The panel carries a power button for the last one: `docker compose down --timeout 10` for this
project only (never `--volumes`, never `--rmi`); every listener on our ports recognised as ours
(polite stop, then a forced kill after 5 s); itself last, after the `202`, so the interface reads
"stopping" and never a connection reset. Anything else on those ports is reported and left alone,
and a process that survives is printed as `STILL ALIVE`, never counted as a success.

## Second brain — optional

UHB works alone: modes, router, gates, panel. The brain is a separate layer, and the repository
ships the code and the recipe rather than the binaries.

```bash
docker compose up -d              # uhb + rag + siyuan, every port on 127.0.0.1
docker compose up -d uhb siyuan   # skip the RAG: no index, no torch download
./install_services.sh             # without Docker: SiYuan, sha256-verified download
python -m uhb.services.install --with rag --yes      # ~1.5 GB (torch, faiss, flashrank)
uhb brain start --dry-run         # what would be launched, and from where
```

Nothing downloaded lands in git: `uhb/bin/` is ignored and never packaged. One honest limit:
**the RAG index is yours to build**. It is made of your notes, a fresh clone has an empty brain,
and `/sante` says `fragments: 0` rather than inventing results.

`uhb brain` probes with a 2 s timeout and a 30 s search budget; a stopped service is reported as
`○`, not as an exception, and a failed search raises — an empty list would read as "your notes
have nothing".

## How UH uses it

UH imports nothing from this repository; it speaks to a running UHB on
`http://127.0.0.1:8101`. When `GET /modes` answers within one second, UH adds one read-only
toolset of three tools, and none of them spends a token or writes anything:

| UH tool | UHB route | What it answers |
| --- | --- | --- |
| `uhb_status` | `GET /status` | the running stack, summarised |
| `uhb_modes` | `GET /modes` | every mode with the globs it may read and write |
| `uhb_route` | `POST /route` | the plan UHB would use for a prompt, without running it |

A UHB that is down simply removes the toolset from the turn: the model never
sees a tool that cannot answer, and nothing in the conversation waits on it. A remote URL is
refused before any connection: the contract is loopback by construction.

The reverse direction exists too: `uhb run` and `uhb execute` spawn a harness and route the model
*into* it, so the policy applies even when UH is not the caller.

**Jeveration: no code path today.** It is the visual generator of `hermes-home-vision`, reached
through a public Hugging Face Space; UHB does not call it, does not know its flag, and has no mode
covering it (`grep -rl jeveration uhb/` returns nothing). That is a deliberate absence — a
generator that sends an image to a third party is exactly what a policy engine should eventually
approve or refuse, and today it is outside the policy.

The cockpit that sits on top of this backend is UH:
[UH-Universal-Harness](https://github.com/Antoine-Thomas/UH-Universal-Harness) — install it first
if you want the chat, the sessions and the panels; UHB runs perfectly well without it.

## The Council is not an integration

Some harnesses run an adversarial deliberation layer above the model — Hermes Agent can bind
`hermes-council` (MIT), an MCP server with five personas: advocate, skeptic, oracle, contrarian,
arbiter. It is worth being exact, because "compatible" would be the easy word and the wrong one:

| | The Council | UHB |
| --- | --- | --- |
| Speaks | MCP (stdio), bound to a harness profile | HTTP + CLI, bound to a harness |
| Judges | whether an irreversible **action** should happen | whether a **write** may happen, and which model answers |
| Latency | ~109 s measured for one gate (3 personas, free model) | 0.0254 ms p50 (planning only; 0.2534 ms for the complete cached call), then the model's own time |
| Verdict | consultative | fail-closed, enforced before the first byte is written |

**UHB has no MCP client, and this is not an integration.** The Council lives in the harness, UHB lives
underneath it: pointed at the same harness they answer different questions — the Council asking
"should this be done at all", UHB answering "this mode may not write there, and this model is the one
that answers". Nothing in this repository talks to `hermes-council`, and the ~109 s gate belongs
nowhere near an interactive path.

## Verified end to end

Run against the real thing on the reference machine, not against a mock:

| What | Evidence |
| --- | --- |
| `uhb run` + a real harness | `POST /v1/chat/completions` → a real answer, ~5.6 s through the harness subprocess |
| the routed model reaches the child | the child's argv contains the provider and model the router chose |
| a compile with a paid model | three-sentence note → 4 pages, 8 links, `lint ok = True`, one call |
| the same compile, free model | `qwen3:8b` → 1 page, 1 orphan, 2 dead links: the routing works, the quality does not |
| a vendor failure | every candidate 500 → `AllProvidersFailed`, attempts recorded, nothing written |

Two of those runs corrected the product: the DeepSeek model ids in `config.example.yaml` did not
exist (discovered by calling `/v1/models`), and the adapter kept a stray `\r` on every token read
from a Windows subprocess.

These are observations, not a standing guarantee: the runs happened on the reference machine before
`0.4.0`, and the repository records neither their date nor the commit they ran on — so they are
reported here as they were measured, and re-running the table is the way to refresh them.

### Historical reproduction details

The commands and figures behind that table, kept for traceability. Same caveat: no date, no commit,
and **not a guaranteed reproducible procedure today**.

| What | The run, as it was |
| --- | --- |
| `uhb run` + a real harness | `uhb run --mode chat --port 8099`, then `POST /v1/chat/completions` → `{"model": "deepseek/deepseek-flash", "content": "salut"}`, ~5.6 s round trip through the `hermes` subprocess |
| `uhb execute` | `uhb execute "Réponds uniquement: bonjour" --mode chat` → `bonjour`, exit 0, 5.6 s |
| the routed model reaches the harness | the child's argv is asserted to contain `--provider deepseek -m deepseek-flash` |
| a compile with a paid model | `deepseek-flash` on a three-sentence note: **4 pages, 8 links, `lint ok = True`**, one call, 4.44 s |
| the same compile, free model | `ollama/qwen3:8b`: 1 page, 1 orphan, 2 dead links, 7.75 s — the routing works, the quality does not |
| a vendor failure | every candidate answering 500 → `AllProvidersFailed`, three recorded attempts, nothing written |

Two defects were found that way and are now fixed: `config.example.yaml` declared the DeepSeek ids
`deepseek-v4.1-*`, which **do not exist** — the vendor serves `deepseek-flash` and `deepseek-v4-pro`,
discovered by calling `/v1/models` — and the adapter kept a stray `\r` on every token read from a
Windows subprocess.

## Limits, stated plainly

- **The compile was measured once.** `COMPILE_COMPLEXITY = "standard"` produced four clean pages
  for a three-sentence note; a 50-source ingest is untested, and that constant is the first knob
  to re-examine.
- **Only DeepSeek is verified against its vendor.** Kimi, OpenAI and Anthropic entries have never
  been resolved against a real catalogue — declared, not proven.
- **`uhb update` does not restart anything.** UHB ships no supervisor; systemd, Task Scheduler or
  your terminal owns the process.
- **The Harness Maxxing and OpenClaw adapters are skeletons.** They declare the contract; neither
  has been driven by a live control plane.
- **A harness running as a subprocess is outside the gate.** UHB gates its own writes; what the
  child does on its own filesystem is not something a library can police.

## Roadmap

What is open, and what is deliberately not started yet — the honest state, not a wish list:

- ☑ **wiki** (raw sources → compiled pages → schema + lint), **modes** (four profiles, fail-closed),
  **router** (classification, tiered chain, fallback, measured latency), **free tier**
  (`free_first`, `allow_paid`), packaging, licence split.
- ☑ **3.5 write gate, decided state**: `commit()` stages every file then swaps; an IO error on the third
  swap restores the first two and `WriteBatchError` names what is left on disk
  (`uhb/tests/test_guard_batch.py`). This is *application-level* restoration, **not** filesystem
  atomicity: a crash between two swaps leaves an intermediate state and nothing replays it.
- ☑ **3.8 approvals**: single-use nonce bound to the action and to the state of the target file,
  recomputed at execution, `409` on divergence, nonce burned even then; operator secret distinct
  from the shutdown token on the two routes that run code.
- ☐ **3.3 adapters** — `harness_maxxing` and `openclaw` are written against their documented
  interfaces (a launcher binary for `MAXXING_CLAUDE_BIN`, a `CliBackendConfig` for
  `api.registerCliBackend`); neither has been driven by a live control plane.
- ☐ **3.4 release 1.0.0** — changelog entry, version bump, tag, GitHub release, PyPI upload. Before
  1.0.0 the HTTP surface is not frozen.
- ☐ **3.6 effects at the call site** — `fs:read`, `fs:write`, `net:egress`, `process:spawn`,
  `git:push`, derived from declared capabilities and never from the tool's name, so a rename cannot
  move a permission.
- ☐ **3.7 egress secrets** — refuse a request whose URL or payload carries a secret (high entropy,
  `.env` patterns). The threshold and the false-positive corpus get measured **before** the rule
  ships: hashes, base64 images, public keys and commit ids are the obvious casualties.

## Tests and conventions

`pytest uhb/tests -q` — no network: the model is injected, git is injected. Two tests skip by
machine, not by code: one end-to-end run is opt-in against a local Ollama (`UHB_OLLAMA_E2E=1`),
the other waits for the MARI submodule (`git submodule update --init`).

By convention there are **no test counts in prose** — a hardcoded figure goes stale on the first
PR, and the CI matrix is the source of truth. Multi-OS CI runs on every PR (Linux, macOS,
Windows; Python 3.10 to 3.13). Four security greps run on every touched file before a commit: no
key prefix, no credential value, no absolute path, no environment dump.

## Licence

Two licences, one per layer, split by path:

| Path | Licence | What it means |
| --- | --- | --- |
| `SPEC.md`, `ARCHITECTURE.md`, `ADAPTERS.md`, `NON-GOALS.md`, `README.md` | **MIT** | implement the contract freely, in any product, commercial or not |
| `uhb/` — the implementation | **Fair Source, FSL-1.1-MIT** | read, run, modify, use commercially; you may not resell it as a competing hosted service. Each release becomes MIT two years after publication |

**FSL-1.1-MIT is source-available, not open source**, and no wording here claims otherwise.
`pyproject.toml` declares the SPDX identifier, and package indexes will list it as non-OSI — that
is the intended reading. Both texts ship inside the package.

Built by Thomas Leroyer (Searching Murphy).
