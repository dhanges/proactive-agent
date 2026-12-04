# proactive-agent
A multi-agent, autonomous coding agent that monitors your repository, identifies bugs, performance bottlenecks, dead code, and zombie dependencies. It generates fixes, validates them against generated tests in an isolated sandbox, and queues them for one-click review (or applies them directly with `AUTO_APPLY=true`) — without a single user prompt.

It is triggered by any file save. Its every action is permanently logged with full oversight through the audit dashboard.
## Demo
![Dashboard Audit Log](dashboard.png)
![Dashboard Analysis Report](dashboard_report.png)
![Dashboard Prompt Panel](dashboard_prompt_panel.png)
![Architecture](proactive-agent.png)
## Quickstart
 
**Prerequisites:** Docker, Docker Compose, and an OpenAI API key.
 
```bash
# 1. Clone the repo
git clone https://github.com/dhanges/proactive-agent
cd proactive-agent
 
# 2. Add your API key
cp .env.example .env
# edit .env and add your OPENAI_API_KEY
 
# 3. Build the sandbox image once, before first use (needs network)
make sandbox-image

# 4. Start everything
docker compose up
 
# 5. Open the dashboard in your browser
# http://localhost:8000
```
 
Neo4j, Postgres, and the API launch together.
 
**First run:**

1. Enter your repo path in the Watcher panel (e.g. /app/sample_repo)
2. Click Start Watch. It will scan the repository first, then begin watching.
3. Edit any .py file and save; this will trigger the pipeline. You can observe it fire in real time.
4. Review the validated fix in the Pending Fixes panel and approve or reject it. Nothing is written to your files until you approve.
## How It Works
 
### The Pipeline
| Step | Component | Action |
|------|-----------|--------|
| 1 | **Parser** | tree-sitter re-parses the changed file |
| 2 | **Structure DB** | Neo4j graph updated with new nodes and relationships |
| 3 | **Complexity Analyser** | Big-O analysis runs on every function (static + LLM) |
| 4 | **Analyst Agent** | Queries the graph, reads source code, identifies the most severe issue |
| 5 | **Architect Agent** | Generates a complete code fix using graph context |
| 6 | **Test Generator** | Generates test cases (first attempt only) |
| 7 | **Validator Agent** | Rejects fixes that don't parse, then two-pass validation: a baseline run on the original file, then the fixed file passes only if no previously-passing test stops passing |
| 8 | **Commit Tool** | Queues the validated fix as a pending proposal; approving it writes the file and the audit ledger row |

> On validation failure, the Architect retries up to 3 times with the previous error as context.

### Baseline Validation
The validator runs two sandbox passes per fix:

**Pass 1 — Baseline:** Runs tests against the original unmodified file. Records which tests pass and which were already failing before any fix.
**Pass 2 — Fixed file:** Runs the same tests against the patched file.
A fix passes if `baseline_passing − fixed_passing = ∅` — every test that passed before still passes — and the test module still imports. Tests are compared by name. Pre-existing failures in unrelated functions are ignored entirely. This means a fix to `bubble_sort` is never blocked by a pre-existing bug in `get_first`. A fix that doesn't parse is rejected before any sandbox run.

### The Three Databases

| Database | Technology | Purpose |
|----------|-----------|---------|
| Structure DB | Neo4j | Live dependency graph of the entire codebase — files, functions, classes, call relationships, inheritance, complexity scores |
| Shared State | Python dataclass | Working memory passed between agents during one pipeline run |
| Audit Ledger | PostgreSQL | Permanent record of every commit — what changed, why, complexity before/after, test results |

### The Agents
**Complexity Analyzer**
Two-layer Big-O analysis. Layer 1 is rule-based static analysis using tree-sitter AST patterns — handles O(1), O(n), O(n²), O(n log n), O(n³) without any LLM calls. Layer 2 sends uncertain cases (recursion, while loops, break) to the configured LLM. Runs on every file change before the Analyst.

**Analyst Agent**
Queries Neo4j for the changed file's dependency context, reads the source code, and identifies one issue by strict priority: (1) guaranteed runtime errors, (2) logic bugs with a concrete failing input, (3) user prompt requests, (4) time complexity O(n²) or worse. Returns a structured IssueReport with exact line numbers and entities involved.

**Architect Agent**
Takes the Analyst’s IssueReport and queries Neo4j for full dependency context — what calls this function, what it calls, which class it belongs to. Sends everything to the configured LLM and receives a complete replacement function, which is spliced in at the function's line range from the graph. In the case of a retry, it includes the previous validation failure as context to prompt a different approach.

**Test Generator**
Given the file and source code, it generates 2-3 test cases (normal input and edge cases) per function and saves them to a 'generated_tests/test_<filename>.py` in the repository. Tests are generated once before the first validation attempt and reused across retries.

**Validation Agent**
Copies the whole repository (minus ignored paths and `.env*` files) with the fixed file and generated tests into a throwaway Docker container, runs pytest, captures the output, and returns pass/fail with full test results. The container has no network, no capabilities, process and memory limits, a read-only mount and a 60 s timeout, and is destroyed after each run. The real codebase is never touched until validation passes and a reviewer approves the fix.

**Commit Tool**
Stores the validated fix as a `pending` proposal in PostgreSQL (`proposed_fixes`) without touching the file. Approving it re-checks that the file hasn't changed since (otherwise it is refused and marked `stale`), writes the fix atomically, records a complete audit entry (diff, complexity change, test results, retry count, who triggered and who approved it), and updates Neo4j node flags. Rejecting it records who and why. `AUTO_APPLY=true` skips the review and writes immediately.

### The Structure DB Schema

**Nodes:** File, Class, Function, Method

**Relationships:** CONTAINS (File → Function/Class), HAS_MEMBER (Class → Method), INHERITS (Class → Class), CALLS (Function/Method → Function/Method, resolved through imports), IMPORTS (File → File, for modules in the same repository)

**Key properties on Function/Method nodes:** complexity, complexity_score, is_buggy, start_line, end_line, params, calls, call_refs, decorators, body_hash. Decorated definitions (`@property`, `@app.get(...)`) are included, and their line range starts at the first decorator.

**Call resolution:** a call links to what the file actually imports under that name (following re-exports and aliases), else to a function defined in the same file, else to a name defined only once in the repository; otherwise it gets no edge. `self.m()` resolves within the class and its bases, and `super().m()` resolves through the bases. An import of an outside package (`os`, `requests`) never links to a same-named repository function.

See [docs/architecture.md](docs/architecture.md) for the full data model.

### Complexity Analysis
 
| Pattern | Complexity | Method |
|---------|-----------|--------|
| No loops, no builtins | O(1) | Static |
| Linear builtins: `set()`, `sum()`, `max()` | O(n) | Static |
| Single input-dependent loop | O(n) | Static |
| Constant range loop: `range(4)` | O(1) | Static |
| Sorting call | O(n log n) | Static |
| Nested loops | O(n²) | Static |
| List comprehension | O(n) | Static |
| While loop | Uncertain | LLM |
| Recursion | Uncertain | LLM |
| Loop with break | Uncertain | LLM |

## Dashboard
 
The web dashboard at `http://localhost:8000` has these panels:
 
**Watcher** — Start/stop file watching, live activity feed showing pipeline events in real time, counters for passed/failed/retried runs.
 
**Audit Logs** — Filterable table of every commit. Filter by entity name or pass/fail status. Shows complexity before/after, test counts, and retry count.
 
**SQL Query** — Direct SQL access to the audit ledger. Write any SELECT query against `audit_ledger`. Preset queries for recent failures, complexity improvements, failure details, and retry statistics.

**User Prompt** — Accepts the filepath and a user prompt and queues it to the analyst for consideration.

**Conflicts** — Enter two branches (and a base, default `main`) to list direct conflicts (a function both branches change) and semantic ones (one branch changes a function's parameters or return statements, the other adds or changes a call to it).

**Report** — Generate a full analysis report for any repository. Shows dead code, zombie dependencies, high-complexity functions, known bugs, and autonomous fixes applied. Downloadable as markdown with safe deletion steps per finding.
 
**Pending Fixes** — Validated fixes waiting for review, each with its diff, test results and who triggered it. Approve or Reject (with an optional reason); your name is sent as `X-Actor` and recorded as the decider.

**DB Status** — Live Neo4j node counts by type, buggy node count, and high-complexity node count.

## Tech Stack
 
| Layer | Technology |
|-------|-----------|
| Language | Python 3.11 |
| AST Parser | tree-sitter |
| Structure DB | Neo4j 5 |
| Audit Ledger | PostgreSQL 15 |
| LLM | OpenAI or Anthropic, per agent (`models.yaml`; default GPT-4o, test generator GPT-4.1) |
| File Watcher | watchdog |
| Sandbox | Docker (ephemeral, no network, read-only, time-limited containers) |
| API | FastAPI + Uvicorn |
| ORM | SQLAlchemy |
| Container Orchestration | Docker Compose |
 
---

## Incremental Updates
**Incremental graph updates**
Each save re-parses only the saved file and patches its part of the graph in one transaction: stale nodes are deleted, the file's outgoing edges are rebuilt, and calls are re-resolved wherever the save can change the result: in files that import it, and for callers of any name it defines or used to define. Every function carries a semantic `body_hash` (its AST without comments, docstring or formatting), so comment- or formatting-only saves update line numbers but skip the LLM steps. `scan` is incremental too; use `scan --full` to rebuild from scratch.

**Save-loop protection**
Before the agent writes a fix (on approval, or immediately with `AUTO_APPLY=true`) it registers the hash of the content it is about to write. The watcher drops the event whose file hash matches (the graph is still updated), while any user edit, even seconds later, triggers normally. Repeated saves of a queued file collapse into one run, and the changed functions from each save are merged. Paths in `generated_tests/`, `.git/`, virtualenvs, build/cache folders, editor temp files, `.gitignore` and `.proactiveignore` are never watched.

## Benchmark

`bench/` is a small planted-issue repository: 5 planted issues (3 logic or runtime bugs, 2 O(n²) loops) and 2 decoys (functions that look suspicious but are correct), one per file, with held-out tests the agent never sees.

```bash
make up                         # Neo4j, Postgres and Docker are needed
python cli.py bench             # real models from models.yaml
python cli.py bench --runs 3    # three real runs plus bench/results/summary.json
python cli.py bench --fake      # offline fake provider (CI runs this)
```

The bench copies the repository to a temp directory, runs the full pipeline on every file with `AUTO_APPLY=true`, then runs the held-out tests in the sandbox. It prints:
- issues detected and issues fixed (a fix counts only if the held-out tests pass)
- false positives, including how many decoys were flagged
- the speedup of each fixed complexity issue, timed in the sandbox on the same input before and after
- p50 and p95 latency per pipeline stage

Every real-model run saves everything it computed to `bench/results/run_<timestamp>.json`: detected, fixed, false positives, decoys flagged and broken, each target's outcome, before and after times and speedup per complexity function, stage p50/p95, tokens, the models and the git commit. With `--runs N` (N > 1) it also writes `bench/results/summary.json` over those runs: detected and fixed out of N × 5, decoys flagged and broken out of N × 2, speedup per function (min, median, max over the runs that fixed it) and tokens per run. Fake runs write no results files.

Every pipeline run, not only bench runs, writes one row per executed stage to the `stage_timings` table: duration, model, time to first token and tokens. The bench runs leave their rows in `audit_ledger` and `stage_timings`, with `triggered_by = bench`.

### Graph size on FastAPI

```bash
make up
python scripts/graph_stats.py   # clones FastAPI 0f7b6fd into /tmp, scans --graph-only --full
```

It counts nodes by label and edges by type with Cypher, for the whole clone and for the `fastapi/` package alone (an edge counts when both ends are in the scope), and writes `bench/results/graph_stats.json`.

## Known Limitations
**Calls on objects of unknown type are only linked when the name is unique**
There is no type inference: `obj.save()` gets no edge when several classes define `save`, and a unique name can still be linked wrongly. Constructor calls create no edge.

**Top-level functions and class methods only**
Nested functions, lambdas and module-level code are not graph nodes.

**The sandbox ignores the target repo's own pytest config and conftest.py**
Tests that depend on the repo's fixtures or pytest plugins won't run there.

**Test regeneration conflicts**
Generated tests are written before the first validation attempt. Because on retries, it was observed that different test regenerations can conflict with each other. The Architect receives the previous failure output as context to guide a different approach.

**Test conflicts across functions**
Tests are generated for the entire file but fixes target one function. Pre-existing failures in other functions are handled by baseline comparison — they are recorded before the fix and ignored during regression checking. The Architect receives the exact list of regressions it introduced as context on retry.

**Single function fix per pipeline run**
The Analyst reports one issue per run — the most severe( a runtime error is more severe than performance optimisation). Multiple issues in the same file are fixed sequentially across successive file saves.

**The Analyst can flag non-issues**
Prompt constraints reduce false positives but do not eliminate them. For example, when no complexity issues exist the Analyst scans all functions for bugs and can flag a function that returns an item where its name suggests a boolean. The bench includes two decoy functions (correct and already optimal) to measure this. Over three bench runs (GPT-4o analyst and Architect, GPT-4.1 test generator; `bench/results/summary.json`), the Analyst found 15/15 planted issues and flagged 3 of 6 decoy checks: `char_histogram` in every run (a nested loop over lines and characters that is linear in the input) and `moving_average` in none. The rewrites broke none of the decoys' held-out tests (0/6), so the false positive cost an unnecessary change, not a broken one.

**The API container runs as root with the host Docker socket mounted**
This is effectively root access on the host. Sandbox containers run with no network, no Linux capabilities, a 128-process and 256 MB limit, a read-only mount and a 60 s timeout, and have no Docker socket access; only the API container does.

**Tests and fixes come from models of the same provider**
The test generator uses a different model than the Architect (GPT-4.1 and GPT-4o, both OpenAI, in `models.yaml`), but they are not independent: a shared blind spot can produce a wrong fix and a generated test that accepts it. Tests are asked to check intended behaviour, and the baseline run on the original file filters out tests that were already wrong. In the bench, "fixed" is judged only by held-out tests the agent never sees. Over three bench runs (GPT-4o analyst and Architect, GPT-4.1 test generator; `bench/results/summary.json`), 12 of 15 planted issues were fixed by that measure. The three misses are all `find_duplicates`: in every run, each of the three GPT-4o attempts broke a generated test that passed on the original (`test_find_duplicates_normal`), so nothing was applied. The ledger's sandbox output shows why: the rewrites return duplicates in the order of their second appearance (`[2, 1]` where `[1, 2]` is expected), not their first.

**Docker-in-Docker path constraints**
The sandbox runs via the host Docker socket. Temp files must be in /tmp (shared between the API container and host). Files in other container-only paths are not visible to sandbox containers.

**Python only**
tree-sitter grammars for JavaScript, TypeScript, Java, and Go are available and can be added. The current implementation only parses .py files.

---
## Project Structure
 
```
proactive-agent/
├── docker-compose.yml       # one command startup
├── Dockerfile               # API container
├── api.py                   # FastAPI backend and dashboard routes
├── proactive_agent_ui.html  # live dashboard
├── cli.py                   # terminal commands: watch, scan, log, status, fixes, bench
├── orchestrator.py          # pipeline coordinator with retry loop
├── analyst_agent.py         # Neo4j-aware bug + complexity detection
├── architect_agent.py       # LLM patch generation with graph context
├── validation_agent.py      # Docker sandbox test runner
├── test_generator.py        # automatic pytest generation per file
├── commit_tool.py           # proposal or atomic write + audit logging
├── fixes.py                 # review queue: proposed_fixes, approve / reject / stale
├── actor.py                 # who triggered or decided (git user.email, X-Actor)
├── complexity_analyzer.py   # two-layer Big-O analysis
├── watcher.py               # debounced file watcher
├── crawler.py               # repo scanner (parse + graph + complexity + tests)
├── hashing.py               # content and semantic (AST) hashes
├── ignore.py                # what the agent parses, watches and copies
├── llm.py                   # provider-agnostic LLM calls (models.yaml)
├── limits.py                # /api/prompt rate limits
├── sql_guard.py             # read-only SQL console guard
├── fsutil.py                # file ownership in bind-mounted repos
├── parser.py                # tree-sitter AST extraction
├── graph_writer.py          # Neo4j MERGE writes with stale node cleanup
├── resolver.py              # import-aware call resolution
├── conflicts.py             # branch conflict check (read-only git)
├── sandbox.py               # the one sandbox runner (locked-down Docker containers)
├── ledger.py                # PostgreSQL audit ledger
├── db.py                    # Neo4j connection manager
├── agent_state.py           # typed shared state dataclass
├── timings.py               # per-stage timings (stage_timings table)
├── bench.py                 # planted-issue bench runner and report
├── models.yaml              # model per agent
├── .env.example             # every env var, with safe defaults
├── Makefile                 # make check / docker-test (same commands as CI)
├── tests/                   # offline unit tests (+ integration tests: make test-integration)
├── sample_repo/             # demo target with planted issues
├── bench/                   # bench repo, held-out tests, manifest, fake fixtures
├── docs/architecture.md     # full architecture
└── requirements.txt
```
---
## CLI
 
```bash
# watch a directory (triggers pipeline on every file save)
python cli.py watch <path>
 
# one-time scan (syncs structure DB + generates tests for new/changed files)
python cli.py scan <path>
python cli.py scan <path> --full   # clear and rebuild the graph
python cli.py scan <path> --graph-only   # graph only: no LLM calls, tests or fixes
 
# view audit log
python cli.py log
python cli.py log --limit 50
python cli.py log --entity find_duplicates
 
# view structure DB status
python cli.py status

# direct conflicts (a function changed on both branches) and semantic ones
# (one branch changes a function's signature or returns, the other adds or
# changes a call to it); read-only; exit 1 if any, 2 on a git error
python cli.py conflicts <branchA> <branchB> [--base main] [--path .]

# planted-issue bench (see Benchmark)
python cli.py bench [--fake] [--keep]

# review queue
python cli.py fixes list [--status pending]
python cli.py fixes approve <id> [--actor you@example.com]
python cli.py fixes reject <id> [--reason "..."] [--actor you@example.com]
```
---
 
## Audit Ledger Schema
 
```sql
SELECT timestamp,         -- when the commit happened
       trigger_type,      -- file_watch (or user_prompt)
       affected_file,     -- which file was changed
       issue_type,        -- complexity or bug
       entities_changed,  -- which functions were modified (JSONB)
       complexity_before, -- e.g. O(n²)
       complexity_after,  -- e.g. O(n)
       validation_passed, -- did all tests pass?
       tests_run,         -- total tests executed
       tests_passed,      -- tests that passed
       retry_count,       -- architect retries needed
       triggered_by,      -- git user.email (watch) or X-Actor header (API)
       approved_by,       -- reviewer, auto-apply, or NULL for failed runs
       error_message,     -- why a failed run failed (e.g. the LLM provider error)
       improvement,       -- human-readable summary
       sandbox_output     -- full pytest output
FROM audit_ledger
ORDER BY timestamp DESC;
```
## Models

Each agent's model is set in `models.yaml` (providers: `openai`, `anthropic`) and can be overridden per run with `MODEL_<AGENT>=provider:model`, e.g. `MODEL_ARCHITECT=anthropic:claude-opus-5-5`. Every call goes through `llm.py`, which streams and logs time to first token, total latency and token usage. `LLM_DAILY_TOKEN_BUDGET` caps daily token spend (0 = unlimited).

By default every agent uses OpenAI GPT-4o except the test generator, which uses GPT-4.1, so the tests a fix is validated against come from a different model than the fix.

For tests and CI, `MODEL_<AGENT>=fake:canned` uses an offline provider that returns `tests/fixtures/llm/canned/<agent>.txt` verbatim; a missing fixture raises instead of improvising. A fixture set can instead hold a folder per agent whose files start with a `#match: <regex>` line, and the first file whose regex matches the prompt answers. The bench's fake fixtures (`bench/fixtures/`) work this way. Unit tests cannot reach a real model: the OpenAI and Anthropic adapters are blocked in `tests/conftest.py`.

## Guardrails

| Guardrail | Default |
|---|---|
| `/api/prompt` rate limit per client | 5/minute, 50/day (`PROMPTS_PER_MINUTE`, `PROMPTS_PER_DAY`), `429` + `Retry-After` |
| Prompt size / fan-out | 2,000 characters (`MAX_PROMPT_CHARS`), at most 3 target files (`MAX_PROMPT_FILES`) |
| Unscanned repo on `/api/prompt` | `409` — run a scan first (prompts never start a crawl) |
| Concurrent scans | one per repo |
| Writing fixes | only after approval (`AUTO_APPLY=false`); approval refused with `409` if the file changed since the proposal |
| `/api/sql` | one parsed `SELECT` over allow-listed ledger tables; no file/sleep/admin functions; `READ ONLY` transaction, 5 s timeout, 1,000 rows; runs as the `ledger_reader` role when `LEDGER_READER_PASSWORD` is set |

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/health` | Liveness check (no database calls) |
| GET | `/api/status` | Neo4j node counts |
| GET | `/api/log` | Audit ledger entries |
| POST | `/api/watch/start` | Start file watcher |
| POST | `/api/watch/stop` | Stop file watcher |
| GET | `/api/watch/status` | Whether the watcher is running |
| POST | `/api/scan` | One-time repo scan |
| POST | `/api/prompt` | User-initiated pipeline |
| POST | `/api/sql` | Run SELECT against audit ledger |
| GET | `/api/graph/check` | Check if path is crawled |
| GET | `/api/feed` | Live pipeline feed messages |
| GET | `/api/analysis/dead-code` | Undecorated functions with no callers |
| GET | `/api/analysis/zombies` | Declared deps never imported |
| GET | `/api/conflicts?a=&b=&base=&path=` | Direct and semantic conflicts between two branches |
| POST | `/api/report` | Full markdown analysis report |
| GET | `/api/queue/status` | Current pipeline queue state |
| GET | `/api/fixes` | Proposed fixes (`?status=pending`) |
| GET | `/api/fixes/{id}` | One proposal |
| POST | `/api/fixes/{id}/approve` | Write the fix and ledger row (`X-Actor` = approver); `409` if stale or not pending |
| POST | `/api/fixes/{id}/reject` | Reject with optional reason (`X-Actor` = decider) |
