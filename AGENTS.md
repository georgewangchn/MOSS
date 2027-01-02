# AGENTS.md

Guidance for AI agents working in this repo. Read before editing. Verify commands against the repo if anything looks stale.

## What this is

MOSS — a Python package (`moss`) implementing an OWL 2 DL + HermiT decision-governance runtime. It is the reference implementation of the [OntologyOps](https://github.com/georgewangchn/OntologyOps) methodology. Prototype, not a shipped product.

Architectural invariant (do not break): **LLM only extracts; the OWL reasoner judges.** LLM never enters the reasoning chain. Priority (P0–P4) and `GovernedDecision` classification are computed by rules/OWL, never set by humans or LLMs.

## Setup

```bash
python -m venv venv && source venv/bin/activate
pip install -e ".[agent,dev]"   # full dev install
# minimal (no LLM deps): pip install -e .
```

- Python 3.10+ required.
- Optional, not installed by pip: JDK 11+ (auto-detected at runtime for HermiT reasoning; the Docker image bundles JRE 17 so container deployments don't need host Java), Ollama or any OpenAI-compatible API for LLM extraction.
- LLM delivery profiles (`MOSS_LLM_PROFILE`): `ollama` (default, local, `MOSS_LLM_EGRESS=deny`), `vllm` (intranet, deny), `cloud` (public API, allow). With egress deny, a public `LLM_API_URL` kills the process at startup (`llm_client.assert_egress`, fail-closed, cached per-process — env changes need a restart). Allow-list via `MOSS_LLM_ALLOW_HOSTS` (localhost/private IPs/`*.local` always allowed). Dev machines using a cloud key should set `MOSS_LLM_PROFILE=cloud` in their `.env`.
- Entry point: `moss` → `moss.cli.main:main` (single script; `moss onto` is a subcommand registered from `cli/onto_cmd.py`).
- Default LLM target is local Ollama (`qwen2.5:7b` at `localhost:11434`). Override via `.env` (see `.env.example`): `LLM_API_URL`, `LLM_API_KEY`, `LLM_MODEL`, `APP_HOST`, `APP_PORT`, `DEBUG`.

## Workspace resolution (non-obvious — read this)

`moss/config.py` resolves the workspace in this priority order; first match wins:

1. `MOSS_HOME` env var (explicit override)
2. `~/.moss/` (default for pip-installed usage)
3. CWD if it contains a `.env` (dev mode)

All runtime data (SQLite DB, `events.jsonl`, ontology build artifacts) lives under `<workspace>/data/`. Never use `Path(__file__).parent.parent` to locate data — always go through `get_workspace()` / `get_config().data_path()`. The repo's own `data/` is gitignored and is only used because the repo root has a `.env`.

## Commands

```bash
pytest                                            # all tests
pytest tests/test_ontology_repo.py                # one of six test modules
pytest tests/test_ontology_repo.py::test_dsl_validates   # single test
pytest --cov=moss                        # coverage

bash demo/run.sh                                  # interactive demo (~10 min)
python demo/scenario.py all                       # non-interactive: init → week1-4 → final

bash scripts/bundle.sh [--slim] [--skip-docker]   # offline delivery tarball (build/wheels + docker save; needs Docker on the build machine)
bash scripts/install.sh [--no-docker]             # customer-side offline install (manifest-verified)

moss backup [--out DIR]                    # online snapshot + manifest/sha256 → <workspace>/backups/<ts> (outside data dir)
moss restore DIR [--dry-run] [--force]    # verify hashes → refuse downgrade → migrate forward → sanity → audit row
moss doctor                               # one-shot checks: data dir / disk / DB / audit chain / reasoner / LLM / skills / inbox
moss export-decisions [--out F] [--id ID]…  # moss-export@1 decision contract file (M6): MOSS-DEC-<id>@v<n> anchor, atomic write; --id missing → exit 1
moss feedback-import <dir>                # consume MoDou modou/feedback@1.1 envelopes as decision Updates (M7); unmatched/bad files → exit 1
moss feedback-status                      # decision-level acceptance distribution from source=modou Updates (M7): assessed / by verdict / DONE-without-assessment

moss init        # interactive workspace wizard
moss demo        # load seed data
moss serve       # web dashboard on APP_PORT (default 8000)
moss onto build  # compile ontology DSL → OWL/Turtle
moss reset       # wipe governance data (destructive — confirm with user)
```

The CLI surface is wider than the list above — run `moss --help` before assuming a command doesn't exist. Notable others: `migrate`, `runtime`, `meeting`, `show`, `export-decisions`, `feedback-import`, `feedback-status`, `compile`, `checkpoint`, `alert`, `status`, `brief`, `attention`, `hermit`; command groups `connect` (email source), `skills` (list/load/remove), `org` (list/show the layered organizational vocabulary — universal positions + industry archetypes), `user` (add/passwd — minimal auth, M2 D2a), and `review` (confirm-loop inbox: list/show/approve/reject/batch — extraction results need human approval before entering the graph). Standalone: `login`/`logout` (session for confirm-loop actor identity), `eval <corpus_dir>` (field-level P/R/F1 vs labeled corpus, report to docs/eval/); group `audit` (`show <entity_id>` / `list` / `verify` — field-level audit log with hash chain). `moss onto` also has `validate | show | commit | log | diff | tag | rollback | conformance` — prefer `moss onto validate` after editing the DSL.

**Company archetype**: set `MOSS_ARCHETYPE` (workspace `.env`; see `moss org list` for ids: pharma/hospital/battery/internet-med) to activate industry-specialized defined classes. Without it MOSS runs in universal-governance mode — industry classes stay silent, role-alignment still works against the universal position layer. Switching company = switching this one variable.

**Quality gate (#39, CI-only)**: `[tool.ruff]` / `[tool.mypy]` live in `pyproject.toml`. `ruff check .` enforces E9/F/B/I on the whole repo (E501 and UP deliberately off; frozen engine files carry targeted `per-file-ignores` (engine / owl_ontology / owl_compiler) for legacy B007/F401 + import order I001 — do not edit them to satisfy lint). `mypy` checks `ontorepo/` + the M1–M5 modules listed in `[tool.mypy].files` (frozen engine files are out of scope). `scripts/ci_quality_guard.py` forbids business write paths from calling the legacy whole-graph `save()` (allowance list inside the script). Coverage gate `--cov-fail-under=50` is measured on the Java+agent job only (baseline 52%). Run locally: `ruff check . && mypy && python scripts/ci_quality_guard.py && pytest --cov=moss --cov-fail-under=50`. Tools come with `pip install -e ".[dev]"`.

CI: `.github/workflows/ci.yml` — matrix (Python 3.10/3.12 × java installed/none × langchain installed/none, 6 jobs) + DSL static-check job + `quality` job (ruff · mypy · save() guard · coverage ≥50). The `java=installed` jobs are the only place `test_hermit_matches_fallback` actually runs; `java=none` jobs guard the degradation matrix. Local verification: the quality-gate command above plus `pytest`.

## Project layout

```
src/moss/        # sole package (src layout)
  config.py               # workspace resolution — see above
  storage.py              # SQLite (WAL) backend + transaction()/TxScope; users/sessions/pending_extractions tables
  models.py               # Decision / Issue / Update / GovernanceGraph; compute_priority
  compiler.py             # completeness checks (ERROR if no owner/deadline)
  runtime.py              # heartbeat / alerts / auto-escalation
  engine.py               # GovernanceEngine: CRUD + dependency graph + EventBus
  extractor.py            # baseline LLM extractor (httpx direct)
  agent_extractor.py      # LangGraph agent (optional, lazy import)
  owl_ontology.py         # OWL 2 DL + HermiT; falls back to pure-Python rules
  owl_compiler.py         # DSL → owlready2 TBox
  intent_agent.py llm_client.py prompts.py skills.py
  auth.py                 # minimal users/sessions (argon2→scrypt), CLI credentials (M2 D2a)
  review.py               # extraction confirm loop: pending_extractions inbox (M2 #25)
  eval.py                 # corpus metrics: field-level P/R/F1, report (M2 #24)
  backup.py               # moss backup / restore: online sqlite snapshot + manifest, verify-before-restore (M5 #36)
  metrics.py              # in-process counters/histograms + hand-rendered Prometheus text; graph gauges from DB (M5 #37)
  logging_setup.py        # MOSS_LOG_JSON → JSON lines on the `moss` logger (correlation from audit ctx)
  doctor.py               # moss doctor: read-only health checks, ! degraded / ✗ fail
  rbac.py                 # principals / 4 builtin roles / permissions / scope filtering (M3 #29; tenant-agnostic, #30 adds tenant_id)
  reason_cache.py         # fingerprint cache for reason_graph results (M4 #10): decisions+updates+minute bucket, deepcopy on hit
decision_export.py      # moss-export@1 decision contract file (M6): TypedDict shape, MOSS-DEC-<id>@v<n> anchor, atomic write
feedback_import.py      # modou/feedback@1.1 consumer (M7): MoDou assessments land as source=modou Updates; informational, never touches status/progress/risk
  skills/                 # bundled SKILL.md per scene (default/weekly-report/email/meeting-minutes/project-report)
  cli/                    # main.py + onto_cmd.py
  web/                    # FastAPI server + SSE event bus + static/ (index + inbox)
  ontorepo/               # Ontology Repo pillar (OntologyOps reference impl); params.py = DSL `params:` thresholds, rules.py = DSL `rules:` evaluation via cwa.evaluate
  sources/                # data source adapters (base / file / email)
  commands/               # CLI subcommands (init wizard + demo seed)
  resources/ontology/     # DSL + schema + PROTOCOL.md (shipped as package data)
tests/                    # pytest + corpus/ labeled eval set (30 docs)
demo/                     # scripted demo (simulated timeline, not real dates)
```

Untracked local dirs `bisai/`, `.omo/`, `.workbuddy/`, `.zcode/` are gitignored work areas — not part of the `moss` package. Exclude them from searches. `data/` is the dev-mode runtime workspace (repo root has a `.env`) — its contents are regenerable.

## Editing rules

- **Engine layer is frozen**: `compiler.py`, `runtime.py`, `engine.py`, `owl_ontology.py`, `owl_compiler.py`, `models.py` are the product core. Do not modify them to accommodate open-sourcing. The freeze means: **don't change semantics or the architectural invariants; defect fixes and DSL-driven extension are allowed** (decided per Q1 of docs/研发方案 — see `docs/研发方案/子方案/M1-数据完整性与审计.md` 开发实录 for precedent). Data-model column additions and the maintenance of derived fields (`rev`, `version`) that rides an existing hook are allowed in the same sense (M1 D7 → `rev` / `field_sources`; M6 D7 → `version`). Extend instead:
  - new data source → add a `Source` subclass under `sources/`
  - new extraction scene → add `SKILL.md` in `src/moss/skills/<name>/` (bundled) or `<workspace>/data/skills/<name>/` (user-local) — the only two paths `skills.py:load_skills_from_disk()` scans. YAML frontmatter + System Prompt + Extraction Rules; auto-loaded on restart. Registration filter: must carry the governance-extraction type marker and a system prompt > 50 chars.
  - new LLM backend → adapt `llm_client.py`'s `chat()` interface
- **Degradation is mandatory**: every optional dependency must degrade gracefully — no langchain → `Extractor`; no Java → pure-Python reasoning; no Ollama → demo preset data; no LLM → no extraction, compile only. Any new optional dep must keep this property. To test degradation: `pip uninstall langchain langgraph -y && pytest` then reinstall.
- **Ontology is code, not hand-written OWL**: the DSL `src/moss/resources/ontology/moss.onto.yaml` is the single source of truth — including governance thresholds (`params:`: p0_window_days / stale_days / poll_interval_s) and the priority / stale rules (`rules:`, conditions are the same Expr grammar as defined classes, evaluated by `ontorepo/cwa.evaluate`; `compute_priority` and `decision_is_stale` in `models.py` just call `ontorepo/rules.py`). Edit the DSL, run `moss onto validate` (catches rule-table defects: duplicate names / identical conditions / bad `then`) then `moss onto build`. Do not hand-edit generated `.owl`/`.ttl`. `MOSS_PARAM_*` env overrides only apply with `DEBUG=true` — production thresholds must go through the DSL so they stay under `moss onto` versioning.
- **Cross-platform**: no `fcntl` (Unix-only; SQLite WAL handles concurrency); no `Path(__file__).parent.parent` (breaks pip-installed usage); use `pathlib.Path`, not string concatenation.
- **Two reasoning paths must not drift**: the HermiT path and the pure-Python fallback must classify identically. `test_hermit_matches_fallback` guards this (skipped without Java). If you change OWL defined classes, update the fallback in `owl_ontology.py` in the same change. Priority is single-source by construction: both paths bind `hasPriority` to `models.compute_priority`, which evaluates the DSL `rules.priority` — after editing rules run `pytest tests/test_m4_rules.py` (128-case equivalence matrix against the pre-externalization logic) plus `tests/test_compute_priority.py`.

## Test quirks

- Nine test modules:
  - `tests/test_ontology_repo.py` — regression guard for the Ontology Repo pillar: DSL validity, protocol conformance (must be all-green), HermiT↔fallback semantic equivalence.
  - `tests/test_compute_priority.py` — branch/boundary tests for `compute_priority` (P0–P4). Time is frozen via a module-level `NOW` constant (naive is fine — comparisons go through `models.aware()`); priority is computed from governance state, never set directly.
  - `tests/test_scenarios.py` — scenario simulations: 12 governance scenarios × 5-8 rounds of meeting/email interactions, each round = a source document (comment) + its deterministic extraction (ParsedResult/add_update) driven through the real engine→reasoner→compiler→runtime pipeline. Forces the Python-fallback reasoner via an autouse fixture; time is day-scale offsets from real `now`, and "passage of time" is simulated by backdating `last_update_at`/`created_at` then `save()`.
  - `tests/test_m1_data_integrity.py` — M1 data-integrity guards: concurrent-write no-lost-update (threads, separate engines), unique ID generation under concurrency, multi-step transaction rollback, rev conflict (If-Match semantics), timezone roundtrip / legacy-naive backfill, diff-persist idempotency, `save()` whole-graph semantics. **Write path rule under test**: engine write methods run inside `Storage.transaction()` (BEGIN IMMEDIATE + in-place `_sync_in`); `engine.save()`/`storage.save()` is the legacy whole-graph path (reset/import/test backdating) — do NOT use it for business writes on a possibly-stale graph. Every engine write method also goes through the audit hook (`_run_audited`: snapshot → run → diff → `audit_log` rows in the same transaction, nested writes deduped via `TxScope.audit_snap`); the legacy `save()` path writes NO audit rows. Wrap callers in `engine.audit_context(actor=…, source=…, reason=…)` to attribute writes; default actor is `system`.
  - `tests/test_m2_confirm_loop.py` — M2 confirm-loop guards: pending-not-in-graph, approve writes `field_sources` (by=llm/human + confirmed_by), reject + doc-hash dedup, batch-candidate filter, auth user/session roundtrip + scrypt fallback, Web review API (login, 401, `decided_by` only from session), eval alignment logic, corpus validity (≥30 gold ParsedResults). No LLM needed.
  - `tests/test_m4_params.py` — M4 #8/#10: DSL param defaults, `MOSS_PARAM_*` only under DEBUG, p0-window and stale thresholds shared by `compute_priority` and `OwlCompiler`, invalid/unknown params, onto diff non-breaking, reason-cache hit/miss/force/deepcopy/minute-bucket/scoping.
  - `tests/test_m4_rules.py` — M4 #9: DSL rules ≡ legacy priority logic over a 128-case matrix, no-match raises, structural validation, reordering rules in the DSL changes the result, stale rule, computed bridges declared end-to-end.
  - `tests/test_m5_delivery.py` — M5 delivery guards: LLM profile resolution (ollama/vllm/cloud + error cases), egress guard fail-closed (deny + public host → SystemExit with profile+allowlist; localhost/private/`*.local`/custom allow OK; allow egress OK; per-process cache), three-state `/api/health` + `moss.healthcheck` exit codes, `SCHEMA_VERSION` persisted to meta. No Docker needed (image build itself runs on a Docker-equipped build machine via `scripts/bundle.sh`).
- `tests/corpus/` is the labeled eval set (`NNN.txt` + `NNN.expected.json` under `<archetype>/<scene>/`); `moss eval tests/corpus` runs the real LLM pipeline against it and writes `docs/eval/` reports. Baseline numbers require a working LLM (key or local Ollama).
- `tests/test_m14_demo_readiness.py` — M14 demo-readiness guards, all from real on-site-style failures: (1) long documents are chunked *adaptively* — `Extractor._extract_adaptive` halves any chunk whose response hit `max_tokens` (`finish_reason=length`) and retries; a fixed chunk size fails because output size depends on decision density (60-decision minutes: 0 → 60 extracted). (2) Truncated output is loud (`extract_error`), never parsed into nothing. (3) `moss ingest --file` goes through `FileSource` (docx/pdf parsers; UTF-8 → GB18030 fallback — no mojibake). (4) `LLMClient` turns httpx's ImportError/ValueError on `socks://` proxies into a readable RuntimeError; CLI exits 1 instead of a traceback or a silent "no governance objects". (5) `moss doctor` warns on proxy env vars and on `serve` bound to 0.0.0.0 without `MOSS_API_TOKEN`. On-site runbook: `MoDou/docs/三Runtime_现场演示手册.md`.
- `tests/test_m12_llm_alignment.py` — M12 guards (decisive finding of the 万场景模拟): paraphrased re-mentions dedupe by title score only 8/26, but the LLM's own `candidate_matches` alignment (with `existing_context`) hits 26/26 including pairs scoring 0.00. The frozen engine uses that alignment only for issue→decision links; the non-frozen lever is the confirm loop: `review.aligned_existing_ids(parsed, title)` → pending detail's `possible_duplicates` = title rewrite-band ∪ LLM alignment (sorted); `batch_candidates` excludes items whose alignment relation is `update` (the LLM itself declared a re-mention), keeps `related` and unaligned. Alignment to a nonexistent id is ignored.
- `tests/test_m10_merge_at_confirm.py` — M10 merge-at-confirm guards (the non-frozen resolution for rewrite-band duplicates): `review.approve_pending(..., merges={extracted_title: existing_id})` applies the extracted non-empty fields to the existing decision via `update_decision` (title NOT overwritten), logs an Update (`source="review"`), stamps `field_sources` only for applied fields (`ref=merge:<pe>`), and the M6 hook bumps `version` once per merge. Both fail-loud checks run before the transaction (target must exist; title must be in this extraction). The merged item and its matching assignment are removed from the ingest so no duplicate is created; other items proceed normally. CLI `--merge TITLE=ID`, Web `ApproveRequest.merges`. Do not "simplify" by lowering the engine's 0.7 dedup threshold — frozen.
- `tests/test_m9_title_rewrite.py` — M9 rewrite-band guards. The real-LLM baseline showed 12 of 15 miss↔extra title pairs are the *same decision reworded* (`_title_match_score` ∈ [0.40, 0.70)); the same score is the engine's dedup threshold (frozen — untouched), so a weekly report rewording an existing decision creates a duplicate. Non-frozen levers only, all at the human-decision surface: `moss eval` labels rewrite-band pairs per doc (`rewrite_band_pairs`); the pending detail flags near-duplicates for `decisions[]` items too (was `assignments[]` only) and the inbox shows the flag; `review.batch_candidates` excludes near-duplicates at `NEAR_DUPLICATE_SCORE = 0.5` (distinct gold decisions never score ≥0.5 on the corpus — zero false positives) so reworded duplicates can't be batch-auto-approved. Do not lower the engine's 0.7 merge threshold to "fix" this — that's a frozen-semantics change.
- **`Decision.model_config = ConfigDict(validate_assignment=True)`** (M13) — every `setattr` on a decision is validated: a date string is coerced to datetime, garbage raises `ValidationError` at the assignment site. Found by a 10,000-step loop simulation: before, `update_decision(deadline="…")` corrupted the in-memory graph and crashed at persist time (far from cause), and the rolled-back transaction left memory diverged from the DB. Do not remove this flag — it looks like optional overhead but is the type boundary. T-09 locks it.
- `tests/test_m8_parsed_result_boundary.py` — M8 guards for the silent-drop defect found by a real LLM run: `ParsedResult` normalizes `List[dict]` fields whose items the LLM emitted as strings (`governance_gaps: ["未明确目标"]` → `{"description": …}`), `null` (→ `[]`), a bare scalar for the whole field (→ single-item list), or non-dict items (→ `{"description": str(x)}`) — the normalizer is total, so validation failure is a genuine exception. `ParsedResult.extract_error` carries the reason when extraction crashes: `Extractor.extract` / `AgentExtractor.ingest` return it instead of a bare empty result; `moss ingest` (text) prints it and exits 1 (crash ≠ "no decisions"); the email daemon path logs without exiting; `moss eval` records it per doc as `_error`. Before this, one such field failed validation and `Extractor.extract`'s `except` returned an empty `ParsedResult` — every decision in the document lost, no error shown. T-04 reproduces it with a stub LLM (no network). Real-run impact (deepseek-flash, 30-doc corpus): silent failures 8 → 0, decisions matched 31/50 → 34/50.
- `tests/test_m6_extraction.py` — M6 P2 machine seams (prompt prose is NOT asserted): `_ingest_in` reads LLM-shaped `decisions[]`/`assignments[]` carrying goal + the three lists (bare-string lists normalize via `as_str_list`; same-tx population keeps v1); both prompt templates `.format()` without error (example `{{ }}` pairing); `moss eval` is blind to contract keys (`DECISION_FIELDS` is fixed, `_merge_items` drops unknown keys). **M11 prompt rule (TITLE STYLE)**: titles are canonical noun phrases (no leading action verbs / process fillers); the examples in BOTH prompts were changed to match — examples and rules must agree or the model follows the examples. Real-LLM effect on the 30-doc corpus: title F1 0.66 → 0.84, rewrite-band docs 13 → 5. When editing extraction prompts, re-run `moss eval tests/corpus` and compare against `docs/eval/` before committing.
- `tests/test_m7_feedback_import.py` — M7 learning-loop guards: MoDou feedback lands as a `source=modou` Update **without** touching status/progress/risk/version (feedback is information, not verdict — owner declares DONE, MoDou assesses independently, disagreement is the signal); `feedback_id` idempotency; unmatched ids / bad JSON / wrong schema are reported, never swallowed; CLI exit codes; `feedback-status` distribution incl. DONE-without-assessment and latest-verdict-wins; **design-level envelopes speak for the decision** (a decision bound to a design + N items receives all their envelopes as Updates — `latest_verdict` prefers the newest `kind=design` update, else the newest any; T-10/T-11). **Cross-repo E2E lives in MoDou** (`tests/test_loop_e2e.py`, skips without `moss` installed): MOSS real export → MoDou real consume/feedback → MOSS real import. `tests/test_m6_web.py` T-13: `/api/dashboard` carries an `acceptance` block computed on the RBAC view (owner sees only own decisions' counts); `/api/decisions/{id}` carries `acceptance.latest_verdict`.
- `tests/test_m6_*.py` — M6 decision-contract guards (5 modules): model/storage (schema 5→6 migration, legacy JSON, SQLite roundtrip), engine version bump (T-13/14/15 are **defect-replay locks**: the bump lives in `_run_audited` with the transaction-initial snapshot as baseline — moving it out of the hook or reverting the baseline to the entry snapshot turns them red), review overrides (JSON-array / scalar / no-assignment path), export shape + CLI fail-loud, Web amend. Invariant: `COMMITMENT_FIELDS ⊆ _AUDIT_FIELDS["decision"]`.
- **RBAC rule (M3 #29)**: every `/api/*` route outside `_OPEN_PATHS` must carry `@protected("<perm>")` (`web/server.py`); `_build_route_perms()` runs at import and the app refuses to start if a route is undeclared. Principals resolve in `AuthMiddleware` (session cookie → user; Bearer service token → `service`; no token configured → `dev` admin). Scoped roles (`owner`, `dept_manager`) see a cropped graph via `_engine_view()`; out-of-scope reads/writes → 404 + audit `deny` row. RBAC tests: `tests/test_m3_rbac.py`.
- `test_fallback_matches_defined_semantics` works by monkeypatching module globals on `moss.owl_ontology`: `_java_checked=True`, `_java_available=False`, `_onto_instance=None`. If you refactor those module-level names, update the test in the same change.
- **Dashboard JS has no unit tests** — verify `web/static/index.html` changes in a real browser: `MOSS_HOME=<tmp> APP_PORT=<port> moss serve` in the background, seed via `GovernanceEngine(Storage("<tmp>/data"))`, then drive headless Chrome over CDP (`--headless=new --remote-debugging-port=<p> --no-proxy-server` — the dev machine may have `http_proxy` set, which returns 502 for localhost), `Runtime.evaluate` to read `.decision-row` / `#boardCount` / `#sUnassessed` and capture `Runtime.exceptionThrown`. Node ≥22 has built-in `WebSocket`/`fetch`; no Playwright needed. Done for the M7 dashboard acceptance (unassessed filter toggle restores the prior board filter; `showDetail` renders the「MoDou 验收」row).
- `test_hermit_matches_fallback` is `skipif` on `shutil.which("java")`. CI without Java will silently skip it.

## Commit + release

Commit format: `<type>: <description>` where type ∈ `feat | fix | refactor | docs | test | chore`.

Package version lives ONLY in `src/moss/__init__.py` (`__version__`); `pyproject.toml` reads it dynamically and the CLI `--version` imports it. Bump one place, not three.

Release (per CONTRIBUTING): bump `__version__` → update CHANGELOG (referenced by CONTRIBUTING but not yet in repo — create it) → tag `vX.Y.Z` → `python -m build && twine upload dist/*`. Confirm with the user before doing any of this.

## Licensing (respect when adding files)

Layered: code is MIT (`src/moss/` code, `tests/`, `demo/`); protocol specs under `src/moss/resources/ontology/` are CC BY 4.0, and their authoritative source is the OntologyOps repo. Do not move MIT code into the `resources/ontology/` directory or vice versa.
