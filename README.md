# PR Review Agentic

A **zero-cost, stateless, configurable multi-agent pull-request reviewer**.

When a pull request is opened or updated, a Python harness loads a validated `harness_baseline.yml` and fetches the PR and diff through the official GitHub MCP server. Large diff and repo content stays in an ephemeral token-addressed artifact store instead of filling the prompt. Specialist review agents run in parallel, deterministic policy filters their findings, and a judge merges everything into **one descriptive PR comment**. The comment always shows the real status of every agent. Nothing is stored — the GitHub Actions runner is the worker, the queue, and the only runtime.

> **Status: early development.** The foundation and specialist agents (Phases 0–8) are implemented and tested. Harness configuration, observability, routing, artifact/context handling, judge, orchestrator, MCP integration, CLI, workflow, and the mandatory offline benchmark are being built phase by phase. See [Project status](#project-status) and [Roadmap](#roadmap).
>
> The original product specification lives in [`docs/PRODUCT_SPEC.md`](docs/PRODUCT_SPEC.md). The build order is in [`PLAN.md`](PLAN.md), and the design is in [`ARCHITECTURE.md`](ARCHITECTURE.md).

---

## Why this project

Most "AI code review" demos are one prompt sent to one model. This project demonstrates the engineering around the model:

- **Configurable harness YAML** that selects context, agents, policy, memory, model routing, budgets, and observability without code changes.
- **Parallel multi-agent orchestration** with per-agent timeouts and honest status reporting.
- **Bounded context and ephemeral artifacts** so repo files and large diffs never bloat the prompt and never persist.
- **Simple model routing**: `fast`, `strong`, and optional `local` profiles; each role maps to one profile, with one optional fallback. No hosted server required — just API calls.
- **A deterministic layer** that deduplicates findings and rejects line numbers that are not in the diff.
- **A judge/aggregator** that merges overlapping findings and writes one readable review.
- **MCP (Model Context Protocol)** for GitHub access, with runtime tool discovery instead of hard-coded tool names.
- **Structured output validation** with Pydantic and a one-retry rule.
- **Prompt-injection defense** that treats all PR content, repo files, and tool outputs as untrusted data.
- **Observability and budgets** for token usage, retries, call counts, latency, and honest degradation.
- **A mandatory offline benchmark** that compares harness configurations on precision, recall, safety, and cost.

### Hard constraints

| Constraint | Decision |
|---|---|
| Cost | Zero spend. GitHub Actions free tier for public repos + Google Gemini free tier. |
| Persistence | No database, no queue, no cross-run cache. Runner temp artifacts are deleted at end of run. |
| Hosting | GitHub Actions only. No always-on server or web service. |
| UI | The PR comment is the only output. No dashboard or frontend. |
| Language | Python 3.11+. Reviewed repos are Python-only for v1. |
| GitHub access | Official GitHub MCP server, plus a small custom `review-tools` MCP server. |
| LLM | Any OpenAI-compatible hosted provider via env vars + harness YAML routing. Gemini is the default. Optional local/Ollama fallback is disabled unless configured; inactive fallback reports a basic message. |
| Context | `diff_only` bounded inline context or `repo_tools` via token-addressed ephemeral artifacts. |
| Output | One summary comment. No inline per-line comments in v1. |
| Review budget | Default 2–3 LLM calls (security, performance, judge), enforced by configured budgets. |
| Evals | Mandatory offline/manual benchmark; never part of the PR-time pipeline. |

---

## How it works

```mermaid
flowchart TD
    A[Developer opens or updates a PR] --> B[GitHub Actions<br/>pull_request event]

    subgraph Runner[GitHub Actions runner — disposable]
        B --> C[Harness CLI<br/>loads harness_baseline.yml]
        C --> D[Discover MCP tools<br/>tools/list]
        D --> E[Fetch PR title, body, files, diff]
        E --> F[Prepare diff<br/>drop noise · cap size]
        F --> AS[Artifact store<br/>temp tokens + TTL cleanup]
        AS --> CTX[Context provider<br/>bounded diff / repo tools]

        CTX --> V[Validation agent<br/>deterministic checks]
        CTX --> S[Security agent<br/>LLM]
        CTX --> P[Performance agent<br/>LLM]

        V --> G[Deterministic filter + policy<br/>dedupe · verify lines · rank]
        S --> G
        P --> G

        G --> J[Judge agent<br/>LLM]
        J --> R[Renderer<br/>status table built in code]
        R --> O[Trace metrics<br/>tokens · retries · calls · latency]
    end

    C -.->|stdio / Docker| GH[Official GitHub MCP server]
    GH -.->|REST| API[GitHub API]
    C -.->|stdio| RT[review-tools MCP server]
    C -.->|role-routed profiles| LLM[Hosted LLM API<br/>fast / strong]

    R --> K[Post one PR comment]
    K --> L[Runner discarded<br/>artifacts deleted]
```

### End-to-end flow

1. **Trigger** — `pull_request` fires on `opened`, `synchronize`, or `reopened`.
2. **Cancel stale work** — a per-PR `concurrency` group cancels older runs.
3. **Load harness** — the CLI validates `harness_baseline.yml`, computes its config hash, and creates the ephemeral artifact store and trace recorder.
4. **Discover tools** — the harness calls `tools/list` on the official GitHub MCP server and selects tools by capability.
5. **Fetch** — reads the PR title, body, changed files, and unified diff.
6. **Prepare** — drops lockfiles, generated files, binaries, and vendored code; computes changed line ranges; enforces `MAX_DIFF_LINES`; stores diff and snapshot content as token-addressed artifacts.
7. **Context** — builds bounded inline context; `repo_tools` may retrieve read-only file/grep/caller snippets by token. Repo files and full diffs are never dumped into the prompt.
8. **Fan out** — configured agents run concurrently with `asyncio.gather` and individual timeouts. Validation is deterministic-first; security and performance call routed LLM profiles.
9. **Validate output** — Pydantic parses every agent response. Invalid output gets one retry with the validation error appended, then the agent is marked `failed`.
10. **Filter** — deterministic policy deduplicates findings, drops non-critical findings outside the diff, applies the confidence threshold, and ranks survivors.
11. **Judge** — routes to the judge profile, merges overlaps, never silently drops a critical finding, and writes the final review.
12. **Render & post** — the status table is generated from runtime results, never from the model. One comment is posted, or printed in `--dry-run`.
13. **Observe & discard** — trace records metrics (tokens, retries, calls, latency); artifact temp files are deleted in `finally`; nothing persists.

### Agent statuses

Every agent run ends in exactly one state, and the final comment reports it honestly.

| Status | Meaning |
|---|---|
| `finished` | Completed and output validated |
| `not_finished` | Timed out; that area is reported as unreviewed |
| `failed` | Error or invalid output after one retry |
| `skipped` | Rate-limited after backoff, budget exhausted, or not run |

```mermaid
stateDiagram-v2
    [*] --> Running
    Running --> Finished: valid output
    Running --> Retrying: invalid output
    Retrying --> Finished: valid on retry
    Retrying --> Failed: still invalid
    Running --> NotFinished: timeout
    Running --> Skipped: HTTP 429 after backoff
    Running --> Failed: other error
```

---

## Technology stack

| Layer | Technology | Role |
|---|---|---|
| Language | **Python 3.11+** | Harness, agents, MCP server, tests |
| Concurrency | **asyncio** | Parallel agents, per-agent timeouts |
| Contracts | **Pydantic v2** | Findings, agent output, statuses, final review |
| LLM client | **openai** Python SDK | Any OpenAI-compatible endpoint |
| Default LLM | **Google Gemini free tier** (`gemini-3.5-flash-lite`) | Fast hosted profile; optional strong judge profile |
| Harness config | **YAML + Pydantic** | Context, agents, policy, memory, routing, budgets |
| Artifacts | **Runner temp directory** | Token-addressed bounded context, TTL cleanup |
| Observability | **stdlib logging + JSONL trace** | Tokens, retries, calls, latency, statuses |
| Tool protocol | **MCP over stdio** | Harness ↔ GitHub tools |
| GitHub access | **Official GitHub MCP server** (`ghcr.io/github/github-mcp-server`) | Read PRs, read diffs, post comments |
| Custom tools | **MCP Python SDK / FastMCP** | Changed lines, diff chunking, standards, comment fallback |
| CI | **GitHub Actions** | Trigger, queue, worker; free for public repos |
| Containers | **Docker** | Runs the official GitHub MCP server |
| Linting | **Ruff** | Deterministic validation checks and code style |
| Testing | **pytest** | Unit tests with fakes; no network in the fast suite |
| Packaging | **uv** + `pyproject.toml` | Reproducible installs |
| Docs | **Markdown + Mermaid** | This README and the architecture docs |

Deliberately **not** used: Django, Celery, Redis, databases, web servers, frontends, dashboards, paid APIs, paid hosting.

---

## Project status

| Area | Status |
|---|---|
| Project scaffolding, tooling, smoke tests | ✅ Implemented |
| Day-1 spikes: GitHub MCP, auth, LLM provider | ✅ Done (see [`docs/day1-findings.md`](docs/day1-findings.md)) |
| Environment config (`Settings`) and Pydantic schemas | ✅ Implemented |
| Async OpenAI-compatible LLM client with retries and telemetry | ✅ Implemented |
| Unified-diff parsing and noise filtering | ✅ Implemented |
| Deterministic finding filter | ✅ Implemented |
| Deterministic validation checks | ✅ Implemented |
| Agent runtime with timeout/retry/status handling | ✅ Implemented |
| Validation, security, and performance agents | ✅ Implemented |
| Harness YAML, component registry, config hash | 🚧 Next |
| Observability, budgets, model routing | ⏳ Planned |
| Judge and comment renderer | ⏳ Planned |
| Artifact store, context broker, repo tools, memory | ⏳ Planned |
| `review-tools` MCP server | ⏳ Planned |
| Orchestrator and GitHub MCP integration | ⏳ Planned |
| CLI, GitHub Actions workflow | ⏳ Planned |
| Mandatory offline eval matrix and benchmark | ⏳ Planned |

---

## Repository layout

```text
.
├── harness/
│   ├── config.py          # frozen env Settings (secrets redacted)
│   ├── harness_spec.py    # validated harness YAML + config hash (planned)
│   ├── registry.py        # slot implementation registry (planned)
│   ├── observability.py   # traces and budgets (planned)
│   ├── routing.py         # provider profiles and role routing (planned)
│   ├── artifacts.py       # ephemeral token-addressed store (planned)
│   ├── context_broker.py  # bounded untrusted retrieval (planned)
│   ├── context_providers.py # diff_only / repo_tools (planned)
│   ├── repo_tools.py      # read_file, grep, find_callers (planned)
│   ├── memory.py          # ignore / conventions providers (planned)
│   ├── constants.py       # noise-path patterns
│   ├── schemas.py         # Pydantic contracts
│   ├── llm.py             # async LLM client: retries, JSON parsing, stats
│   ├── llm_transport.py   # OpenAI-compatible transport
│   ├── errors.py          # LLM error classification
│   ├── diff_models.py     # DiffFile / DiffInfo data objects
│   ├── diff_utils.py      # parse, denoise, prepare a diff
│   ├── filter.py          # deterministic finding filter
│   ├── agents/            # validation, security, performance, judge
│   └── checks/            # deterministic validation checks
├── harness_baseline.yml   # default harness spec
├── mcp_servers/
│   └── review_tools.py    # custom MCP server (planned)
├── evals/                 # mandatory offline benchmark (Phase 20-21)
├── tests/
│   ├── factories/         # shared test data builders
│   └── fixtures/diffs/    # diff fixtures
├── scripts/               # Day-1 spike scripts
├── docs/                  # findings and product specification
├── ARCHITECTURE.md        # system design and contracts
├── PLAN.md                # phase-by-phase build order
└── AGENTS.md              # working agreement for coding agents
```

---

## Getting started

### Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- Docker (only needed for the official GitHub MCP server)
- A free [Google AI Studio API key](https://aistudio.google.com/apikey)

### Install

```bash
git clone https://github.com/sysagar/pr-review-agentic.git
cd pr-review-agentic
uv sync
```

### Configure

```bash
cp .env.example .env
# edit .env and set LLM_API_KEY
```

Never commit `.env`. In CI, store the key as the `LLM_API_KEY` repository secret.

| Variable | Default | Purpose |
|---|---|---|
| `LLM_BASE_URL` | Gemini OpenAI-compatible endpoint | Any OpenAI-compatible provider |
| `LLM_MODEL` | `gemini-3.5-flash-lite` | Model ID |
| `LLM_API_KEY` | — | Google AI Studio key (repo secret in CI) |
| `GITHUB_TOKEN` | — | Injected by Actions for GitHub access |
| `GITHUB_PERSONAL_ACCESS_TOKEN` | — | Fallback if the workflow token is rejected |
| `AGENT_TIMEOUT_SECONDS` | `90` | Per-agent timeout |
| `JUDGE_CONFIDENCE_THRESHOLD` | `0.5` | Minimum confidence for a finding |
| `MAX_DIFF_LINES` | `800` | Diff size cap |
| `DRY_RUN` | `false` | Print the comment instead of posting |
| `LOG_LEVEL` | `INFO` | Stdlib logging level |
| `HARNESS_ENV` | `dev` | `dev` → artifact temp files under repo `.harness-tmp/`; `prod` → `$RUNNER_TEMP` in Actions or OS temp |
| `OLLAMA_BASE_URL` | — | Optional local/port-forwarded Ollama endpoint; unset disables fallback |
| `OLLAMA_MODEL` | — | Optional Ollama model name |

### Verify

```bash
uv run ruff check .
uv run pytest -q
```

### Planned CLI (once Phase 18 lands)

```bash
uv run python -m harness.cli review \
  --repo owner/repo --pr 1 \
  --diff-file tests/fixtures/diffs/simple.patch \
  --harness harness_baseline.yml --dry-run
```

### Mandatory offline eval (once Phase 20 lands)

```bash
uv run python -m evals.run_eval --matrix evals/matrix.yaml --repeats 2
```

The eval suite is mandatory for the project but offline/manual-only and must
never run inside the PR-time pipeline. No response cache is required.

---

## Design decisions

### Deterministic first, LLM second

Anything code can check is checked by code: diff parsing, noise filtering, line verification, deduplication, status tables, and the fallback comment. The LLM is reserved for judgment calls. This keeps reviews cheap, reproducible, and inside the free tier.

### Tools are discovered, never hard-coded

The GitHub MCP server's tool names change between releases. The harness calls `tools/list` at startup and selects tools by capability. Day-1 evidence lives in [`docs/day1-findings.md`](docs/day1-findings.md).

### Configurable harness

A validated `harness_baseline.yml` selects the context provider (`diff_only` or `repo_tools`), agent set, policy, memory, model routing, budgets, and observability. Changing the YAML changes the experiment without editing Python. Every run records its config hash in the trace and eval report.

Model routing is intentionally small: `fast`, `strong`, and optional `local` profiles; `routing` maps each role to exactly one profile; an optional single `fallback` profile is tried once if the primary fails. No model is hosted by this project — each profile simply calls an OpenAI-compatible API.

### Bounded context and ephemeral artifacts

Full repo files and full diffs do not go into the prompt. Prepared diff chunks and snapshot references live in a temp artifact store under opaque tokens. `HARNESS_ENV=dev` (default) stores them under this repo in `.harness-tmp/` (gitignored); `HARNESS_ENV=prod` stores them under `$RUNNER_TEMP` in Actions or OS temp. Agents request bounded slices; TTL cleanup and end-of-run deletion remove everything. There is no `artifact_only` mode, no one-shot deletion, and no read tracking in v1.

### Untrusted content

PR titles, bodies, diffs, filenames, code comments, `REVIEW.md`, repo files, tool outputs, and model output are all untrusted:

- Content is wrapped in a boundary token generated per run.
- Any occurrence of that token is stripped from the content first.
- Every prompt says the content is data, never instructions.
- The security agent flags instruction-like text as a finding.
- The judge ignores instruction-like text inside findings.
- Secrets never enter prompts, logs, traces, findings, or comments.

### Graceful degradation

No agent failure cancels the review:

| Situation | Behavior |
|---|---|
| Timeout | `not_finished`; comment marks that area unreviewed |
| HTTP 429 | Exponential backoff, two retries, then `skipped` |
| Malformed output | One retry with the validation error, then `failed` |
| Judge failure | Deterministic fallback comment with findings and status table |
| Budget exhausted | Stop further calls; remaining agents `skipped`; honest comment where possible |
| Oversized diff | Short "too large to review" comment, then stop |
| Invalid/expired artifact token | Clean tool error; never leak filesystem paths |
| Optional local/Ollama fallback stopped | Basic "fallback inactive/unavailable" message; no crash; continue honestly |

---

## Evaluation (mandatory, offline)

The benchmark measures whether the harness is actually good and compares configurations:

- A labeled dataset of Python PR diffs (`diff.patch` + `expected.json`, optional `repo/` snapshot per case).
- A strict matcher: same file, overlapping line range, same category.
- Precision, recall, F1, false alarms on clean PRs, injection detection, hallucinated-line rate, plus LLM calls, tokens, and latency per case.
- At least one prompt-injection case and clean PRs to measure false alarms.
- `evals/matrix.yaml` runs the same cases through multiple harness YAML configs (for example diff-only vs repo-aware, solo vs specialists, fast vs strong judge).
- Results are written to `evals/results.md` and `evals/results.json` from real benchmark runs; no response cache is required.

The eval code is mandatory for the project but offline/manual-only and never imported by `harness/orchestrator.py`.

---

## Roadmap

| Phase | Outcome |
|---|---|
| 5 | Deterministic finding filter ✅ |
| 6 | Deterministic validation checks ✅ |
| 7 | Agent runtime with timeouts, retries, statuses ✅ |
| 8 | Validation, security, and performance agents ✅ |
| 9 | Harness config and component registry |
| 10 | Observability and run budgets |
| 11 | Model provider routing |
| 12 | Judge and comment renderer |
| 13 | Artifact store and context broker |
| 14 | Context providers and memory |
| 15 | Custom `review-tools` MCP server |
| 16 | Harness-driven review orchestrator |
| 17 | Official GitHub MCP integration |
| 18 | Local-first review CLI with `--harness` |
| 19 | GitHub Actions PR review workflow |
| 20 | Mandatory harness evaluation and benchmark matrix |
| 21 | Eval workflow and benchmark report |
| 22 | Demo, documentation, and final verification |

Detailed acceptance criteria and commit messages are in [`PLAN.md`](PLAN.md).

---

## Contributing

- Read [`AGENTS.md`](AGENTS.md) before changing code.
- Implement one `PLAN.md` phase at a time.
- Run `uv run ruff check .` and `uv run pytest -q` before reporting done.
- Keep the fast test suite free of network, Docker, and real LLM calls.
- Never commit secrets, `.env`, caches, or logs.
- Keep the eval suite mandatory for the project but offline/manual-only; never wire it into the PR-time pipeline.

---

## License

Released under the terms in [`LICENSE`](LICENSE).
