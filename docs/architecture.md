# Architecture

## What it is

proactive-agent is a self-healing coding agent for Python repositories. It parses a codebase into a Neo4j code graph, watches for file saves, and uses an LLM to find one bug or complexity problem per run. It then writes a fix, validates it with generated tests in a Docker sandbox, and writes it to disk only if validation passes. Every outcome is recorded in a Postgres audit ledger. The agent is driven from a CLI (`cli.py`) or a FastAPI server (`api.py`) that also serves a single-page dashboard.

## Infrastructure

`docker-compose.yml` runs three containers:

| Service | Image | Purpose | Ports |
|---|---|---|---|
| `postgres` | postgres:15 | Audit ledger | host `POSTGRES_HOST_PORT` (default 5433) → 5432 |
| `neo4j` | neo4j:5.26 | Code graph | 7474 (browser), 7687 (Bolt) |
| `api` | built from `Dockerfile` | FastAPI app and dashboard | 8000 |

The API container mounts the repository, `/tmp` and the host Docker socket so it can start sandbox containers. The image runs as a non-root user by default; compose runs the `api` service as root because the sandbox needs the Docker socket and written files are re-owned to the host user.

Configuration comes from environment variables (all listed in `.env.example`) and `models.yaml`.

## Data model

### Code graph (Neo4j)

| Node | Key properties |
|---|---|
| `File` | `path`, `name`, `hash` (content hash), `language`, `root` (the repository it belongs to), `imports_json` (every import statement, structured), `imported_modules` (top-level modules of absolute imports) |
| `Class` | `name`, `file`, `start_line`, `end_line`, `superclasses`, `decorators` |
| `Function` | `name`, `file`, `start_line`, `end_line`, `params`, `calls` (bare names), `call_refs` (each call with its receiver: `""`, `self`, `mod`, `super()`, `?` for anything else), `decorators` (outermost first, without arguments: `app.get`, `property`), `body_hash`, `complexity`, `complexity_score`, `is_buggy` |
| `Method` | as `Function`, plus `class` |

| Relationship | Meaning |
|---|---|
| `(File)-[:CONTAINS]->(Function\|Class)` | Defined in this file |
| `(Class)-[:HAS_MEMBER]->(Method)` | Method of this class |
| `(Class)-[:INHERITS]->(Class)` | Subclass of |
| `(Function\|Method)-[:CALLS]->(Function\|Method)` | Calls, resolved through imports (see Call resolution) |
| `(File)-[:IMPORTS]->(File)` | Imports a module in the same repository |

`body_hash` is a hash of the function's AST with comments, docstring and formatting removed, so only edits that can change behaviour change it.

Decorated functions, methods and classes are nodes like any other. Their line range starts at the first decorator, and the decorators are part of `body_hash`. A fix replaces the whole unit, and the Architect is told to keep the decorators. Calls made inside a decorator expression (`@app.get("/x")`) are not counted as calls made by the function.

#### Call resolution (`resolver.py`)

Calls resolve within one repository: the files sharing a `root`, which is the nearest folder with `.git` above the scanned path, or the scanned path itself. Each call is resolved in this order, and gets no edge if none applies:

1. **A name imported into the file.** The import is followed to the file that defines the name, through package re-exports (`from .core import helper` in an `__init__.py`), star imports, aliases and relative imports. An import that leads outside the repository (`os`, `requests`) resolves to nothing, even when a repository function has the same name.
2. **A function defined in the same file.**
3. **A name defined exactly once in the repository.**

Receivers:
- `self.m()` / `cls.m()` resolve to the method in the enclosing class, or the nearest base class that can be resolved.
- `super().m()` starts at the base classes.
- `mod.f()` and `pkg.sub.f()` resolve through the imported module; `Klass.m()` resolves through the class.
- A bare call never resolves to a method, and calling a class (a constructor) creates no edge.
- A call on an object of unknown type (`obj.m()`, `self.attr.m()`) only uses step 3. The same-file step is skipped for these, because on FastAPI it mostly linked dict calls like `scope.get()` to unrelated methods named `get`.

Absolute imports are matched against module paths in the repository. When several files fit (two `utils.py`), the one closest to the importing file wins.

### Audit ledger (Postgres)

Table `audit_ledger`, one row per pipeline outcome: trigger (type, file, user prompt), the issue (type, description, file, lines), the fix (unified diff, entities changed, complexity before and after, improvement summary), validation (passed, sandbox output, tests run and passed, retry count), who caused it (`triggered_by`) and who approved it (`approved_by`: the reviewer, `auto-apply`, or empty for failed runs), `error_message` for failed runs, and a timestamp. When `LEDGER_READER_PASSWORD` is set, a `ledger_reader` role with `SELECT` only on `audit_ledger`, `proposed_fixes` and `stage_timings` is created for the SQL console.

### Review queue (Postgres)

Table `proposed_fixes` (`fixes.py`), one row per validated fix: affected file, entity, issue type and description, line range, unified diff, the full new file content and its hash, `base_hash` (the hash of the file the fix was computed from), complexity before and after, test results, retry count, trigger, `triggered_by`, `status` (`pending`, `approved`, `rejected`, `stale`), `decided_by`, `decided_at` and `reason`. Both tables are created on API startup; new ledger columns are added by `ADD COLUMN IF NOT EXISTS` migrations.

### Stage timings (Postgres)

Table `stage_timings` (`timings.py`), one row per executed pipeline stage: `run_id`, `stage` (`analyst`, `architect`, `testgen`, `validate_baseline`, `validate_fixed`, `commit`), `attempt` (the retry number, so a retried stage gets one row per attempt), `duration_ms`, `model` (`provider/model`, empty for stages with no LLM call), `ttft_ms` (the stage's first call) and `tokens_in` / `tokens_out` (summed over the stage's calls). The orchestrator and validator wrap each stage in `timings.stage(...)`. `llm.complete` reports each call to the stage running in its thread. A failed write is logged and never fails the run.

### Pipeline state

`agent_state.AgentState` is an in-memory dataclass passed between agents during one run. It holds the trigger and `triggered_by`, the changed functions, the issue report, the fix and its `base_hash`, the validation result, the proposal id once queued, and the `run_id` that groups its `stage_timings` rows.

## Flows

### Scan (`crawler.py`)

Started by `cli.py scan <path> [--full] [--graph-only]` or `POST /api/scan` (one scan per repository at a time).

1. Find source files (`ignore.py`): `.py` files, excluding `test_*` / `*_test.py`, virtualenvs, caches, build output, `generated_tests/`, dot-directories, editor temp files, and anything matched by the repository's `.gitignore` or `.proactiveignore`.
2. Remove graph entries for files that no longer exist.
3. Parse each file with tree-sitter (`parser.py`): imports (module, imported names, aliases, relative level), top-level functions, and classes with their methods, parameters and calls (name and receiver).
4. Sync each file into the graph (`graph_writer.update_file`):
   - A file whose content hash matches the graph is skipped, unless an older parser wrote it (`File.graph_version` below the current version), in which case it is rewritten once.
   - Otherwise one transaction upserts nodes, deletes stale ones, and rebuilds the file's `CONTAINS`, `HAS_MEMBER` and `INHERITS` edges.
   - It returns the functions whose `body_hash` changed.
   - After all files are written, `graph_writer.relink` resolves `CALLS` and `IMPORTS` once for the changed files (see Call resolution).
5. Analyse complexity for changed functions (`complexity_analyzer.py`):
   - Layer 1 (static): depth of input-dependent loops (constant `range(N)` loops don't count), sorting calls, and linear builtins.
   - Layer 2 (LLM): used for recursion, `while` loops, and nested loops containing `break`.
   - Results map to a score from O(1) = 1 to O(2^n) = 7.
6. Generate pytest files with the LLM (`test_generator.py`) into `<dir>/generated_tests/test_<module>.py`, for changed files and files without tests. The prompt asks for tests of intended behaviour, not current behaviour.

`--full` clears the repository's graph first. `--graph-only` stops after step 4, making no LLM calls. The CLI scan then runs the pipeline on every file; the API scan stops after step 6.

### Watch (`watcher.py`)

Started by `cli.py watch <path>` or `POST /api/watch/start`.

- File events are debounced per file (`WATCH_DEBOUNCE_SECONDS`, default 1.5 s), including editors that save by renaming over the file.
- A deleted file is removed from the graph.
- A saved file is synced and its calls re-resolved in the same transaction. Callers elsewhere are re-resolved too when the result can change: files that import it (directly or through re-exports), and callers of any name it defines or used to define, since a new or removed definition can make a name unique or ambiguous.
- The agent's own writes, including approved proposals, are recognised by content hash (registered just before writing): the graph is updated, but the pipeline is not triggered again.
- Runs are attributed to the repository's `git config user.email` (read from `.git/config` when the `git` binary is unavailable), else `unknown`.
- If no function's `body_hash` changed (comments or formatting only), the graph is updated and analysis is skipped.
- Otherwise complexity is re-analysed for the changed functions and the pipeline runs with those functions as its focus.

### Branch conflicts (`conflicts.py`)

Started by `cli.py conflicts <a> <b> [--base main] [--path .]`, `GET /api/conflicts?a=&b=&base=&path=` or the dashboard's Conflicts panel.

1. For each branch, take `git diff --unified=0 -M <merge-base> <branch> -- '*.py'`, where the merge-base is between the branch and `base` (or `origin/<base>` when there is no local branch of that name), so commits made on `base` after the fork are not counted.
2. Map removed or changed lines to functions using the line ranges at the merge-base, and added lines using the ranges on the branch, which also catches functions new on the branch. Ranges come from `parser.parse_source` on the file at that revision, read with one `git cat-file --batch` call, not from the live graph, which reflects whatever is checked out.
3. A function changed on both branches is a **direct** conflict.
4. A **semantic** conflict is when one branch changes a function's contract and the other adds or changes a call to it:
   - **Contract change:** the parameters (`ast.dump` of the arguments, including defaults and annotations) or the return expressions differ between the merge-base and the branch, or the function was removed. Body-only edits don't count.
   - **New or changed call:** a call whose lines are among the other branch's added lines, inside a function that branch changed, and that resolves to the changed function. Resolution uses `resolver.py` (the Block 5 rules) over every Python file on that branch, read with `git ls-tree` and `cat-file`. So `from amounts import parse_amount as pa; pa()` is found, while a call to a different module's `parse_amount` is not.
   - It is checked in both directions, one call hop only. The report names both functions, both branches and the kind of change (`signature`, `returns`, `removed`).

It is read-only: only `git rev-parse`, `merge-base`, `diff` and `cat-file` run, with `safe.directory` set for the bind-mounted repo. Nothing is checked out, and the working tree, index and current branch are untouched. The CLI exits 1 when conflicts are found and 2 on a git error such as an unknown branch.

### User prompt (`POST /api/prompt`)

1. Per-client limits (`limits.py`): `PROMPTS_PER_MINUTE` (5) and `PROMPTS_PER_DAY` (50), returning `429` with `Retry-After`; prompts longer than `MAX_PROMPT_CHARS` (2000) return `400`.
2. Returns `409` if the repository has not been scanned; a prompt never starts a scan.
3. Target files: a `.py` path is used directly. Otherwise a router LLM call extracts function or class names from the prompt, which is passed as delimited data, and the graph is queried for their files (at most `MAX_PROMPT_FILES`, default 3).
4. The pipeline runs on each target file with the prompt attached, attributed to the `X-Actor` request header (default `unknown`).

## Pipeline (`orchestrator.py`)

One run executes at a time. Further requests are queued: repeated saves of the same file, or the same prompt for the same file, merge into one entry with the union of changed functions, and a queued file run is dropped if the file is back to the state last analysed.

1. **Analyst** (`analyst_agent.py`): reads the file's functions and `CALLS` edges from the graph plus the source, and asks the LLM for at most one issue in strict priority order: runtime error, logic bug, the user's request, then O(n²)-or-worse complexity. For watch triggers it focuses on the changed functions. The result is an `IssueReport`; affected nodes are flagged `is_buggy`.
2. **Architect** (`architect_agent.py`): reads the entity's callers, callees and class from the graph and asks the LLM for a complete replacement function that fixes the issue and keeps the same signature. The replacement is spliced in at the function's start and end lines from the graph, and a unified diff is produced. On a retry, the previous validation output is included.
3. **Test generation** runs again before the first validation attempt.
4. **Validator** (`validation_agent.py`):
   - Rejects a fix that does not parse, without starting Docker.
   - Builds a package for each run (`sandbox.build_package`): the whole repository, rooted at the nearest `.git` above the file, minus ignored paths and `.env*` files, with the test placed next to the module and the repository root on `PYTHONPATH`, so cross-folder imports resolve.
   - Runs pytest on it twice, on the original file (baseline) and on the fixed file, with the single runner `sandbox.run_pytest`: a throwaway container from a small image with pinned pytest (built once on first use), with no network, no capabilities, a 128-process and 256 MB limit, a read-only mount, and a `SANDBOX_TIMEOUT_SECONDS` (default 60 s) timeout after which the container is killed and the run fails. `make sandbox-image` builds the image ahead of time.
   - Refuses repositories over `SANDBOX_MAX_FILES` (default 5000) files or `SANDBOX_MAX_MB` (default 50) MB before copying anything; validation then fails with a message naming the limit.
   - Results are compared by test name. The fix fails if the tests time out, if the test module cannot be collected, if any test that passed on the original does not pass on the fix, or if no tests ran. Tests that already failed on the original are ignored.
5. **Commit** (`commit_tool.py`), only after validation passes. By default the fix becomes a `pending` row in `proposed_fixes` and nothing is written to disk. A reviewer then decides, from the dashboard, the API or `cli.py fixes`:
   - **Approve** (`fixes.approve`): refuses with `409` and marks the proposal `stale` if the file's hash no longer matches `base_hash`. Otherwise it registers the new content's hash with the watcher, writes atomically (temp file and `os.replace`, keeping mode and owner; content that is not valid Python is refused), writes the ledger row with `approved_by`, marks the proposal approved, and updates the graph (clears `is_buggy`, stores the new complexity).
   - **Reject** (`fixes.reject`): leaves the file unchanged, records `decided_by` and the optional reason, and clears `is_buggy`.
   - Only a `pending` proposal can be decided; deciding it again returns `409`.

   With `AUTO_APPLY=true` the review step is skipped: the fix is written, ledgered with `approved_by = auto-apply`, and the graph updated immediately.

The architect and validator get up to 3 attempts. If all fail, a failure row is written to the ledger and the `is_buggy` flags are cleared.

If an LLM call fails (authentication, rate limit, network, or `LLM_DAILY_TOKEN_BUDGET` reached), `llm.complete` raises an `LLMError` and the run stops at that stage. A failed ledger row records the stage in `improvement` and the error in `error_message`, the analyst's `is_buggy` flags are cleared, the feed shows the error, and the next queued run starts. Any other exception is a bug and still propagates. A missing fake fixture stays loud too. Progress is posted to an in-memory feed (last 500 messages) that the dashboard polls.

## LLM layer (`llm.py`, `models.yaml`)

- Agents call `complete(agent, prompt)`; no agent imports a vendor SDK.
- Providers: OpenAI and Anthropic, both streamed, plus `fake` for tests: `fake:<set>` returns `tests/fixtures/llm/<set>/<agent>.txt` verbatim (directory overridable with `FAKE_LLM_DIR`). If `<set>/<agent>/` is a folder instead, each file in it starts with `#match: <regex>`, and the first file (by name) whose regex matches the prompt answers, with `${name}` replaced by the regex's named groups. `FakeFixtureMissing` is raised when nothing matches.
- `models.yaml` sets the provider and model per agent (`analyst`, `architect`, `testgen`, `complexity`, `prompt_router`, …). `MODEL_<AGENT>=provider:model` overrides an entry at runtime. By default everything runs on OpenAI GPT-4o except `testgen`, which runs on GPT-4.1, so the tests that validate a fix come from a different model than the fix.
- Each call logs time to first token, total latency, and input and output tokens.
- `LLM_DAILY_TOKEN_BUDGET` (0 = unlimited) stops all calls once the day's total is reached (`BudgetExceeded`).

## HTTP endpoints (`api.py`)

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Dashboard (`proactive_agent_ui.html`) |
| GET | `/health` | Liveness; no database calls |
| GET | `/api/status` | Graph node counts, flagged and high-complexity counts |
| GET | `/api/log` | Ledger entries (`limit`, `entity`) |
| POST | `/api/watch/start`, `/api/watch/stop` | Start or stop the watcher |
| GET | `/api/watch/status` | Whether the watcher is running |
| POST | `/api/scan` | Scan a repository in the background |
| POST | `/api/prompt` | Run the pipeline from a user prompt |
| GET | `/api/fixes` | Proposed fixes, newest first (`status`, `limit`); the full new content is omitted |
| GET | `/api/fixes/{id}` | One proposal |
| POST | `/api/fixes/{id}/approve` | Approve: write the fix and the ledger row; `409` if not pending or the file changed (then `stale`) |
| POST | `/api/fixes/{id}/reject` | Reject with an optional `{"reason": ...}`; `409` if not pending |
| POST | `/api/sql` | Read-only SQL over the ledger (see below) |
| GET | `/api/graph/check` | Whether a path has been scanned |
| GET | `/api/feed` | Live pipeline messages |
| GET | `/api/queue/status` | Pipeline queue contents |
| GET | `/api/analysis/dead-code` | Undecorated functions with no callers that are not reachable from `main`, `run`, `setup`, `start` or `__init__` (decorated ones, such as routes and properties, are usually called by a framework) |
| GET | `/api/conflicts` | Direct and semantic conflicts between two branches since they forked from `base` (`a`, `b`, `base` default `main`, `path` default the API's working directory) |
| GET | `/api/analysis/zombies` | Packages in `requirements.txt` that are never imported (from `File.imported_modules` in the graph; source files are scanned with `ast` only if the path hasn't been scanned) |
| POST | `/api/report` | Markdown report: dead code, high complexity, flagged functions, unused dependencies, recent fixes |

Endpoints that start or decide work read the `X-Actor` header (default `unknown`): `/api/prompt` records it as `triggered_by`, approve and reject as `decided_by` / `approved_by`.

`/api/sql` (`sql_guard.py`) parses the query with sqlglot and accepts exactly one `SELECT` over allow-listed tables, with no file-reading, sleep or administrative functions. It runs in a `READ ONLY` transaction with a 5 s statement timeout and a 1,000-row cap, as `ledger_reader` when that role is configured.

## Tests and CI

- `tests/` holds offline unit tests: semantic hashing, ignore rules, LLM configuration, parser hashes, queue merging, save-loop protection, rate limits, API guards, the SQL guard, validator and commit safety, `scan --graph-only`, the review gate, stage timings, call resolution (imports, re-exports, `self` and `super()`, ambiguity), the zombie check's import source, and the bench (manifest, held-out tests against the originals and the fake fixes, scoring, results files and the multi-run summary), and the graph-stats report shape. They need no network, API keys, databases or Docker daemon, and the real LLM adapters are blocked during tests.
- Tests marked `integration` need Neo4j, Postgres or the Docker socket. They are excluded from `make check` and CI and run with `make test-integration`.
- `make check` runs ruff and pytest; `make docker-test` builds the image and runs the tests inside it with networking disabled.
- GitHub Actions (`.github/workflows/ci.yml`) runs `make check`, then builds the image, runs the tests inside it offline, starts it against a Postgres service, and polls `/health`.
- A third CI job starts Neo4j and Postgres services and runs `cli.py bench --fake`: the whole pipeline on `bench/` with the fake provider. It fails unless every planted issue is detected and fixed and nothing else is flagged.
- `sample_repo/` is a small demo target with planted issues.

## Bench (`bench.py`, `bench/`)

`bench/repo/` holds 5 planted issues (3 bugs, 2 O(n²) loops) and 2 decoys (correct, optimal functions that look suspicious), one function per file. `bench/heldout/` holds tests the agent never sees. `bench/manifest.yaml` lists each target's kind, its held-out tests and, for complexity issues, a fixed timing input. `cli.py bench [--fake] [--keep] [--runs N]`:

1. copies the repo to a temp directory and times each complexity target in the sandbox (`bench/timing_probe.py`, best of 3)
2. syncs the copy into the graph and runs the pipeline on every file with `AUTO_APPLY=true`
3. runs each target's held-out tests in the sandbox, and times the complexity targets again where a fix was applied
4. removes the copy from the graph and deletes it (unless `--keep`)
5. prints the report: detected, fixed (applied and held-out tests pass), false positives (anything flagged that was not planted, with decoys counted separately), the speedup per fixed complexity issue, and p50 and p95 per stage from `stage_timings`

With `--fake`, the analyst, architect, testgen and complexity agents use the routed fixtures in `bench/fixtures/`, and the exit code is non-zero unless all 5 issues are detected and fixed with no false positives. A real-model run exits non-zero only if the bench itself errors.

Real-model runs write each report to `bench/results/run_<timestamp>.json` (`bench.write_run`: the full `score` output, including per-target outcomes and before/after times for every complexity target, plus the models and git commit). `--runs N` repeats the bench N times and, for N > 1, writes `bench/results/summary.json` (`bench.summarize`): detected and fixed out of N × planted, decoys flagged and broken out of N × decoys, speedup per complexity function (min, median, max over the runs that fixed it) and tokens per run. Fake runs write no results.

`scripts/graph_stats.py` measures the graph on FastAPI: it clones commit `0f7b6fd` into `/tmp`, runs `cli.py scan --graph-only --full`, counts nodes by label and edges by type with Cypher for the whole clone and for `fastapi/` alone (an edge counts when both ends are in the scope), and writes `bench/results/graph_stats.json`.

## Known limitations

- **Calls on objects of unknown type are only linked when the method name is unique in the repository.** There is no type inference, so `obj.save()` gets no edge when several classes define `save`, and a unique name can still be linked wrongly (`websocket.close()` to the only repository `close`). Constructor calls create no edge.
- **Top-level functions and class methods only.** Nested functions, lambdas and module-level code are not graph nodes.
- **Python only.** Only `.py` files are parsed.
- **The sandbox ignores the target repo's own pytest config and conftest.py.** Tests that depend on the repo's fixtures or pytest plugins won't run there.
- **The API container runs as root with the host Docker socket mounted.** This is effectively root access on the host. Sandbox containers run with no network, no Linux capabilities, a 128-process and 256 MB limit, a read-only mount and a 60 s timeout, and have no Docker socket access; only the API container does.
- **Tests and fixes come from models of the same provider.** `testgen` (GPT-4.1) and `architect` (GPT-4o) are different OpenAI models, not independent ones, so a shared blind spot can produce a wrong fix and a generated test that accepts it. The baseline run filters out tests that were already wrong. In the bench, "fixed" is judged only by held-out tests the agent never sees. Over three bench runs (GPT-4o analyst and Architect, GPT-4.1 test generator; `bench/results/summary.json`), 12 of 15 planted issues were fixed by that measure; the misses are `find_duplicates` in every run, where all three attempts broke a generated test that passed on the original and nothing was applied: the rewrites return duplicates in second-appearance order (`[2, 1]` instead of `[1, 2]`).
- **The Analyst can flag non-issues.** Prompt constraints reduce false positives but do not eliminate them. Over three bench runs, the Analyst found 15/15 planted issues and flagged 3 of 6 decoy checks (`char_histogram`, linear but nested, in every run); none of the rewrites broke a decoy's held-out tests (0/6).
