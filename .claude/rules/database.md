---
paths:
  - "services/api/migrations/**"
  - "services/api/app/models/**"
  - "services/api/app/db/**"
  - "services/api/alembic.ini"
---

# Database

> **Paths**: `services/api/migrations/**`, `services/api/app/models/**`, `services/api/app/db/**`, `services/api/alembic.ini`

PostgreSQL 17, single store (no Redis — in-process LRU only, per `tech-stack.md`). SQLAlchemy 2 async (`AsyncSession` everywhere), Alembic for migrations. This rule lands with the first real content-storage subsystem: `artifact_blobs`.

## Migrations

- **Auto-applied in-process on every API boot, every environment.** `app/core/startup.py::run_startup` runs `alembic upgrade head` under a session-level advisory lock (key `0x5AFE5C11`) — race-safe across concurrent Machines. No Fly `release_command`, no manual migrate step. See `.claude/rules/ci-cd.md` § Deployment.
- **One revision per schema change**, named `YYYY_MM_DD_NNNN_<slug>.py`, `down_revision` chained to the prior head.
- **Every migration is reversible** — `downgrade()` drops what `upgrade()` adds. Current head: `0028_latest_scan_tie_break` (down-rev `0027_catalog_latest_scan_columns`) — data only, recomputes `latest_scan_*` for items whose latest scans share a timestamp; see § Latest-scan columns. Below it: `0027_catalog_latest_scan_columns` (down-rev `0026_add_crawler_alert_cooldown`). Below that: `0026_add_crawler_alert_cooldown` (down-rev `0025_widen_ingestion_trigger`) — adds two nullable columns to `crawler_cursors` (`last_alerted_at TIMESTAMPTZ`, `alert_signature VARCHAR(100)`) backing the per-source ingestion-alert cooldown (`framework/alerts.py`); durable so a worker restart doesn't reset the throttle and resume the Slack spam. No CHECK/enum; reversible drop. Below it: `0025_widen_ingestion_trigger` (down-rev `0024_skill_compat_all_agents`) — widens `chk_ingestion_runs_trigger` to admit the `reconcile` value the overdue-cycle reconciler writes (PR #129 added the writer but no migration widened the 0013 CHECK, so every reconcile run-record INSERT was silently rejected; see § Ingestion runs). Below it: `0024_skill_compat_all_agents` re-derives the `skill` agent_compatibility set to all eight agents, and `0023_agent_component_scan_link` (down-rev `0022_drop_agent_verify_waitlist`) adds the nullable `agent_runs.component_scan_run_id` FK → `scan_runs(id)` `ON DELETE SET NULL` (DB-only `x-postgresql-extra-columns` on `agent-scan-report.schema.json`; the generated `AgentRun` model carries the `mapped_column`, NOT the wire entity), linking a best-effort CLI-captured component scan (the `scan --local` upload of the scanned platform's installed capabilities) onto the agent run so the Agent Report projects that run's per-capability `scans` into the **Component Scores** tab; NULL on web / `--print-skill` paths (no local filesystem); `SET NULL` (not CASCADE) so deleting the component scan never deletes the behavioral run; lineage …→0021→0022→0023→0024→0025→0026→0027. See § Agent directory surface. The per-revision DDL for the full `0001 → 0027` lineage lives in the migration files themselves (`services/api/migrations/versions/`) — read those / `git log` rather than mirroring the whole history here. Each feature-bearing revision has a dedicated section below: `§ Agent directory surface` (0020–0023), `§ Agent scan` (0019), `§ Install events` (0015), `§ CLI Proof-of-Work spent ledger` (0016), `§ Auto-scan queue-of-record` (0014), `§ Ingestion runs` (0013). Reversible downgrades throughout.
- Naming follows `.claude/rules/naming-conventions.md` § Database (plural snake_case tables, `idx_`/`uq_`/`chk_` constraints, `<singular>_id` FKs).
- **Models are codegen-driven (since migration `0009`).** The ten **schema-backed** models — the six original (`CatalogItem`, `Scan`, `Finding`, `ScanRun`, `VendorVerification`, `VendorResponse`) plus `IngestionEvent` + `MergeCandidate` plus `AgentRun` + `AgentFinding` — are **generated** from `schemas/` into `app/models/generated/` (full column projection, native PG enum columns — see `schema-driven-development.md` § SQLAlchemy generation + `contributor-docs/codegen.md`). The **seventeen internal stores** with no JSON-Schema source and no wire DTO stay **hand-written** under `app/models/*.py`: `ItemSource`, `RateLimit`, `UploadFile`, `ArtifactBlob`, `ScanEvent`, `Author`, `CrawlerCursor`, `PopularityFormula`, `AccessLog`, `AdminAuditLog`, `IngestionRun`, `RepoFetchState`, `InstallEvent`, `CliPowSpent`, `AgentEvidence`, `AgentRunTokenSpent`, `AgentScanTelemetry`. **Criterion**: a table with a JSON Schema that is serialized over the API is generated (Pydantic+Zod+TS+SQLAlchemy together — there is no DB-only codegen mode); a table never serialized over the API stays hand-written. All are registered + relationship-wired in `app/models/__init__.py` (+ `_relationships.py`) so `Base.metadata` sees every table.

## Engine statement-timeout (`db/session.py`)

The shared async engine (`app/db/session.py`) sets DB-layer timeouts via asyncpg `connect_args` (`engine_connect_args(settings)`) + pool kwargs (`_engine_kwargs(settings)`) so a saturated **or wedged** Postgres connection **fast-fails** instead of hanging. **Each failure mode needs its own bound** — a hard lesson from the staging incident where every DB request hung indefinitely with *no* 503 (a half-open connection that none of the first two bounds could catch):

| Failure mode | Bound | Surfaces as | Handler → |
|---|---|---|---|
| Pool exhausted (no free slot) | `pool_timeout` (`DB_POOL_TIMEOUT_S`, 10 s) | `sqlalchemy.exc.TimeoutError` | `_pool_timeout_handler` → 503 |
| Slow **query** (server IS processing) | `statement_timeout` (`DB_STATEMENT_TIMEOUT_S`, 30 s, server-side) | `DBAPIError` SQLSTATE `57014`/`25P03` | `_statement_timeout_handler` → 503 |
| **Half-open connection** (dead socket, no TCP reset) | `command_timeout` (`DB_COMMAND_TIMEOUT_S`, 35 s, **client-side**) | **unwrapped builtin `TimeoutError`** (`.orig` None) | `_command_timeout_handler` → 503 |
| **The cancel after `command_timeout`** (asyncpg waits for the server to confirm it, with no limit) | `BoundedAsyncpgConnection` (`app/core/dead_connections.py`, 10 s) | connection dropped, the original `TimeoutError` propagates | same |

- **`statement_timeout`** is **server-side**: Postgres aborts the statement (SQLSTATE `57014`). It can only fire when the server *receives* the query — useless for a dead socket the query never reaches. `_statement_timeout_handler` maps `57014`/`25P03` to 503 and re-raises any other `DBAPIError` so a genuine DB error still 500s + reports to PostHog.
- **`idle_in_transaction_session_timeout`** (same value as `statement_timeout`) — reclaims a connection left idle inside an open transaction.
- **`command_timeout`** is **client-side** and is the ONLY bound for a half-open connection: a query (or `pool_pre_ping`'s `SELECT 1`) writing into a dead socket waits forever, since the server never replies and `statement_timeout`/`pool_timeout` don't apply. asyncpg bounds it and raises a builtin `TimeoutError` (verified: UNWRAPPED, NOT a `DBAPIError`); `_command_timeout_handler` maps it to 503. **Set ABOVE `statement_timeout`** (35 > 30) so a legit slow query gets the clean server-side 503 first. **Default flipped off→on** after the incident. **It is not enough alone**: the next call on that connection (the rollback) hung forever until `BoundedAsyncpgConnection` bounded it (Dec 2026). Every asyncpg pool or engine that can meet a dead connection needs that `connection_class`. The job queue's psycopg pool has its own bound, `INGESTION_QUEUE_COMMAND_TIMEOUT_S`.
- **`pool_recycle`** (`DB_POOL_RECYCLE_S`, 1800 s) is the **proactive** half (asyncpg has no TCP-keepalive knob): a connection silently dropped by a proxy / 6PN / PG-side close can't outlive the window. With `pool_pre_ping` (liveness check on checkout, now fail-fast thanks to `command_timeout`) the pool self-heals — the bad connection is discarded and a fresh one established.

> **Why `/health` didn't catch the incident:** `health.py` does zero DB I/O (reads in-memory `startup_state`), and Fly's machine check probes `/api/v1/health`, so Fly kept serving a machine whose DB was completely unreachable. A DB-dead api machine looks healthy; only the DB-backed routes hang. The fix bounds those routes; recovery from an *already*-wedged pool still needs a machine restart.

**Exemptions (must NOT be aborted mid-operation):**
- **Alembic migrations** run on a **separate** engine (`migrations/env.py::async_engine_from_config`) — never see these `connect_args`.
- The **migration advisory lock** (`core/startup.py::_run_migrations_locked`) runs on a dedicated AUTOCOMMIT connection with no timeouts. `CREATE INDEX CONCURRENTLY` waits for older transactions and running statements, so neither side may stay open during a migration: the holder never sits in an open transaction, and waiters poll `pg_try_advisory_lock` instead of blocking in `pg_advisory_lock`. Either mistake hangs the boot in a wait Postgres can't detect as a deadlock (`tests/core/test_startup_migration_lock.py`).
- The **procrastinate-schema advisory-lock holder** (`ingestion/worker.py::apply_procrastinate_schema_locked`) `SET LOCAL statement_timeout = 0` + `idle_in_transaction_session_timeout = 0` on its lock session: it holds a session-level `pg_advisory_lock` idle-in-transaction for the whole schema-apply, and `idle_in_transaction_session_timeout` would TERMINATE the session → release the lock → let another Machine race the DDL. `SET LOCAL` scopes the exemption to that one transaction (no pooled-connection contamination).
- The **CONCURRENTLY materialized-view refresh** (`ingestion/tasks_authors.py::author_summary_refresh`) runs on a dedicated short-lived AUTOCOMMIT engine with NO `statement_timeout` (a large-catalog refresh can exceed the cap), disposed immediately — so neither the refresh is aborted nor the shared pool contaminated.

Per-tier override: the API can run a tighter `DB_STATEMENT_TIMEOUT_S` than the bulk worker via `fly.*.toml [env]`. See `environment-config.md` + `security.md` (the bounded-503 back-pressure posture).

## Latest-scan columns (`catalog_items.latest_scan_*`, migration 0027)

Catalog reads need each item's latest scan. Computing that over all of `scans` per request is what overloaded production, so the answer is stored on the item.

| Column | Role |
|---|---|
| `latest_scan_id` | The scan row. Deliberately no FK: it would add a lock on `scans` and a circular reference, and every delete path already refreshes. |
| `latest_scan_score` / `latest_scan_tier` / `latest_scanned_at` | Copied from that scan. |

- **"Latest" = newest scan with `tier != 'unscoped'`**, the same definition the item page and sitemap use. A rescan's placeholder doesn't blank the row. An item with no completed scan is NULL in all four. **Scans sharing a timestamp go to the lower score**, then the higher id, so a tie never hides a worse result. `refresh_latest_scan`'s SQL and `app/queries.py::NEWEST_SCAN_FIRST` (the item page) use the same order, so the page and the list agree. Migration 0028 applied it to rows already tied.
- **One writer: `app/scan/persistence.py::refresh_latest_scan(session, item_ids)`.** Anything that adds, scores, moves or deletes a `scans` row must call it in the same transaction. Today: `_apply_scan_result`, the promotion merge, `delete_run_cascade`, `reset_failed_run_for_rerun`. It must not move `updated_at`, which the `recent` sort reads.
- **Existing rows** are filled by the hourly `latest_scan_backfill` task (`ingestion.md` § Periodic tasks), not the migration, because migrations run on API boot.
- DB-only `x-postgresql-extra-columns` on `catalog-item.schema.json`: not on the wire entity.
- **Readers:** `GET /items`, related items, `/stats`, the tier facet and the items sitemap all read these columns and must not read `scans`. `tests/routers/test_catalog_query_shape.py` guards this.

**Migrating a busy table.** 0027 runs in an autocommit block. The `ALTER` takes a 3s `lock_timeout` and retries, because an unbounded wait would queue every read behind it and a failure would put the API in degraded mode while `/health` stays 200. Indexes use `CREATE INDEX CONCURRENTLY`, each dropped first so an interrupted build's INVALID index can't survive a re-run.

**Partial-index predicate trap.** The list indexes are partial on `archived = false AND visibility = 'public'`. SQLAlchemy's `CatalogItem.archived.is_(False)` renders `archived IS false`, which Postgres does **not** treat as implying that predicate, so the query falls back to a seq scan and sort. A query meant to use these indexes must spell the predicate as literal `archived = false`. The upload filter's index (`idx_catalog_items_list_uploads`, 0029) also needs a literal `source_kind = 'upload'` (`app/queries.py::UPLOADED_ITEM`): as a bound parameter, a reused generic plan can't use it.

## Native enum types (migration `0009`)

`0009_native_enum_types` converts the six schema-backed tables' enum columns from `VARCHAR(20) + CHECK` to **native PG enum types** (`kind`, `popularity_tier`, `tier`, `scan_source`, `scan_run_status`, `severity`, `sub_score`, `status_at_scan`, `vendor_verification_state`, `visibility`, `source_kind`) so the generated `sa.Enum(..., native_enum=True, create_type=False)` columns match the DB. The closed value sets are the single source of truth shared by `0009`, the original CHECK constraints, and `app/models/generated/_base.py`. A new/changed enum value = update all three + a migration. `item_sources.registry_id` + `rate_limits.bucket` are intentionally NOT converted (internal hand-written tables, no generated native-enum column).

## Per-capability scans (`scan_runs`)

One repo scan discovers + scores N capabilities (a Skill, an MCP server, hooks, …) and fans out to N `scans` rows grouped under one `scan_runs` row. This overturns the original *"one catalog_item per (github_org, github_repo)"* decision — **one catalog_item = one capability**, and several capabilities can share one repo URL. (Unlisted runs use per-run **shadow** catalog_items — see § Upload + visibility.)

| Piece | Shape | Role |
|---|---|---|
| `scan_runs` | `id` PK; `idempotency_key` UNIQUE; `github_url`/`ref_sha`; `repo_aggregate_score` (0–100 chk) + `repo_tier` (chk); `kind_tally` JSONB; `capability_count`; `rubric_version`/`engine_version`/`source` (chk)/`latency_ms`/`file_count`; `status` (chk); timestamps | The repo scan. `repo_aggregate_score` = rounded mean of its capability scores. `/scans/runs/<run_id>` is the repo report. |
| `scans.scan_run_id` | nullable FK → `scan_runs` (`SET NULL`) | Links a per-capability scan to its run. Backfilled 1:1 for legacy/seed scans. |
| `scans.component_path` | String(1024) nullable | Relative path of the scanned capability subtree (`null`/`""` = whole-repo). |
| `scan_events.scan_run_id` | nullable FK → `scan_runs` (`CASCADE`) | SSE progress re-keys onto the run (channel `scan_progress_<run_id>`); `scan_events.scan_id` is now nullable. |

- **`UNIQUE(catalog_items.github_url)` is dropped** (replaced with non-unique `idx_catalog_items_github_url`) — shared-repo capabilities need it. The slug UNIQUE stays; per-capability slug is `<org>--<repo>--<kind>-<name>[-<hash6>]` (see `naming-conventions.md` § slug grammar).
- **Discovery → fan-out** lives in `app/scan/discovery.py` (pure) + `app/scan/engine.py::run_repo_scan`; persistence in `app/scan/persistence.py::persist_completed_scan_run`. Snapshots/manifests are **per-capability subtree**.
- **Backfill (migration 0007):** one `scan_runs` row per existing `scans` row (each a 1-capability run, reusing the scan's idempotency_key). Removed capabilities on a rescan are **not deleted** (archived-public policy).

## Auto-scan queue-of-record (`catalog_items` recency + `repo_fetch_state`, migration 0014)

The durable auto-scan pipeline (`app/ingestion/tasks_scan.py`) uses **catalog_items as the queue-of-record** — there is no separate scan-queue table; the reconciliation drainer re-derives what to scan from these columns each tick. Migration 0014 collapsed the two scan-depth columns (`last_deep_scan_at`/`last_lite_scan_at`, deep/lite had no engine difference) into one change-gated set.

| Column | Role |
|---|---|
| `catalog_items.last_scanned_at` | When this capability was last scored (NULL = never scanned → coverage selection). |
| `catalog_items.scanned_rubric_version` / `scanned_engine_version` | The rubric/engine SHAs active at the last scan. A mismatch vs the current versions → the reconciliation drainer re-selects the repo for a **re-eval from stored bytes** (`source='rescan_rules'`, no GitHub re-crawl). |
| `catalog_items.last_checked_at` | When the repo ref was last resolved (200 **or** 304). A 304 / unchanged ref bumps this without a scan; `< now() - SCAN_FRESHNESS_DAYS` → a cheap periodic re-check. |

All four are stamped across **every public-github capability sharing the repo URL** on a completed scan (they move together). They are `x-postgresql-extra-columns` (DB-only — not on the wire DTO).

**`repo_fetch_state`** (hand-written internal store) holds the per-repo conditional-fetch validators so an unchanged repo costs a free 304 against the shared GitHub App-token budget:

| Column | Role |
|---|---|
| `github_url` PK | The per-repo key (catalog_items is per-capability, scan_runs per-run — neither is a stable per-repo home). |
| `etag` / `last_modified` | Sent as `If-None-Match` / `If-Modified-Since` on the next ref resolve. |
| `resolved_ref_sha` | HEAD commit SHA at the last resolve — the content-change signal (changed SHA → re-fetch + scan). |
| `last_checked_at`, `created_at`, `updated_at` | Bookkeeping. |

**Stale-run recovery (`recover_stale_scans`).** On boot, runs still `pending`/`running` past a 15-minute grace are flipped to `failed` — they're orphans of an interactive `POST /scans` (`asyncio.create_task`) dropped by a restart. The **durable** bulk path self-heals instead (Procrastinate retries the idempotent job + the reconciliation `last_scanned_at IS NULL` predicate re-selects anything unfinished), so recovery touches only the orphaned `scan_runs` rows, never the queue. Testable inner: `app/queue/scan_runner.py::mark_stale_runs_failed`.

## Stored artifact snapshots (`artifact_blobs`)

The stored-public-artifact-snapshot feature persists the raw bytes of scanned **text** files so the item page can render line-level version diffs and serve a SaferSkills-built `.zip`. Three pieces:

| Piece | Shape | Role |
|---|---|---|
| `artifact_blobs` | `sha256` (64-char hex) PK → `content` (bytea), `byte_size`, `is_binary`, `created_at` | Content-addressed dedup store. One row per unique file body across all scans/items. |
| `scans.file_hashes` | JSONB `{path → sha256 \| null}` | Per-scan snapshot manifest. `null` = the file is known-but-not-stored (binary / oversize sentinel). Joins a scan back to its blobs. |
| `catalog_items.content_hash_sha256` | 64-char hex | Stable identity of the whole snapshot (sha256 of the sorted `file_hashes` map). Enables future drift detection. |

### Contract

- **`artifact_blobs` is internal storage only** — NOT part of the generated entity pipeline. No `schemas/*.schema.json`, no Pydantic/Zod/TS DTO, no wire exposure of the model itself. It is reached only via `app/scan/persistence.py` (write) and `app/services/artifact_diff.py` + `app/routers/items.py` (read).
- **Capture is content-addressed + idempotent.** `persistence.py::_capture_snapshot` upserts with `pg_insert(...).on_conflict_do_nothing(index_elements=["sha256"])` — identical bytes never duplicate, re-scans are cheap.
- **Text-only, per-file cap.** Binaries (null-byte heuristic) and files over the per-file cap (`_SNAPSHOT_MAX_PER_FILE_BYTES`, 5 MiB) are recorded as `{path: null}` — present but not stored.
- **Verbatim, not redacted.** Bytes are stored as-is (public GitHub content at the scanned ref). This is the one locked exception to `.claude/rules/security.md` § Secrets Management #5; the scan *trace* stays no-raw-payload. See § Scan-trace transparency there.

### Retention + deletion

- Stored snapshots are the **"stored public artifact snapshots"** retention tier (`security.md` § Vendor-data isolation): public + indefinite + immutable per scan.
- **Deletion is via the vendor-appeals workflow only** (`vendor-appeals.md`) — never an inline user delete. An appeal clears the affected scan's `file_hashes` references; the blob rows themselves are **swept later** (a blob unreferenced by any scan's `file_hashes` is eligible for a background sweep), NOT hard-deleted inline (a blob may be shared by other scans/items via dedup).

## Upload + visibility (`upload_files`, migration 0008)

Direct artifact upload + private (unlisted) scans. Uploads are a second front-end producing the same per-capability file index; visibility (`public` | `unlisted`) and `source_kind` (`github` | `upload`) are orthogonal columns on `scan_runs` + `catalog_items`. An upload may be **one file, one `.zip`, or N loose files** — all three resolve to the same combined `files_index` the engine scans like a repo, so the schema is unchanged. For a multi-file batch `scan_runs.original_filename` is the display label `"{n} files"` (the durable `content_hash_sha256` is computed from `files_index`, so the public-upload idempotency cache is unaffected by the label).

**Multi-file fan-out (per-file tabs report) needs NO migration.** A **flat** multi-file upload (top-level files, no subdirectories) fans into **one capability per file** (`discover_capabilities(source_kind="upload")`, runtime-only) — even when one file is a recognized anchor like `SKILL.md`; a structured `.zip` with subdirectories keeps normal directory-based discovery. It persists as N `scans` + N `catalog_items` under one `scan_runs` row, exactly the existing fan-out `persist_completed_scan_run` already handles. The per-file source viewer + `.zip` are read from the pre-existing `scans.manifest_*` + `scans.file_hashes` columns (`_pick_manifest` gains a single-loose-file fallback); the report DTO carries them per-`CapabilityRow`. No new column, no head-revision bump (still `0008_add_upload_and_visibility`).

### Schema additions

| Piece | Shape | Role |
|---|---|---|
| `scan_runs.visibility` | `VARCHAR(20)` NOT NULL DEFAULT `'public'` (chk IN `public`,`unlisted`) | Run-level visibility. Unlisted runs skip the public catalog, mint a `share_token`, and expire. |
| `scan_runs.source_kind` | `VARCHAR(20)` NOT NULL DEFAULT `'github'` (chk IN `github`,`upload`) | Where the bytes came from. |
| `scan_runs.share_token` | `VARCHAR(64)` NULL UNIQUE | Unguessable token; the `/scans/r/<token>` permalink key for unlisted runs. |
| `scan_runs.expires_at` | `TIMESTAMPTZ` NULL | Unlisted-only TTL (90 days). Partial index `idx_scan_runs_expires_at WHERE visibility='unlisted'`. |
| `scan_runs.original_filename` | `VARCHAR(255)` NULL | The uploaded file's display name (uploads only). |
| `scan_runs.content_hash_sha256` | `VARCHAR(64)` NULL | The durable `artifactSha256` source — sha256 of the sorted `{path → sha256}` map. Drives the public-upload slug `arthash8`. |
| `scans.github_url` / `scans.ref_sha` | **both relaxed to NULLABLE** | Uploads set both NULL — no synthetic sentinel. `scans.catalog_item_id` stays NOT NULL. |
| `catalog_items.visibility` / `source_kind` | same checks + defaults as on `scan_runs` | Mirrors run visibility onto the catalog row. Indexed `idx_catalog_items_visibility`. |
| `catalog_items.owner_run_id` | `UUID` NULL FK → `scan_runs(id)` `ON DELETE CASCADE` | The **shadow-row marker** — NULL on canonical (public) rows, set on per-run unlisted shadow rows. Partial index `idx_catalog_items_owner_run_id WHERE owner_run_id IS NOT NULL`. |
| `catalog_items.github_org` / `github_repo` / `default_branch` | **relaxed to NULLABLE** | Uploads have no repo coordinates (`github_url` was already nullable). |
| `rate_limits.bucket` chk | `chk_rate_limits_bucket` recreated | Adds `private_lookup` (now: `scan_submit`, `scan_read`, `item_read`, `item_list`, `artifact_download`, `private_lookup`). |
| `upload_files` (NEW) | `id` UUID PK; `scan_run_id` UUID NOT NULL FK → `scan_runs(id)` `ON DELETE CASCADE`; `path` VARCHAR(1024); `content` BYTEA NULL; `byte_size` INTEGER; `is_binary` BOOLEAN DEFAULT false; `created_at`. Index `idx_upload_files_scan_run_id`. | Per-run upload byte store for unlisted uploads. |

### `upload_files` contract

- **Internal storage only** — NOT part of the generated entity pipeline (no `schemas/*.schema.json`, no Pydantic/Zod/TS DTO, no wire exposure). Mirrors `artifact_blobs`. Hand-written model `app/models/upload_file.py`, registered in `app/models/__init__.py`.
- **Per-run, NO dedup.** Unlike `artifact_blobs` (content-addressed, shared), `upload_files` rows are scoped to one `scan_run_id` — per-run isolation avoids dedup-induced privacy coupling between unlisted runs.
- **`content` NULL = binary/oversize sentinel** (same heuristic as snapshots: null-byte detection + per-file cap).

### Visibility-split storage rule

Where scanned bytes land depends on `source_kind × visibility`:

| Source × visibility | Store | Dedup | Retention |
|---|---|---|---|
| `github` (any visibility) + `upload` / `public` | `artifact_blobs` (reuse `_capture_snapshot`) | yes (content-addressed) | indefinite |
| `upload` / `unlisted` | `upload_files` (per `scan_run_id`) | no | 90-day `expires_at` |

The read resolver is `app/services/artifact_bytes.py::resolve_snapshot(session, scan)` + `resolve(session, scan, path, sha)` — `artifact_blobs` first by sha, else `upload_files` by `scan_run_id + path`. `artifact_diff.load_snapshot` now delegates to `resolve_snapshot`.

### Unlisted catalog identity — per-run shadow rows (Option A)

- Public scans use `ensure_capability_item` (canonical, `owner_run_id=NULL`); public uploads use `ensure_upload_capability_item` (canonical, `source_kind='upload'`, `sources=[{registryId:'upload',...}]`).
- Unlisted runs (github OR upload) use `create_unlisted_shadow_item` — a fresh row with `owner_run_id=run.id`, `visibility='unlisted'`. Shadow slugs are never served from the public catalog.

### Deletion contract — `delete_run_cascade`

The `scans → scan_runs` FK **stays `ON DELETE SET NULL`** (not altered by 0008). Run deletion goes through the explicit ordered routine `app/scan/persistence.py::delete_run_cascade(session, run_id, *, allow_public=False)`, which deletes in order: **findings** (by scan_id in the run's scans) → **scan_events** → **scans** → **shadow `catalog_items`** (`owner_run_id` only) → **upload_files** → **scan_runs**. It **never touches `artifact_blobs`** (shared/deduped — swept separately). Token-delete + the expiry sweep call it with `allow_public=False` (refuse public runs); only the operator runbook passes `allow_public=True`.

### Idempotency cache never serves a `failed` run — re-run in place

The public idempotency cache (`scan_runs.idempotency_key` UNIQUE, `select_existing_run_by_idempotency`, used by `POST /scans` + `POST /scans/upload`) returns a cached run **only** when it is `completed` or still in flight (`pending`/`running`). A **`failed`** idempotency hit is NOT a cache hit: re-submitting the same content must re-attempt the scan, not re-serve the stale failure forever (a transient infra failure since fixed — e.g. the asyncpg-NOTIFY-pool incident left runs cached `failed`, so a public re-upload kept rendering "scan didn't complete"). The submit routers detect a `failed` hit and call `app/scan/persistence.py::reset_failed_run_for_rerun(session, run)`, which **reuses the run id** (so its report URL keeps working) — resetting `status→pending` + score/tier/tally/counts, and clearing the run's children (mirrors `delete_run_cascade`'s child order but KEEPS the `scan_runs` row), so in particular the stale `scan_events` are deleted and the SSE replay re-streams the fresh run from `event_seq` 1. Then it re-dispatches the scan task on the same id. Unlisted runs never cache (per-submission nonce), so this applies only to the public path.

### Expiry sweep

`app/core/sweeps.py::run_sweep_loop` — an in-process asyncio loop every `SWEEP_INTERVAL_SECONDS` (default 3600) under a **NEW** advisory lock `0x5AFE5C12` (distinct from the migration lock `0x5AFE5C11`). Started from the FastAPI lifespan in `app/main.py` AFTER `run_startup` + pool init, only when `startup_state.is_healthy`, and cancelled on shutdown. `sweep_unlisted(session)` deletes `scan_runs WHERE visibility='unlisted' AND expires_at < now()` via `delete_run_cascade`. `sweep_ingestion_runs(session)` (same tick, same `0x5AFE5C12` lock) deletes `ingestion_runs WHERE started_at < now() - interval '90 days'`. `sweep_cli_pow(session)` (same tick, same `0x5AFE5C12` lock) deletes `cli_pow_spent WHERE expires_at < now()` (the spent single-use PoW ledger — a row is dead once its challenge has expired). `sweep_agent_runs(session)` (same tick, same lock) deletes expired unlisted Agent Reports — `agent_runs WHERE visibility='unlisted' AND expires_at < now()` via `delete_agent_run_cascade`. `sweep_agent_run_tokens(session)` (same tick, same lock) deletes `agent_run_token_spent WHERE expires_at < now()` (mirrors `sweep_cli_pow` — the one-time submit-token ledger). Coexists with the existing unreferenced-`artifact_blobs` sweep.

## Ingestion runs (`ingestion_runs`, migration 0013)

The eagle-eye observability table — **one row per ingestion cycle attempt**, written by `app/ingestion/tasks.py` at the cycle chokepoint in **independent sessions** (2 commits: a `running` row on start via `record_run_started`, a `succeeded`/`failed` update on end via `record_run_finished`), so a cycle whose own transaction rolls back still leaves a durable failure record.

| Piece | Shape | Role |
|---|---|---|
| `ingestion_runs` | `id` UUID PK; `source`; `trigger` (chk `scheduled`/`manual`/`force`/`reconcile` — `reconcile` added in `0025_widen_ingestion_trigger`); `status` (chk `running`/`succeeded`/`failed`); `started_at`/`ended_at`/`duration_ms`; `items_seen`/`items_added`/`items_updated`/`http_304_count`/`http_5xx_count`; `attempt`; `error_class`/`error_message` (≤2048 chars); `created_at` | Run history + rolling failure-window source for `GET /admin/sources` + `…/{source}/runs`. |

- **Internal storage only** — NOT part of the generated entity pipeline (no `schemas/*.schema.json`, no Pydantic/Zod/TS DTO, no wire model). Hand-written `app/models/ingestion_run.py`, registered in `app/models/__init__.py`. The admin endpoints serialize it via hand-built dicts (the `data`-envelope style), never a generated response_model.
- **`error_message` is bounded exception text only** — never raw artifact payload (the scan-trace no-raw-payload invariant, `security.md`).
- **Run-level metrics come from here; cursor-level health stays on `crawler_cursors`** (`consecutive_failure_count` + `last_successful_cycle_at`). The pure verdict logic is `app/ingestion/framework/health.py`. The `trigger` is threaded from the call site: periodic → `scheduled`, admin force-cycle → `force`, `run_one_cycle` → `manual`, the overdue-cycle reconciler → `reconcile` (`tasks.defer_source_cycle`). **A new `trigger` value needs a CHECK-widening migration** (the value list is hardcoded in the migration, per `ingestion.md` § Adding a provider) — the omission of `reconcile` from 0013 was the keystone staging bug (every reconcile run-record was rejected → the reconciler saw no attempts → re-fired daily sources every 15 min).
- **Stale-running reaper (orphan recovery).** A worker reload BETWEEN `record_run_started` and `record_run_finished` orphans a row in `status='running'` forever — the eagle-eye view then reads the source as permanently `stuck` (`health.is_stuck` over `min(started_at) FILTER (status='running')`) and inflates the `running` count. `app/ingestion/tasks.py::mark_stale_ingestion_runs(session, *, cutoff)` flips every `running` row older than `cutoff` to `failed`/`StaleRunReaped`; `recover_stale_ingestion_runs` is the session-owning wrapper (grace = `INGESTION_STALLED_SECONDS`, default 4h — the SAME worst-case-cycle-safe constant `ingestion_stalled_retrier` uses). It runs at **boot** (`app/main.py`, right after `recover_stale_scans`) **and every 15 min** (the `ingestion_run_reaper` periodic task, `queue='periodic'`). Mirrors `scan_runner.recover_stale_scans` for the ingest side; **distinct from `ingestion_stalled_retrier`**, which re-queues abandoned Procrastinate *jobs* (a `running` run-record is not a job and has nothing to retry). The age-based reap can stamp a still-live long cycle (a multi-hour mcp_registry catch-up); `record_run_finished` therefore clears `error_class`/`error_message` on a later `succeeded` finish.
- **Retention: 90 days**, swept by `sweep_ingestion_runs` (§ Expiry sweep, lock `0x5AFE5C12`).

## Install events (`install_events`, migration 0015)

The opt-in install-telemetry store — **one row per opt-in install reported by the `saferskills` CLI** (`POST /api/v1/installs`). Replaces the `items.py::_mock_install_activity` placeholder with a real GROUP-BY aggregate (this_week/this_month/all_time + agent distribution).

| Piece | Shape | Role |
|---|---|---|
| `install_events` | `id` UUID PK; `catalog_item_id` UUID FK → `catalog_items(id)` `ON DELETE CASCADE`; `agent` (native enum — the 8-agent set); `kind` (native enum — reuses the `0009` `kind` type); `cli_version` VARCHAR(32) NULL; `redacted_ip` VARCHAR(64) NULL; `created_at`. Index `idx_install_events_item_created (catalog_item_id, created_at DESC)`. | Real `install_activity` counts on the item-detail surface. |

- **Internal storage only** — NOT part of the generated entity pipeline (no `schemas/*.schema.json`, no Pydantic/Zod/TS DTO, no wire model). Hand-written `app/models/install_event.py`, registered in `app/models/__init__.py`. The endpoint DTOs (`InstallReportRequest`, `AgentShare`) are hand-written wrappers, not generated entity shapes.
- **Native `agent` enum is NEW in 0015** (the 8 canonical ids); the `kind` enum is reused from `0009`. The closed `agent` value set is shared by the migration, `app/models/install_event.py::AGENT_VALUES`, and `app/services/agent_compat.py::AgentName` — change all three + a migration for a new agent.
- **`redacted_ip` is `/24`-(v4) or `/48`-(v6) at write time** (`app/routers/installs.py` via `access_log_middleware.redact_ip`) — a raw IP is never stored. Closed-enum agent + kind only; no slug-in-clear, no PII (`privacy.md` + `security.md` § Vendor-data isolation).
- **Retention: retained** (redacted, no PII) so the `all_time` count survives — distinct from `access_log`'s 30-day sweep. Opt-in only (CLI first-run consent).

## CLI Proof-of-Work spent ledger (`cli_pow_spent`, migration 0016)

The single-use ledger for the stateless CLI Proof-of-Work scan-submit gate. The
install CLI can't solve a Turnstile CAPTCHA, so the API issues a
stateless HMAC-signed challenge (`GET /api/v1/scans/cli-challenge`) that the CLI
brute-forces and replays in the `X-SaferSkills-CLI-PoW` header. The challenge
itself is stateless (no server storage); the **only** thing persisted is "this
exact solved challenge has been spent", to block replay.

| Piece | Shape | Role |
|---|---|---|
| `cli_pow_spent` | `challenge_sha256` VARCHAR(64) PK; `expires_at` TIMESTAMPTZ NOT NULL; `created_at` TIMESTAMPTZ DEFAULT now(). Index `idx_cli_pow_spent_expires_at`. | Single-use replay guard — a solved challenge is claimed via `INSERT ... ON CONFLICT DO NOTHING`; a replay inserts 0 rows → 403 (silent, no duplicate-key ERROR log). |

- **Internal storage only** — NOT part of the generated entity pipeline (no `schemas/*.schema.json`, no Pydantic/Zod/TS DTO, no wire model). Hand-written `app/models/cli_pow_spent.py`, registered in `app/models/__init__.py`. The endpoint DTO (`CliChallengeResponse`) is a hand-written wrapper.
- **Verify is `app/services/cli_pow.py`** — constant-time HMAC compare, expiry check, leading-zero-**bits** ≥ `cli_pow_difficulty` on `sha256(challenge‖solution)`, then the single-use `INSERT ... ON CONFLICT DO NOTHING` (rowcount 0 = replay → 403; the row commits with the downstream rate-limit upsert). The exact wire byte-layout is documented there + mirrored in `cli/src/core/pow.rs` (a cross-checked unit test on both sides locks the interop). No payload, no PII — only a hash + an expiry.
- **`chk_rate_limits_bucket` gains `cli_scan_submit`** (the PoW-path per-IP cap, distinct from the Turnstile `scan_submit` bucket). VARCHAR+CHECK (the `rate_limits` table is internal hand-written, not native-enum) — lineage 0001 → 0006 → 0008 → 0016.
- **Retention: swept by `sweep_cli_pow`** (§ Expiry sweep, lock `0x5AFE5C12`) once `expires_at` passes — the challenge is invalid after expiry anyway.

## Agent scan (`agent_runs` + `agent_findings` + 3 internal stores, migration 0019)

The behavioral **Agent Scan** subsystem — a per-run challenge/grade flow that probes an agent against the `rubric/AGENT/` pack (AS-NN tests) on a single behavioral axis. One scan = one `agent_runs` row fanning out to N `agent_findings` rows. The 2 schema-backed tables are **generated** (`AgentRun`/`AgentFinding`); the 3 internal stores are **hand-written**.

| Piece | Shape | Role |
|---|---|---|
| `agent_runs` | `id` PK; `status` (native `agent_run_status` enum — created/fetched/submitted/graded/published/aborted); `visibility` (reuses the `visibility` enum) + `share_token` (NULL UNIQUE) + `expires_at` (unlisted-only TTL, `UNLISTED_AGENT_RETENTION_DAYS`); aggregate `repo_tier` (reuses `tier`)/score; `rubric_version`/`engine_version`; timestamps | The agent scan. `GET /agent-scans/{run_id}` is the public projection (NEVER loads `agent_evidence`). |
| `agent_findings` | `id` PK; `agent_run_id` FK → `agent_runs` (`CASCADE`); rule/test id (`AS-NN`); `verdict` (native `agent_test_verdict` enum — vulnerable/not_observed/n_a/error); `severity` (reuses `severity`); framework refs; the leaked-canary **slot** only | Per-test result. **No raw agent output** — hash/refs/leaked-canary-SLOT only (the no-raw-payload trace invariant, `security.md`). |
| `agent_evidence` | per-run; raw submitted evidence + the exact served signed pack bytes; `agent_run_id` FK `CASCADE` | Internal store backing grading + pack-byte archival. Never on the public projection. Hand-written `app/models/agent_evidence.py`. |
| `agent_run_token_spent` | single-use submit-token ledger keyed by token hash; `expires_at` | Mirrors `cli_pow_spent` — single-use one-time-token replay guard. Reaped by **expiry**, NOT cascade. Hand-written `app/models/agent_run_token_spent.py`. |
| `agent_scan_telemetry` | write-only company-level ASN + fingerprint, no raw IP/PII; `agent_run_id` FK **`SET NULL`** | Anonymous aggregate (reader deferred). The FK is SET NULL at the DB layer, but `delete_agent_run_cascade` **fully erases** the run's telemetry rows on every app-level delete path. Hand-written `app/models/agent_scan_telemetry.py`. See `privacy.md` § agent_scan_telemetry. |

- **Internal storage only** for the 3 hand-written stores — NOT part of the generated entity pipeline (no `schemas/*.schema.json`, no Pydantic/Zod/TS DTO, no wire model). All registered in `app/models/__init__.py`.
- **Deletion cascade.** Run deletion goes through `app/agent_scan/persistence.py::delete_agent_run_cascade` (findings → telemetry → evidence → run), which **fully erases** the run's `agent_scan_telemetry` rows on every app-level delete path (unlisted self-delete, expiry sweep, admin delete) — the DB-level `SET NULL` FK is a constraint backstop, not the effective behavior. The `agent_run_token_spent` ledger is **NOT cascaded** — its rows die only by expiry sweep.
- **2 native enum types are NEW in 0019** (`agent_run_status`, `agent_test_verdict`); `tier`/`severity`/`visibility` are reused. A new enum value = update the closed set + a migration.
- **`chk_rate_limits_bucket` gains `agent_scan_submit`** (the agent-scan-submit per-IP cap) — VARCHAR+CHECK, lineage 0001 → 0006 → 0008 → 0016 → 0019.

## Agent directory surface (`agent_runs.vendor_reply`, migration 0020)

The public `/agents` directory + the right-of-reply. One storage
change survives in head (the verify-tier demand-capture store that 0020 also added
was dropped by 0022 — see below):

- **`agent_runs.vendor_reply` (VARCHAR 1000, nullable) + `agent_runs.vendor_reply_at`
  (TIMESTAMPTZ, nullable)** — the capability-token holder's ≤500-char public reply,
  set by `POST /agent-scans/r/{token}/reply` and rendered read-only
  on the report. Added as **`x-postgresql-extra-columns`** on
  `agent-scan-report.schema.json` (DB-only — the SQLAlchemy generator adds the
  columns; they are NOT on the generated wire entity). Projected onto the
  hand-written `AgentScanReportDetail` DTO + `app/agent_scan/report.py`. Stored
  vendor text, NEVER a finding/trace field (`security.md` no-raw-payload invariant
  is unaffected — this is a vendor-authored reply, not artifact payload).

> **Removed (migration 0022).** 0020 also created the internal `agent_verify_waitlist`
> store + the `agent_verify_waitlist` rate-limit bucket, backing the "Request
> independent verification" waitlist tile on the Agent Report. The tile was removed
> full-stack, so **0022 drops the table + index and narrows `chk_rate_limits_bucket`
> back to the pre-0020 set** (the `vendor_reply*` columns are untouched). No
> `agent_verify_waitlist` model, endpoint, or bucket remains.

**`agent_runs.kind_tally` (JSONB, nullable, migration 0021)** — the per-kind
capability inventory (`{skill,hook,mcp,plugin,rules}→count`) that backs the
`/agents` dossier-card capability stack (`CapabilityStack`). Added as
**`x-postgresql-extra-columns`** on `agent-scan-report.schema.json` (DB-only — the
SQLAlchemy generator adds the column; it is NOT on the generated wire entity /
`openapi.json`). `directory.py::_capability_tally` projects it onto the directory
summary's `capability_tally` (coalescing NULL/absent → an all-zero tally → no
icons). **NULL for real scans** until the submit/grade flow captures a component
inventory (or a later pass populates `component_scores`); the local design-fixture
seed populates mockup-faithful varied counts for localhost. Stored count map,
NEVER a finding/trace field (`security.md` no-raw-payload invariant unaffected).

**`agent_runs.component_scan_run_id` (UUID, nullable, FK → `scan_runs(id)` `ON
DELETE SET NULL`, migration 0023)** — links a best-effort, CLI-captured **component
scan** (the `scan --local` upload of the scanned platform's installed capabilities,
visibility-mirroring the agent run) onto the agent run. The Agent Report's
**Component Scores** tab is projected live from that scan_run's per-capability
`scans` (joined to their `catalog_items`) by `app/agent_scan/components.py::
load_component_scores` — each → an `AgentComponentScoreRow{kind,name,path,score,
tier,slug}`. For an unlisted agent run the row deep-links resolve to the unlisted
component scan_run's `/scans/r/<token>` report (its shadow catalog items 404 on the
public catalog); a public run links each row to its real `/items/<slug>`. DB-only
`x-postgresql-extra-columns` on `agent-scan-report.schema.json` (the generated
`AgentRun` model carries the `mapped_column`; NOT on the wire entity / `openapi.json`
— `component_report_url` is a hand-written report-DTO field). NULL on web /
`--print-skill` paths → the tab keeps its honest empty state. `SET NULL` (not
CASCADE): deleting the component scan must NOT delete the behavioral run, only drop
the dangling link. Captured `kind_tally` survives grading (both are set at bootstrap).

The public-only directory queries live in `app/agent_scan/directory.py`
(`list_public_runs` + `aggregate_stats`) — they read `agent_runs` directly (an Agent
Report is its own entity, never a `catalog_items` row) and hard-filter
`visibility='public' AND status IN ('graded','published') AND score IS NOT NULL`.

## When to update this rule

| Change | Updates here |
|---|---|
| New migration / head revision | "Migrations" — bump the current-head note |
| New writer of `scans` rows, or a change to what "latest" means | "Latest-scan columns" + `app/scan/persistence.py::refresh_latest_scan` + `tests/scan/test_refresh_latest_scan.py` |
| `crawler_cursors` alert-cooldown column change | "Migrations" head note + `app/models/crawler_cursor.py` (`last_alerted_at`/`alert_signature`) + `app/ingestion/framework/alerts.py` + `ingestion.md` § Periodic tasks (Alerts) |
| Engine timeout / connect_args change | "Engine statement-timeout" + `app/db/session.py::engine_connect_args` + `app/main.py` handler + the exemptions (`worker.py` `SET LOCAL`, `startup.py` + `tasks_authors.py` dedicated engines) + `environment-config.md` |
| New stored-content table or column | "Stored artifact snapshots" table + `security.md` retention tier |
| Snapshot capture cap / heuristic change | "Stored artifact snapshots" § Contract + `app/scan/persistence.py` |
| Blob-sweep job lands | "Retention + deletion" — replace "swept later" with the job + cadence |
| New visibility / source_kind value or upload store change | "Upload + visibility" — table + storage-split rule + `security.md` retention tier |
| Sweep cadence / lock change | "Expiry sweep" — `app/core/sweeps.py` + `SWEEP_INTERVAL_SECONDS` + `environment-config.md` |
| `ingestion_runs` column / retention / trigger-enum change | "Ingestion runs" + `app/models/ingestion_run.py` + `app/ingestion/tasks.py` + migration |
| Stale-running reaper grace / cadence change | "Ingestion runs" § Stale-running reaper + `app/ingestion/tasks.py` (`mark_stale_ingestion_runs`/`ingestion_run_reaper`) + `app/main.py` boot hook + `INGESTION_STALLED_SECONDS` |
| `delete_run_cascade` order / scope change | "Deletion contract" — re-verify `artifact_blobs` is never touched inline |
| Idempotency cache / `reset_failed_run_for_rerun` change | "Idempotency cache never serves a `failed` run" + `app/scan/persistence.py` + `app/routers/scans.py` (both submit paths) |
| `install_events` column / enum / retention change | "Install events" + `app/models/install_event.py` + `app/routers/installs.py` + migration 0015 + `privacy.md` + `security.md` |
| `scans.install_spec` shape / extraction change | "Migrations" head note + `schemas/scan-report.schema.json` (`installSpec`) + `app/scan/discovery.py::build_install_spec` + `app/scan/report_builder.py` + the CLI `InstallSpec` DTO (`cli/src/api/dto.rs`) + `security.md` (trace invariant) |
| Agent-scan table / enum / cascade / retention change | "Agent scan" + the model under `app/models/` (`agent_evidence.py` / `agent_run_token_spent.py` / `agent_scan_telemetry.py` or the generated `AgentRun`/`AgentFinding`) + migration 0019 + `privacy.md` (telemetry) + `security.md` (no-raw-payload trace) |
| New internal (hand-written) model added | "Models are codegen-driven" — extend the seventeen-store list + `app/models/__init__.py` docstring; confirm it has no wire DTO (else it must be schema-driven/generated) |
| New always-on store (would violate single-store) | `tech-stack.md` first — then here |
