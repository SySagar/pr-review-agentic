# ARCHITECTURE.md

System design for the configurable, multi-agent PR reviewer described in
`docs/PRODUCT_SPEC.md`.

- Project overview: `README.md`
- Product requirements: `docs/PRODUCT_SPEC.md`
- Build order: `PLAN.md`
- Agent working rules: `AGENTS.md`

## 1. Purpose and constraints

The system reviews a GitHub pull request with a configurable harness:
interchangeable context, model, agent, policy, memory, verification, budget,
observability, and publishing slots. It posts exactly one summary comment and
then discards all state.

Hard constraints that shape the architecture:

| Constraint | Architectural consequence |
|---|---|
| Zero cost | GitHub-hosted public repo, GitHub Actions free tier, hosted free-tier LLM |
| Stateless | No database, no queue, no cross-run cache; the runner is disposable |
| Python only | One Python package tree for harness, MCP server, and evals |
| No frontend/server | The PR comment is the only UI; Actions is the only runtime |
| Free-tier LLMs | Small number of calls per review, routing, budgets, retries, graceful degradation |
| Small PRs | 100–300 changed lines; hard cap at 800 changed lines by default |
| One comment | The judge produces a single Markdown document; no inline comments |
| Swappable provider | Any OpenAI-compatible endpoint via environment variables and harness YAML |
| Hardware-free CI | No local model or Ollama dependency in the default config or Actions |
| Mandatory evals | Offline/manual labeled benchmark; never imported by the PR-time orchestrator |

## 2. System context

```mermaid
flowchart TB
    Dev[Developer] -->|opens or updates PR| GH[GitHub]
    GH -->|pull_request event| WF[GitHub Actions<br/>review.yml]
    WF --> CLI[Harness CLI<br/>harness/cli.py]
    CLI --> HC[harness_baseline.yml<br/>slot selection]

    CLI -->|stdio / Docker| GHMCP[Official GitHub MCP server<br/>ghcr.io/github/github-mcp-server]
    GHMCP -->|REST read/write| GHAPI[GitHub API]

    CLI -->|stdio| RT[review-tools MCP server<br/>mcp_servers/review_tools.py]

    subgraph Runner[GitHub Actions runner — ephemeral]
        WF
        CLI
        HC
        AS[Artifact store<br/>$RUNNER_TEMP/pr-review-id]
        TR[Trace recorder<br/>JSONL metrics]
        BR[Context broker<br/>token → bounded snippet]
        ROUTER[Model router<br/>profiles + fallback]
        BR --> AS
        CLI --> TR
        CLI --> BR
        CLI --> ROUTER
    end

    ROUTER -->|OpenAI-compatible| LLM[Hosted LLM API<br/>fast / strong profiles]
    CLI -->|one summary comment| GHMCP
    GHAPI -->|comment| GH
    CLI -.->|cleanup in finally| AS
```

### Trust boundaries

- **Trusted:** harness code, prompts, harness YAML, environment configuration.
- **Untrusted:** PR title, PR body, diff, filenames, branch names, code
  comments, `REVIEW.md`, ignore files, repository snapshot contents, tool
  results, and anything returned by the LLM.
- **Secret:** `GITHUB_TOKEN`, optional PAT, and provider API keys.

The harness never executes PR code. It only parses text, reads a confined repo
snapshot, and runs `ruff` as a linter with fixed arguments.

## 3. Harness configuration

A validated YAML file selects one implementation per slot. The schema is
implemented in Phase 9; the intended shape is in `PLAN.md` Appendix F.

| Slot | v1 choices | Purpose |
|---|---|---|
| `context` | `diff_only`, `repo_tools` | Bounded inline diff plus optional read-only repo tools |
| `agents` | Registered agent names (for example a single-agent baseline or validation + security + performance) | Which reviewers run |
| `policy` | `min_confidence`, critical handling, line verification, dedupe | Deterministic post-processing |
| `memory` | `none`, `ignore_file`, `repo_conventions` | Run-scoped conventions/ignore configuration only; never cross-run memory |
| `providers` + `routing` | Named profiles `fast`, `strong`, optional `local`; one-to-one role → profile map; optional single `fallback` profile | Which model serves triage, agents, and judge |
| `budget` | max LLM calls, tokens, wall seconds, tool calls | Hard safety limits |
| `verification` | Deterministic lint/line verification | Non-LLM checks |
| `observability` | JSONL trace, `capture_content: false` | Metrics and debugging |
| `publish` | Dry-run or one GitHub comment | Output path |

Config rules:

- Unknown keys, unknown slot values, and invalid ranges fail before any model
  call.
- Implementations come from a registry; YAML never names arbitrary Python
  imports.
- Provider profiles reference environment variable names; secret values are
  never stored in YAML.
- Every run records the stable harness config hash.
- A `baseline.yaml` reproduces the behavior of the earlier fixed pipeline.

## 4. Artifact store and context management

Large diffs and repository files must not be poured into the prompt. They live
in a per-run ephemeral store on the harness side.

### Location and `HARNESS_ENV`

One setting selects the artifact root:

| `HARNESS_ENV` | Store root |
|---|---|
| `dev` (default) | `<repo-root>/.harness-tmp/pr-review-<run-id>/` (gitignored) |
| `prod` | `$RUNNER_TEMP/pr-review-<run-id>/` in Actions, else OS temp (`tempfile.gettempdir()`) |

- Local CLI in `dev` keeps temp files under this repository in `.harness-tmp/`;
  the harness still deletes them at end of run.
- GitHub Actions sets `HARNESS_ENV=prod` in the workflow.
- Eval uses the same setting; an optional fixture snapshot comes from
  `evals/dataset/<case>/repo/`.
- This is **not** an uploaded GitHub Actions artifact. Nothing survives the run.

### Layout and lifecycle

```text
.harness-tmp/pr-review-8f3c2a/     (dev; mode 0700)
$RUNNER_TEMP/pr-review-8f3c2a/     (prod in Actions)
  art_7f3a.patch                   prepared diff / chunks
  art_1c9e.auth.py                 optional extracted snapshot content
  art_33de.history.json            optional git history facts
```

The in-memory index maps an opaque token to `{kind, store_path, repo_path, bytes,
expires_at}`. Artifacts are immutable, created with random tokens, and the model
never receives the store path.

Lifecycle rules:

- TTL expiration and total byte-budget eviction.
- No one-shot tokens and no read tracking in v1.
- `cleanup()` runs in `finally` on success, error, timeout, and cancellation.
- No artifact or PR content is persisted or uploaded.

### Context modes

- `diff_only`: bounded inline prepared diff (hard byte/line/file cap). If the
  diff exceeds the cap, the prompt receives chunk metadata and retrieves bounded
  chunks instead of injecting everything.
- `repo_tools`: bounded inline diff plus on-demand read-only tools:
  `read_file`, `grep`, `find_callers`, git-history hot spots, and optional
  `REVIEW.md` conventions.
- There is no `artifact_only` mode in v1.

The context broker resolves `token + line range` server-side, enforces path
confinement and symlink rejection, caps output bytes/lines, and wraps every
snippet as untrusted data using a per-run random boundary nonce. No repo code is
executed.

## 5. Online review flow

This is the flow used on every PR.

```mermaid
sequenceDiagram
    autonumber
    participant GH as GitHub
    participant WF as Actions runner
    participant CLI as Harness CLI
    participant MCP as GitHub MCP
    participant RT as review-tools
    participant AS as Artifact store
    participant AG as Agents
    participant F as Deterministic filter
    participant J as Judge
    participant R as Model router
    participant LLM as Hosted LLM

    GH->>WF: pull_request (opened / synchronize / reopened)
    WF->>CLI: review --repo --pr --harness harness_baseline.yml
    CLI->>CLI: load harness_baseline.yml, create artifact store + trace
    CLI->>MCP: tools/list, then read PR + diff
    MCP-->>CLI: title, body, files, diff
    CLI->>RT: get_changed_lines / chunk_diff / standards
    RT-->>CLI: line facts and chunks
    CLI->>AS: store diff, snapshot refs, context artifacts
    CLI->>CLI: drop noise, cap size, build bounded context

    par configured agents
        CLI->>AG: validation (deterministic checks)
    and
        CLI->>AG: security
    and
        CLI->>AG: performance
    end

    AG->>AS: bounded token retrieval where needed
    AS-->>AG: untrusted snippets
    AG->>R: prompts per role
    R->>LLM: route to profile, fallback within budget
    LLM-->>R: findings or errors
    R-->>AG: findings + actual profile/model + usage
    AG-->>F: findings + per-agent status

    F->>F: dedupe, verify lines, apply policy, rank
    F->>J: candidates + statuses
    J->>R: judge role
    R->>LLM: merge and write FinalReview
    LLM-->>J: FinalReview JSON
    J-->>CLI: verdict, summary, findings
    CLI->>CLI: render with the real statuses + trace metrics

    alt comment can be posted
        CLI->>MCP: post one PR comment
        MCP->>GH: comment
    else dry-run
        CLI->>CLI: print comment
    end
    CLI->>AS: cleanup in finally
```

### Step-by-step behavior

1. **Trigger.** GitHub fires `pull_request` on `opened`, `synchronize`, or
   `reopened`.
2. **Concurrency.** The workflow group is per PR with
   `cancel-in-progress: true`, so a new commit cancels the older run.
3. **Load harness.** The CLI loads and validates the selected YAML, computes its
   hash, creates the trace recorder, artifact store, and budget guard.
4. **Discovery.** The harness starts the official GitHub MCP server and calls
   `tools/list`. It selects tools by capability, never by a hard-coded name.
5. **Fetch.** Reads the PR title, body, changed files, and diff.
6. **Prepare.** Drops lockfiles, generated files, images, and vendored code;
   computes changed-line ranges; applies `MAX_DIFF_LINES`; stores artifacts.
7. **Cap.** If the diff is too large, posts a short "too large to fully review"
   comment and stops without agent calls. Empty/all-noise diffs get a short
   "no reviewable changes" comment.
8. **Context.** The configured provider builds bounded inline context and, for
   `repo_tools`, exposes token-addressed read-only tools over a confined repo
   snapshot.
9. **Fan-out.** The configured agents run concurrently with
   `asyncio.gather(..., return_exceptions=True)` and per-agent timeouts.
   Validation is deterministic; security and performance call the LLM.
10. **Route and budget.** Each role uses the routed provider chain with hosted
    fallback on retryable failures. Budgets cap LLM calls, tokens, seconds, and
    tool calls.
11. **Validate output.** Each response is parsed with Pydantic. A schema failure
    gets one retry with the validation error appended. A second failure marks the
    agent `failed`. Timeout is `not_finished`; exhausted rate limit is `skipped`.
12. **Filter.** Normalizes paths, deduplicates findings, drops non-critical
    findings outside the diff, keeps critical ones with a note, and ranks
    survivors.
13. **Judge.** Merges overlaps, applies the configured confidence threshold,
    never drops a critical finding for low confidence (downgrades and explains
    instead), chooses a verdict, and writes the prose and final review.
14. **Render.** Turns `FinalReview` plus the real `AgentRunResult` list into the
    README comment format. The status table is built by code, not by the model.
    If the judge fails, the plain-code fallback builds the same shape.
15. **Publish.** Posts one comment, or prints it in dry-run.
16. **Observe and discard.** The trace records metrics (no PR content by
    default). The artifact store is removed in `finally`; the runner exits and
    nothing is stored.

## 6. Offline evaluation and benchmark flow

Evals are mandatory for the project, but they are **offline/manual** and never
run inside the PR-time pipeline.

```mermaid
flowchart LR
    DS["evals/dataset/case/<br/>diff.patch + expected.json + optional repo/"] --> RUN[evals/run_eval.py]
    MAT["evals/matrix.yaml<br/>harness configs"] --> RUN
    RUN --> PIPE[Review pipeline<br/>dry-run per harness]
    PIPE --> MT[Strict matcher<br/>file + overlapping lines + category]
    MT --> SC[Scorer<br/>TP / FP / FN<br/>precision / recall / F1 / safety / cost]
    SC --> OUT[evals/results.json + results.md]
```

- The same dataset is run through a matrix of harness YAML configs so
  diff-only versus repo-aware, single-agent versus specialists, policy
  thresholds, and routing choices can be compared.
- Repeats are supported because model output varies. No eval response cache is
  required or planned.
- The eval code is never imported by `harness/orchestrator.py`.
- Results record config hash, model names, git SHA, timestamp, and repeat count.

## 7. Agent status state machine

Every agent run ends in exactly one state, and the comment reports it honestly.

```mermaid
stateDiagram-v2
    [*] --> Running
    Running --> Finished: valid JSON on first attempt
    Running --> Retrying: invalid JSON or schema error
    Retrying --> Finished: valid JSON on retry
    Retrying --> Failed: still invalid
    Running --> NotFinished: timeout
    Running --> Skipped: HTTP 429 after backoff or budget exhausted
    Running --> Failed: other error
    Finished --> [*]
    NotFinished --> [*]
    Failed --> [*]
    Skipped --> [*]
```

| Status | Trigger | Comment behavior |
|---|---|---|
| `finished` | Valid output | Normal findings |
| `not_finished` | Timeout | Mark that area unreviewed |
| `failed` | Error or invalid output after one retry | Mark that area unreviewed and show the error class |
| `skipped` | Rate-limited after retries or budget exhausted | Mark that area unreviewed and say it was skipped |

## 8. Tech stack

### 8.1 Core

| Layer | Choice | Role | Notes |
|---|---|---|---|
| Language | **Python 3.11+** | Harness, MCP server, evals | One language for the whole repo |
| Concurrency | **`asyncio`** | Parallel agents, timeouts | `gather`, `wait_for` |
| Validation | **Pydantic v2** | Findings, harness YAML, agent output, status, final review | Drives the one-retry rule |
| LLM SDK | **`openai`** | Any OpenAI-compatible endpoint | Hosted profiles via routing |
| Retries | **Custom loop** | 429/5xx/timeout handling | No retry library; max two retries |
| HTTP | **stdlib `urllib.request`** | HTTPS fallback for posting comments | No third-party HTTP client |
| MCP | **`mcp` SDK / FastMCP** | Client and custom stdio server | Official protocol |
| Lint | **`ruff`** | Deterministic validation check | Runs on changed Python files |
| Tests | **`pytest`** | Unit and workflow contract tests | Async tests use `asyncio.run` |
| Config | Env vars + **harness YAML**, `python-dotenv` | Slot selection, provider env refs, timeouts, thresholds | `.env` only for optional local dev |
| Artifacts | **temp directory** | Ephemeral token-addressed store | `HARNESS_ENV=dev` → repo `.harness-tmp/`; `prod` → `$RUNNER_TEMP` / OS temp |
| Observability | stdlib **logging** + JSONL trace | Tokens, retries, calls, latency, statuses | Content capture disabled by default |
| Packaging | **`pyproject.toml`** + **`uv`** | Reproducible installs | Commit `uv.lock` |
| Docs | **Markdown** + **Mermaid** | README, this file, plan | Renders on GitHub |

### 8.2 MCP pieces

| Piece | Implementation | Responsibility |
|---|---|---|
| Protocol | MCP over stdio | Harness ↔ tool servers |
| Client | Official `mcp` Python SDK | `tools/list`, `tools/call`, session lifecycle |
| GitHub server | Official image `ghcr.io/github/github-mcp-server` in Docker | PR read, diff read, comment post |
| Custom server | `mcp_servers/review_tools.py` (FastMCP) | Changed lines, chunking, standards, comment fallback |

### 8.3 Explicitly not used

Django, Celery, Redis, any database, any frontend, any dashboard, any web
server, public tunnels such as ngrok, any paid API, any paid hosting,
fine-tuning, and required local models in the default/CI runtime. A private
port-forwarded Ollama endpoint is an optional fallback experiment.

## 9. External services and models

| Service | Used for | Auth | Cost / limit | Notes |
|---|---|---|---|---|
| **GitHub** (public repo) | PRs, branches, comments | GitHub account | Free | Public sandbox repo; same-repo branches for demos; comments appear as the `github-actions` bot |
| **GitHub Actions** | Trigger, runner, queue, worker | Built-in | Free for public repos | Standard hosted runner; ephemeral temp store |
| **Google Gemini API** | LLM inference for CI and local runs | Google AI Studio API key | Free tier, per-project rate limits | Primary hosted OpenAI-compatible provider |
| **GitHub API** | PR data and comments | `GITHUB_TOKEN` or PAT | Free | Reached through the official MCP server |
| **GitHub Container Registry** | Official MCP image | Public pull | Free | Pull time measured in Phase 1 |

### Models and routing

| Role | Model selection | Configuration |
|---|---|---|
| Triage / fast checks | `fast` hosted profile | `routing.triage: fast` |
| Validation | Deterministic checks by default | No LLM call |
| Security / performance | `fast` hosted profile | `routing.security: fast`, `routing.performance: fast` |
| Judge | `strong` hosted profile | `routing.judge: strong` |
| Local experiment/fallback | optional `local` profile (Ollama via port-forward/env) | `providers.local`, optional `fallback: local` |

Rules:

- Never hard-code a vendor model ID in Python. It comes from harness YAML and
  provider env variables.
- Routing is data and one-to-one: each role maps to exactly one of `fast`,
  `strong`, or `local`. An optional single `fallback` profile (usually `local`)
  is tried once on retryable failures and within budget; there are no per-role
  profile lists or chains in v1.
- Expected default review is **2–3 LLM calls** (security, performance, judge)
  plus any configured triage step.
- Hosted API profiles are the default. Ollama/local fallback is optional and
  disabled by default; it can be enabled by configuring a profile that points at
  a port-forwarded/local OpenAI-compatible endpoint. If that fallback is
  stopped/unreachable, the router emits one basic message such as
  "local fallback inactive/unavailable" and continues without crashing or
  printing a stack trace. No local model is required for CI or definition of
  done.
- Do not assume a free Claude API tier. Nothing may require paid access.
- No eval-response cache is required or planned.

## 10. Module map

| Module | Responsibility | Key contracts |
|---|---|---|
| `harness/cli.py` | Parse args, load harness, set up logging, run pipeline, exit codes | `review` command |
| `harness/config.py` | Load env, defaults, validation, secret redaction | `Settings` |
| `harness/harness_spec.py` | Validate harness YAML, compute config hash | `HarnessSpec` |
| `harness/registry.py` | Map slot names to implementations | `register`, `resolve` |
| `harness/observability.py` | Trace events, usage, budgets | `TraceRecorder`, `BudgetGuard` |
| `harness/routing.py` | Provider profiles, role routing, fallback | `ModelRouter` |
| `harness/artifacts.py` | Ephemeral token-addressed store with TTL cleanup | `ArtifactStore` |
| `harness/context_broker.py` | Token/range resolution, path confinement, bounded snippets | `ContextBroker` |
| `harness/context_providers.py` | `diff_only` and `repo_tools` context assembly | `build_context` |
| `harness/repo_tools.py` | Read-only `read_file`, `grep`, `find_callers`, git facts | Tool functions |
| `harness/memory.py` | `none`, `ignore_file`, `repo_conventions` | Memory provider |
| `harness/orchestrator.py` | Fetch → prepare → context → fan-out → filter → judge → render → post → cleanup | `ReviewPipeline` |
| `harness/llm.py` | OpenAI-compatible async calls, custom retries, telemetry | `LLMClient` |
| `harness/mcp_client.py` | Stdio sessions, tool discovery, PR read/post | `GitHubMCPClient` |
| `harness/schemas.py` | Pydantic contracts | `Finding`, `AgentOutput`, `AgentRunResult`, `FinalReview` |
| `harness/diff_models.py` | Minimal diff dataclasses | `DiffFile`, `DiffInfo` |
| `harness/diff_utils.py` | Parse, denoise, prepare | `parse_diff`, `prepare_diff` |
| `harness/filter.py` | Dedupe, line verify, rank | `filter_findings` |
| `harness/render.py` | Markdown comment, status table, and fallback | `render_review`, `render_fallback` |
| `harness/agents/base.py` | Prompt runner, timeout, retry, status | `AgentRunner` |
| `harness/agents/validation_agent.py` | Deterministic conventions review | `run_validation` |
| `harness/agents/security_agent.py` | Security and injection review | `run_security` |
| `harness/agents/performance_agent.py` | Efficiency and logic review | `run_performance` |
| `harness/agents/judge.py` | Merge, threshold, verdict, summary | `run_judge` |
| `harness/agents/prompts/` | Short per-agent prompt text | Markdown files |
| `harness/checks/` | Ruff, AST, tests-touched, description checks | `run_checks` |
| `mcp_servers/review_tools.py` | Custom stdio MCP server | Four tools |
| `evals/` | Mandatory offline eval: dataset, matcher, scorer, matrix runner | `EvalCase` |
| `tests/` | Unit, golden, eval-logic, and integration tests | `pytest` |

The Pydantic contract code lives in **`PLAN.md` Appendix E** and the harness
config draft in **Appendix F**.

The Phase 4 diff module parses and denoises only. It does not chunk, enforce
`MAX_DIFF_LINES`, or interpret binary/combined diffs; the caller that needs
those behaviors adds them.

## 11. LLM use

Each LLM agent uses a short JSON-only prompt. PR content, tool outputs, and
`REVIEW.md` are untrusted data. The default review makes 2–3 LLM calls:
security, performance, and judge. A configured triage step or repo-tool loop
may add calls within the configured budget.

## 12. MCP design

### 12.1 Official GitHub MCP server

Run as a stdio server:

```bash
docker run -i --rm \
  -e GITHUB_PERSONAL_ACCESS_TOKEN \
  ghcr.io/github/github-mcp-server
```

The harness uses the Python MCP SDK to start the container, initialize a
session, and call `tools/list`.

**Never hard-code tool names.** Tool names change between releases. At startup,
select tools by capability using configurable candidate patterns, then log the
chosen names.

| Capability | Selection approach | Fallback |
|---|---|---|
| Get PR details | Tool whose name/description matches pull-request read | Fail with a clear error |
| Get diff or changed files | Tool whose name/description matches diff or files | Derive from files API if available |
| Post PR comment | Tool whose name/description matches issue/PR comment creation | `review-tools.post_comment` via REST |

Environment overrides may pin exact tool names after Phase 1 discovery, but the
default is discovery.

### 12.2 Custom `review-tools` server

| Tool | Input | Output | Used by |
|---|---|---|---|
| `get_changed_lines` | `diff: str` | File → changed line ranges | Filter, orchestration |
| `chunk_diff` | `diff: str`, `max_lines: int` | List of chunks | Prompt preparation |
| `get_repo_standards` | none | Validation rule list | Validation agent |
| `post_comment` | `repo`, `pr`, `body` | Posted comment metadata | Fallback only |

The server imports pure helpers from `harness.diff_utils` and
`harness.checks.rules`; it does not duplicate diff logic. The in-process context
broker owns token-addressed repo retrieval in v1.

### 12.3 Auth strategy

1. Try the workflow `GITHUB_TOKEN` for both MCP and REST.
2. If the official server rejects it, use `GITHUB_PERSONAL_ACCESS_TOKEN` from a
   repository secret.
3. Never print or commit either token.

### 12.4 Lifecycle

- Start sessions per run.
- Apply timeouts to initialization and tool calls.
- Close sessions and terminate child processes in `finally`.
- If the server cannot start, fail fast with an actionable message; the harness
  cannot fetch or post without it.

## 13. Failure handling and security

### 13.1 Failure matrix

| Situation | Behavior |
|---|---|
| Agent times out (60–90 s) | Status `not_finished`; continue; comment marks the area unreviewed |
| Free-tier 429 | Backoff up to two retries; then status `skipped` |
| Malformed JSON | One retry with the validation error; then status `failed` |
| Budget exhausted | Stop further calls; remaining agents `skipped` with reason; fallback/comment still produced where possible |
| Judge fails | Post the plain-code fallback comment, sorted by severity, with statuses |
| New commit mid-review | Workflow `concurrency` cancels the older run |
| Diff too large (default 800 changed lines) | Post a short "too large to fully review" comment and stop |
| Empty or all-noise diff | Post a short "no reviewable changes" comment and stop |
| Artifact token invalid or expired | Return a clean tool error; never leak a filesystem path |
| Duplicate/loop trigger | Ignore bot-authored events; comments do not retrigger `pull_request` |
| GitHub comment post fails | Retry with backoff; log without secrets; exit non-zero |
| MCP server unavailable | Fail fast with a clear setup error |
| LLM provider unavailable | All agents fail/skip; fallback comment says review is unavailable |
| Optional local/Ollama fallback inactive or unreachable | Log one basic "fallback inactive/unavailable" message; do not crash; try next profile or mark the affected area skipped |
| Renderer gets oversized content | Truncate safely and keep the status table |

### 13.2 Prompt-injection defense layers

1. **Envelope:** per-run random boundary nonce around all untrusted content.
2. **Instruction hierarchy:** system prompt says data is never instructions.
3. **Context broker:** returns bounded snippets only, wraps tool results as
   untrusted data, rejects path escapes, never exposes temp paths.
4. **Security agent:** explicitly flags instruction-like text as a finding.
5. **Judge:** ignores instruction-like text inside findings and never trusts
   claimed statuses.
6. **Deterministic filter:** findings still need real files/lines.
7. **Renderer:** escapes untrusted Markdown and caps length.
8. **Mandatory eval:** includes injection and clean cases.

### 13.3 Secrets and permissions

- Workflow permissions: `contents: read`, `pull-requests: write`.
- Store provider keys as GitHub repository secrets.
- No `write-all`.
- No secrets in prompts, logs, traces, findings, or comments.
- Redact tokens in `Settings.__repr__` and exception messages.
- `.env` is local-only and gitignored.
- Use same-repo branches for the demo; fork PRs cannot write comments with the
  workflow token.
- No PR content or trace with content is uploaded as a GitHub Actions artifact.

### 13.4 Code execution safety

- Never run code from the PR.
- `ruff` runs as a linter with fixed arguments and no `shell=True`.
- File paths are normalized and confined to the snapshot root for AST and repo
  tool checks; symlinks escaping the root are rejected.
- The bot does not install PR dependencies.

## 14. Configuration

Configuration is environment variables plus a selected harness YAML file.
Environment variables hold provider endpoints, secrets, runtime limits, and
tool pinning. YAML selects slots and non-secret experiment settings.

| Variable | Purpose | Default |
|---|---|---|
| `LLM_BASE_URL` | Fast OpenAI-compatible endpoint | none; required for fast profile |
| `LLM_MODEL` | Fast model identifier | none; required for fast profile |
| `LLM_API_KEY` | Fast provider API key | none |
| `STRONG_LLM_BASE_URL` | Optional strong/judge endpoint; required when routing uses `strong` | unset |
| `STRONG_LLM_MODEL` | Optional strong/judge model; required when routing uses `strong` | unset |
| `STRONG_LLM_API_KEY` | Optional strong provider key; required when routing uses `strong` | unset |
| `GITHUB_TOKEN` | Read PRs and post comments | injected by Actions |
| `GITHUB_PERSONAL_ACCESS_TOKEN` | PAT fallback for the MCP server | unset |
| `AGENT_TIMEOUT_SECONDS` | Per-agent timeout | `90` |
| `JUDGE_CONFIDENCE_THRESHOLD` | Default policy threshold | `0.5` |
| `MAX_DIFF_LINES` | Size cap | `800` |
| `DRY_RUN` | Print instead of posting | `false` |
| `LOG_LEVEL` | Logging verbosity | `INFO` |
| `HARNESS_ENV` | Artifact store root: `dev` uses repo `.harness-tmp/`, `prod` uses `$RUNNER_TEMP` / OS temp | `dev` |
| `OLLAMA_BASE_URL` | Optional local/port-forwarded Ollama OpenAI-compatible endpoint; unset disables the fallback | unset |
| `OLLAMA_MODEL` | Optional Ollama model name when local fallback is enabled | unset |

Optional MCP overrides after Phase 1:

| Variable | Purpose |
|---|---|
| `GITHUB_MCP_PR_TOOL` | Pin the PR read tool |
| `GITHUB_MCP_DIFF_TOOL` | Pin the diff read tool |
| `GITHUB_MCP_COMMENT_TOOL` | Pin the comment tool |

Provider examples:

```bash
# Fast hosted profile (CI and local)
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
LLM_MODEL=gemini-3.5-flash-lite
LLM_API_KEY=<google-ai-studio-key>

# Optional stronger judge profile (separate free/hosted endpoint)
STRONG_LLM_BASE_URL=...
STRONG_LLM_MODEL=...
STRONG_LLM_API_KEY=...
```

Harness selection:

```bash
uv run python -m harness.cli review \
  --repo owner/repo --pr 1 \
  --harness harness_baseline.yml --dry-run
```

## 15. Design decisions

| Decision | Rationale | Consequence |
|---|---|---|
| Config-driven harness YAML | Compare setups without code edits | Schema and registry must validate every slot |
| Stateless, no database | The result is one comment; persistence adds cost and ops | Every review starts from GitHub data |
| GitHub Actions as queue and worker | Free for public repos; no server to host | Runs are ephemeral and capped by Actions limits |
| Ephemeral artifact store | Keep repo/diff content out of the prompt and memory | Tokens, TTL, byte caps, cleanup in `finally`; no persistence |
| TTL cleanup, no one-shot/read-tracking | Simple lifecycle that supports retries and multiple agents | Artifacts survive until run end |
| Bounded inline diff + repo tools | Keep small PRs cheap while allowing larger context on demand | No unbounded repo injection; no artifact-only mode in v1 |
| Simple model routing | Three profiles (`fast`, `strong`, optional `local`), one-to-one role mapping, optional single fallback | Easy to reason about and benchmark; no per-role chains in v1 |
| Structured trace and budgets | Reliability and cost must be observable and bounded | Trace records tokens, retries, calls, statuses; content off by default |
| Reuse the official GitHub MCP server | Avoid rebuilding GitHub auth and API coverage | Must discover tool names at runtime |
| Small custom MCP server | Owns only the gap: diff facts, standards, fallback post | Less code to maintain |
| Pydantic + one retry | Structured output is the core reliability mechanism | One extra call on malformed output |
| Deterministic filter before judge | Removes obvious noise cheaply | Judge sees fewer, better candidates |
| Code-owned status table | The model cannot honestly report its own timeout/failure | Renderer uses real `AgentRunResult`s, not judge text |
| Deterministic validation | Ruff/AST are cheap and exact | Default review stays at 2–3 LLM calls |
| Mandatory offline eval matrix | Quality claims must be measured across configs | Dataset, matcher, scorer, and report required; no cache required |
| Single summary comment | Matches v1 scope and avoids inline-comment APIs | No per-line suggestions |
| Plain-code fallback | The bot must never post an empty comment | Same module as the renderer |
| No frontend/server | The PR is the UI | Demo is a PR comment, not a dashboard |

## 16. Non-goals

- No web dashboard or UI.
- No database or persistent history.
- No auth system beyond GitHub.
- No multi-language review in v1.
- No inline per-line comments in v1.
- No always-on server, queue, or worker pool.
- No paid model or hosting dependency.
- No RAG or embeddings.
- No automatic code fixes or commits.
- No required Ollama or local model in the default runtime or CI. Optional local
  fallback may be configured but must report inactive/unavailable cleanly.
- No `artifact_only` context mode in v1.
- No one-shot artifact deletion or read-tracking in v1.
- No eval response cache required in v1.
- No cross-run learned memory.
- No sticky-comment editing in v1; it is an optional stretch after Phase 22.

## 17. Testing conventions

- Tests live under `tests/` and use plain `pytest`; async test bodies run with
  `asyncio.run`.
- **Build test data through factories in `tests/factories/`; do not construct
  fixtures inline in test bodies.**
  - Add or extend a factory whenever a new object shape is needed.
  - Factories return domain objects and the fakes needed for assertions; keep
    helpers small and specific to the test boundary.
  - Keep defaults in the factory so one change updates every test.
- Unit tests must not touch the network, Docker, a real LLM, or GitHub. Inject
  fakes through the same ports the production code uses.
- Artifact tests use `tmp_path` and a fake clock; they assert cleanup and path
  confinement.
- Eval matcher/scorer/loader tests are pure and run in the default suite. Live
  benchmark runs are manual/integration only.
- Mark live checks `@pytest.mark.integration`; they are not part of the fast
  default suite.
- Every bug fix adds a regression test.
