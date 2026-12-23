---
name: ingestion
description: Catalog ingestion rules — YAML-driven adapter framework, outbox invariant, ToS posture, conflict resolution, halt procedure
paths:
  - services/api/app/ingestion/**
  - schemas/ingestion-*.schema.json
  - schemas/merge-candidate.schema.json
  - tools/saferskills-admin/**
  - contributor-docs/sources.md
---

# Ingestion

> **Paths**: `services/api/app/ingestion/**`, `schemas/ingestion-*.schema.json`, `schemas/merge-candidate.schema.json`, `tools/saferskills-admin/**`, `contributor-docs/sources.md`

A Postgres-backed ingestion pipeline. This rule loads only when ingestion files are edited — see `documentation-sync.md` § Rule files for the full rule inventory.

## YAML-driven adapter framework

Every provider is declared in `app/ingestion/config/sources/<name>.yaml`, validated at startup into a `SourceConfig` (fields: `name`, `kind` ∈ `api|scrape|webhook`, `hosts` list, `cadence_cron`, `rate_limit_per_second`, `queue`, `enabled`, `discovery`, `policy`).

Adapters subclass one of three base classes:

| Base class | Use for |
|---|---|
| `RegistryAdapter` | Official-API sources (GitHub, npm, PyPI, MCP Registry) |
| `WebhookAdapter` | GitHub-push webhook dispatch |
| `ScrapingAdapter` | Aggregator feed/sitemap/HTML scraping (implemented; see § Scrape fetch policy) |

Every adapter:
- Registers via `@register_adapter("<name>")` decorator.
- Implements `list_items()` + `normalize()` (and optionally `enrich()`).
- Reads its allowlisted hosts from the YAML `hosts:` list via `base_adapter.py`'s `source_hosts` property — adapters do **not** hardcode their own `name` or a `SOURCE_HOSTS` frozenset. The CI `validate` lane (`scripts/validate-outbound-allowlist.cjs`) derives the allowlist from the union of every YAML `hosts:` list and asserts every host an adapter actually fetches is declared there.

**Adding a provider = one YAML config file (+ one small adapter module, if needed).** `app/ingestion/tasks.py` loops the enabled YAML configs and registers periodic Procrastinate tasks automatically — no manual task registration.

## The YAML directory is the single source of truth (generator-derived)

`scripts/generate-ingestion-sources.cjs` (codegen STEP 0) reads every `config/sources/*.yaml` and emits the closed sets so a provider's identity lives in exactly one place:

- **`app/ingestion/config/generated/source_registry.py`** — `SOURCE_NAMES`, `REGISTRY_IDS`, `SOURCE_HOSTS` (per-source), `ALL_HOSTS` (the SSRF allowlist union). `loader.py` re-exports `SOURCE_NAMES` from here; `validate-outbound-allowlist.cjs` derives its allowlist from the same YAMLs.
- **The two hand-authored schema enum arrays** are rewritten in place (surgical, formatting-preserving): `schemas/ingestion-event.schema.json` → `source.enum` = sorted `SOURCE_NAMES`; `schemas/catalog-item.schema.json` → `…registryId.enum` = sorted(`REGISTRY_IDS` ∪ the fixed non-adapter set `user_submission`/`vendor_verified`/`upload`). These then flow into generated Pydantic/Zod/TS via the normal pipeline. **Never hand-edit those enum arrays** — edit the YAMLs and run `pnpm run generate` (the CI `validate` drift gate enforces this).

The `SourceConfig` carries `registry_id` (defaults to `name`); it equals `name` for every current source.

## Adding a provider

1. **Add the YAML** under `config/sources/<name>.yaml` (`name`, `kind`, `hosts`, `registry_id` (defaults to `name`), `cadence_cron`, `enabled`, `policy`, …). A disabled placeholder is `enabled: false`.
2. **`pnpm run generate`** — flows the new `name`/`registry_id`/`hosts` into `source_registry.py`, both schema enums, the generated Pydantic/Zod/TS, and the self-derived outbound allowlist. No hand edit to `security.md`, the validator, or the loader.
3. **Optional adapter module** under `sources/<name>.py` (`@register_adapter("<name>")`) if the provider needs custom fetch/normalize logic.
4. **DB CHECK migration (only for a brand-new value, NOT for the 14 already-shipped placeholders).** The value-list CHECKs are kept (DB-level closed-enum safety). A new built source needs one small mechanical migration that **hardcodes** the new value (migrations are frozen-in-time — never `import` the live generated set):

   ```python
   # migrations/versions/00NN_add_<name>_source.py
   def upgrade() -> None:
       # ingestion_events.source + crawler_cursors.source (cf. 0011)
       op.drop_constraint("chk_ingestion_events_source", "ingestion_events", type_="check")
       op.create_check_constraint("chk_ingestion_events_source", "ingestion_events",
           "source IN ('github_skills', …, '<name>')")
       op.drop_constraint("chk_crawler_cursors_source", "crawler_cursors", type_="check")
       op.create_check_constraint("chk_crawler_cursors_source", "crawler_cursors",
           "source IN ('github_skills', …, '<name>')")
       # item_sources.registry_id (cf. 0010) — only if registry_id != an existing value
       op.drop_constraint("chk_item_sources_registry_id", "item_sources", type_="check")
       op.create_check_constraint("chk_item_sources_registry_id", "item_sources",
           "registry_id IN ('github_skills', …, '<registry_id>')")
       # the framework expects a cursor row per source
       op.execute("INSERT INTO crawler_cursors (source) VALUES ('<name>')")

   def downgrade() -> None:
       # reverse: recreate the CHECKs without '<name>', delete the cursor row
       ...
   ```

   **The same drop/recreate-with-hardcoded-value-list idiom applies to ANY value-list CHECK, not just source enums.** `ingestion_runs.trigger` is the cautionary case: PR #129 added a fourth trigger value (`reconcile`, written by the overdue-cycle reconciler) but shipped no migration to widen the 0013 `chk_ingestion_runs_trigger` CHECK — so every reconcile run-record INSERT silently violated the CHECK and was swallowed, making the reconciler re-fire daily sources every 15 min. `0025_widen_ingestion_trigger` fixed it by drop/recreating the CHECK with the hardcoded 4-value list. **A new value for any closed-enum column whose CHECK hardcodes the set (source, registry_id, trigger, rate-limit bucket, …) needs a CHECK-widening migration in the same PR.**

## Outbox invariant

**Every adapter fetch writes exactly one `ingestion_events` row in the SAME transaction as the catalog upsert.** This is the non-negotiable invariant: no write to `catalog_items` without a matching `ingestion_events` row, and vice versa.

- `ingestion_events.payload` is a normalized item snapshot (≤64 KiB, bounded per the schema). **It NEVER contains raw metadata-file bytes** — only per-file hashes. This is orthogonal to `artifact_blobs` (which stores bytes deliberately); the outbox payload stores hashes + conflicts + signals only.
- 304 responses produce an outbox row with `http_status=304`, `from_cache=true`, `body_sha256` = the cached body's hash.
- Setting `applied_at = now()` at commit marks the event as applied. `applied_at IS NULL` rows are retry candidates.
- Re-deriving the catalog from `ingestion_events` alone must produce the same state (replayable invariant). Vendor appeals reference `body_sha256` to prove the source content at fetch time.
- **mcp_registry retries each feed page** (`sources/mcp_registry.py::_get_page`, 5 attempts, 2/5/15/30 s backoff) on a 5xx or `httpx.TransportError`. The registry 5xx/times out sporadically and succeeds on retry; one blip on any page of a multi-hour sweep used to abort it, so the `updated_since` watermark never advanced (4 months, Oct 2026). A persisting failure still keeps the per-page checkpoint and skips the success write.
- **`run_cycle` commits in batches** (`registry_adapter._COMMIT_BATCH`, 25 items) rather than once at the end — a full-feed crawl (mcp_registry ~10k items, each doing per-item enrich fetches) is durable + visible incrementally, and a mid-crawl failure keeps the committed prefix. The invariant holds **per item within a batch** (each catalog row + its `ingestion_events` row commit together); batching never splits a pair across commits.

## Procrastinate worker

- **Two deploy postures — same code, one process or two.** Locally + in `docker compose up` the worker runs **in-process** in the `app/main.py` FastAPI lifespan (`INGESTION_WORKER_ENABLED=true`, the default), alongside the expiry sweep + startup hooks. **In deployment** the worker runs as its **own Fly app** (`services/worker/` — a config-only deploy unit running the SAME api image with `python -m app.worker_main`); the API `fly.*.toml [env]` set `INGESTION_WORKER_ENABLED=false`, so the API tier is a lean web process and a worker OOM can't take it (or `/health`) down. The in-process design on one 512 MB box is what produced the staging OOM-loop. `app/worker_main.py` runs the worker-relevant subset of the lifespan (observability → migrations → pool → boot reapers → connector + schema → **orphaned-`doing`-job recovery** (`recover_orphaned_jobs_at_boot` — re-queues abandoned `doing` jobs after checking their owner heartbeat) → supervisor → bounded teardown) and exits non-zero on an unmigrated DB so Fly's `[restart]` retries (no HTTP = no degraded-mode serving). **The API still opens the Procrastinate connector + applies the schema even with the worker disabled** (`app/main.py`) — its own defer paths (webhook dispatch, admin force-cycle, popularity recompute) call `defer_async` and would 500 on a closed connector. The expiry **sweep** (lock `0x5AFE5C12`) stays web-only. Both processes run migrations on boot (idempotent under lock `0x5AFE5C11`). See `services/worker/README.md`.
- **Memory budget (fits the 512 MB worker box).** `worker RSS ≈ ~200 MB baseline + SCAN_MAX_CONCURRENCY × (~40 MB per scan job — the bounded file index `SCAN_MAX_INDEX_TOTAL_BYTES` + decode/parse transients + the 4 MiB blob-insert chunk) + INGESTION_WORKER_CONCURRENCY × (~25-item batch incl. metadata_files)`. Staging runs `SCAN_MAX_CONCURRENCY=1` + `INGESTION_WORKER_CONCURRENCY=1` (≈ 265 MB) with `DB_POOL_SIZE=3`/`DB_MAX_OVERFLOW=4` (`services/worker/fly.staging.toml [env]`). These were sized to spare the old 256 MB unmanaged Fly Postgres, whose saturation flaked the e2e-staging gate; staging now runs on Fly Managed Postgres and keeps them until re-baselined. Production runs `2`/`2` with `DB_POOL_SIZE=5`/`DB_MAX_OVERFLOW=5`. Per-job memory is bounded by: the in-memory file index cap on both fetch paths (§ Durable auto-scan pipeline), decode-/parse-once rule evaluation, the chunked `artifact_blobs` insert, and the per-batch `expunge_all` + `metadata_files` release (`registry_adapter._write_batch`). `app/core/memory.py::rss_mb` logs `memory.rss_mb` at each scan-job + cycle end for headroom tracking.
- **Supervisor restarts the worker on ANY unexpected stop; only cancellation exits** (`worker.py::ingestion_worker_supervisor`). Procrastinate self-stops the worker — `run_worker_async` returns **normally**, it does not raise — when a side task (the DB heartbeat) fails on a transient connection drop (a Postgres machine restart / Fly-proxy connection recycle). Because the worker runs with `install_signal_handlers=False` + `wait=True`, the ONLY intended exit is the lifespan cancelling the task (`CancelledError`); a plain return therefore means an unexpected self-stop and is restarted with backoff. Treating it as a graceful shutdown (the original `return`) let a routine PG blip permanently kill ingestion **and** the bulk-scan queue — and since the reaper / scheduler / `alert_evaluator` are themselves Procrastinate tasks, every safety net died with the worker, invisibly to Fly's HTTP-only health check. Pinned by `tests/test_ingestion/test_worker_shutdown.py::test_supervisor_restarts_on_self_stop`.
- Gated by `INGESTION_WORKER_ENABLED` (default `true`). Set `false` in test contexts that should not fan out external fetches.
- Advisory lock `0x5AFE5C13` (distinct from migration lock `0x5AFE5C11` and sweep lock `0x5AFE5C12`).
- Procrastinate schema applied via `procrastinate_app.schema_manager.apply_schema_async()` at startup — **never a migration**.
- **Per-source cycle serialization.** Every scheduled `ingest_cycle_*` task sets both `queueing_lock` (one waiting job) and `lock` (one running job). A queueing lock alone is released when a job starts and cannot prevent concurrent hourly catch-up cycles from overwriting the same cursor. Admin and reconciler defers inherit the registered task defaults. Locks persist when jobs are deferred: deploys do not retrofit legacy queued/retried rows with NULL locks. Before restoring a paused source during this rollout, drain active legacy cycles and cancel any remaining legacy waiting cycle through the supported queue API. The direct `run_one_cycle` diagnostic bypasses the queue and must only run when that source has no queued or active cycle.
- **A live event loop is not a working worker.** In Dec 2026 the worker did nothing for 8 days in production and 10 in staging, and nobody was paged, because `alert_evaluator` is itself a worker job. Both stalls began as database connections dropped. In staging the listener failed, the worker began its self-stop, and that shutdown hung on a dead connection, so the supervisor never got to restart it. Production went silent right after a dropped connection with its process still alive (cause inferred, not proven). Both database drivers could wait forever on a dead connection; `app/core/dead_connections.py` now bounds both (`database.md` § Engine statement-timeout). Worker logs are in Grafana Cloud Loki: `{app="saferskills-worker"}` / `{app="saferskills-worker-staging"}`. Two guards remain for any other hang. (1) The **stall watchdog** (`worker_main.py::_stall_watchdog_loop`) force-exits the process after `WORKER_STALL_TIMEOUT_S` without progress. Progress (`app/core/worker_progress.py`) is a completed `fetch_job` query, which an idle worker makes every 5 s, or one item handled in `RegistryAdapter.run_cycle`. It must stay a hard exit from a thread: an in-process restart can hang on whatever the worker is stuck on. (2) **`app/services/worker_liveness.py` runs in the API** and pages when Postgres shows no worker activity for `WORKER_IDLE_ALERT_S`. Staging's API scales to zero, so there it only checks while awake. Never move this check into a Procrastinate task.
- **Recovery uses owner liveness, not job age.** Boot and periodic retriers use Procrastinate's supported heartbeat-based stalled-job selection with grace `max(30, WORKER_WATCHDOG_TIMEOUT_S)`, then recheck owner identity and liveness immediately before retry. Ownerless jobs recover immediately; attached owners must have a stale heartbeat, regardless of how long their job has run. This protects a healthy long catch-up without delaying a young abandoned job for four hours. Listing and retry are separate supported API calls, so this is not atomic fencing: an owner can resume after the final check, and a NULL owner assumes the former process has stopped. `INGESTION_STALLED_SECONDS` still bounds stale ingestion-run record reaping, not job recovery. **Two stalled cases are dead-lettered (`finish_job` FAILED), never retried**, because a `doing` row keeps its execution `lock`: (1) a retry that hits the `queueing_lock` `UniqueViolation` — a sibling `todo` will run the same work but can never start while the stalled job holds the shared `lock` (the prod npm/aggregator deadlock, Oct 2026); (2) a job already at `_MAX_RECOVERY_ATTEMPTS` (10) — a poison job that kills the worker every boot. **The end-of-job status write is retried** (`app/ingestion/job_manager.py::ResilientJobManager`, installed as `procrastinate_app.job_manager`): Procrastinate persists a job's outcome with one unretried `finish_job`/`retry_job` query, so a dropped connection left the row `doing` under the *live* worker — invisible to heartbeat recovery, its `lock` blocking the source forever (prod mcp_registry zombie, 15h, Oct 2026). Only connection-level failures (`psycopg.OperationalError` cause, incl. `PoolTimeout`) are retried, over ~2 min (1/2/5/15/30/60 s). That window is not enough on its own: in Dec 2026 a status write was still lost while the worker's heartbeat kept going, so mcp_registry job 503703 stayed `doing` under the live worker for 29h+ (a live `python -m asyncio pstree` showed no task for it). **Ghost-job reaper** (`app/ingestion/ghost_jobs.py`, an asyncio side task started by `ingestion_worker_supervisor`, every 120 s): reads `status='doing' AND worker_id=<this worker>` and compares it with the worker's in-memory running set (`Worker._running_jobs`, reached through `WorkerTrackingApp.current_worker`). A job missing from the running set on two consecutive passes under the same worker id is retried, or failed when a sibling `todo` holds its `queueing_lock` or it has ghosted `MAX_GHOST_RETRIES` (10) times. It is a plain asyncio task, not a Procrastinate job, so saturated worker slots can't starve it. A guard test pins the Procrastinate internals it reads. **Scan scoring runs in `asyncio.to_thread`** (`engine.run_repo_scan*`, the rescan path, the upload path) so a large repo can never starve the event loop into the 900 s worker watchdog (`app/worker_main.py`).
- Retry schedule: escalating 1 min → 5 min → 30 min → 6 h, then dead-letter (`IngestionRetry` strategy). Per-adapter independent. **Cadenced cycles clamp each delay to half the cadence** (`tasks._cycle_retry` → `IngestionRetry(max_delay_seconds=…)`; hourly → 1m/5m/30m/30m): a pending retry waits as `todo` holding the per-source `queueing_lock`, so an unclamped 6h step silently dropped six hourly ticks (the prod npm 6h blackout, Oct 2026). **Applies only to UNEXPECTED errors** (real bugs) that reach the generic `except Exception` in `run_source_cycle` (which keeps `logger.exception` + `raise`). **Expected provider/transport/operational failures** (`httpx.HTTPError`, `OSError`, non-blocked `IngestionError` — rate limit, 5xx, timeout, DNS, robots-disallow, oversize) are handled like the Cloudflare `AdapterBlockedError` branch: ONE clean `logger.warning("ingestion.cycle_failed", reason=…)` (**no stack trace**), a recorded `failed` run + bucketed `emit_ingestion_cycle_failed`, then **return without re-raising** — so neither our logger nor Procrastinate dumps a traceback and no pointless fast-retry storm fires (the periodic cron is the retry cadence). The shared `framework/failure.py::classify_failure` maps the exception to the `reason_enum` (it replaced the private `_classify_cycle_failure` and is reused by the scan path).
- **Retry taxonomy — permanent errors dead-letter immediately.** `IngestionRetry.get_retry_decision` inspects the exception: a deterministic shape-drift / programming error (`KeyError`/`ValueError`/`TypeError`/`AttributeError`/`IndexError`/`pydantic.ValidationError`, via `retry.is_permanent_failure`) returns `None` (dead-letter NOW) — retrying just re-fails 4× with a full-feed refetch + traceback each. The 1m/5m/30m/6h escalation applies only to transient/unknown classes (`httpx.HTTPError`, `OSError`). `classify_failure` reports a permanent class as `reason_enum=permanent`.
- **Per-item isolation in `run_cycle`.** A single poisoned item in a 10k-item crawl (a `ValueError`/`KeyError`/`TypeError`/`AttributeError` from provider shape-drift in normalize/enrich/upsert) becomes ONE clean `ingestion.item_skipped` WARN + a skipped outbox row + `continue` — never a whole-cycle traceback + retry storm. The cycle completes; `counters["items_skipped"]` records the count. (A collect-phase skip is pre-DB; a write-phase skip rolls back just that item's SAVEPOINT.)
- **Two-phase batching — no DB connection pinned across GitHub I/O.** Each `_COMMIT_BATCH` is first PREPARED entirely outside any transaction (`normalize()` + `enrich()`'s multi-fetch network step hold NO pooled connection), then WRITTEN (upsert + outbox per item) in one short transaction and committed. The runner's pause preflight uses a separate session closed before the first provider fetch, so its SELECT cannot leave a transaction idle across slow registry or sitemap requests. Previously a connection was pinned through every item's enrich I/O for a whole batch, starving the shared API pool. The per-item outbox invariant (catalog row + its `ingestion_events` row in one commit) still holds per batch.
- Worker concurrency: `INGESTION_WORKER_CONCURRENCY` (default 4). INVARIANT: must be below `db_pool_size + db_max_overflow` (5 + 10 = 15) so the API keeps headroom — ingestion tasks draw their sessions from the **same** SQLAlchemy pool the public API serves from. **Asserted at startup** (`app/ingestion/worker.py::assert_worker_concurrency_budget`; the API refuses to boot on a bad budget). The shared pool's `DB_POOL_TIMEOUT_S` is the back-pressure lever (saturation → bounded 503, not a hang). See `environment-config.md`.
- **Worker concurrency = `INGESTION_WORKER_CONCURRENCY + SCAN_MAX_CONCURRENCY`** (the single worker drains the ingest queues + the `scan` queue; `worker.py::worker_concurrency`). Scan jobs are separately capped at `SCAN_MAX_CONCURRENCY` by an in-body semaphore.
- The **interactive** SCAN path (`app/queue/scan_runner.py::scan_run_repo`, called from `POST /scans`) is **NOT Procrastinate** — it keeps its on-demand `asyncio.create_task` pattern. Only the **bulk** auto-scan (`tasks_scan.py`) is a Procrastinate job (a deliberate exception — see § Durable auto-scan pipeline + `tech-stack.md`). Do not migrate the interactive path.

## HTTP client

`HttpClientFactory.build(source_config)` returns an HTTPX async client with:

- **Hishel 2.x RFC-9111 cache** (RFC mode opted into via `AsyncCacheTransport(rfc=CacheOptions(shared=True, allow_stale=True))` — 2.x defaults to a non-RFC cache) backed by `AsyncSqliteStorage` at `HISHEL_DB_PATH` (Fly volume mount). size cap `HISHEL_MAX_SIZE_BYTES` (default 500 MiB, passed as the storage `max_size`). TTLs: `HISHEL_GITHUB_TTL_SECONDS` (default 24h) for `api.github.com` / `raw.githubusercontent.com`; `HISHEL_AGGREGATOR_TTL_SECONDS` (default 1h) for scraped hosts. **304 revalidations are free vs the GitHub rate limit.**
  - **One shared storage instance per cache-file path** (`http_client._SHARED_STORAGE`, keyed by `HISHEL_DB_PATH`), NOT one per `build()`. A fresh `AsyncSqliteStorage` per cycle opened a new SQLite connection each time, so concurrent ingest/scan fetches (each with their own per-instance write-lock) collided on the one cache file → `sqlite3.OperationalError: database is locked` flooding the worker (eviction `_batch_cleanup` never completed). One instance = one connection + one write-lock, so Hishel's own write serialisation actually applies. **The shared storage lives for the process**: the factory's `_SharedStorageCacheTransport` overrides Hishel's `aclose()` (which also closes its storage) to tear down only the network transport — otherwise every finishing cycle's `async with client:` closed the SQLite connection under all concurrent cycles (`Cannot operate on a closed database`, Oct 2026). **Per-adapter TTL therefore travels as a per-request Hishel `caching` httpx extension override** (`_hishel_ttl_hook` sets `{"ttl": ...}`, merged over the transport config and persisted per cache entry), so sharing the store keeps the github-24h vs aggregator-1h retention without a junk wire header. `default_ttl` on the shared instance is only the (github) fallback.
- **SSRF allowlist transport** — same denylist as `security.md` § Public-input handling #2.
- **GitHub App token injection** — JWT (RS256, signed with `GITHUB_APP_PRIVATE_KEY`) exchanged for a 1h installation token; middleware auto-rotates before expiry.
- **Per-source rate limit** via `asyncio.Semaphore` + token bucket.
- **User-Agent**: `SaferSkillsBot/1.0 (+https://saferskills.ai/bot)`.
- **From**: `bot@saferskills.ai`.
- Timeouts: 30s connect, 60s read.

## Scrape fetch policy (lean — no headless browser)

`ScrapingAdapter` (`framework/scraping_adapter.py`) inherits the generic
`RegistryAdapter.run_cycle`; scrape adapters override only `list_items` / `normalize`
/ `enrich` — **never re-implement `run_cycle`**. It adds the scrape fetch primitives:

- **Discovery precedence: feed → sitemap → HTML.** `_fetch_feed` (JSON) and
  `_fetch_sitemap_urls` (XML `<loc>`, parsed XXE-safe via **`defusedxml`**) go through
  the **inherited HTTPX client** (SSRF allowlist transport + Hishel RFC-9111 cache).
  `_fetch_html` is the tier-1 fallback via **curl_cffi** (`AsyncSession(impersonate=
  "chrome131")`). `RawItem.payload_hint` records `discovery_path` ∈ {feed,sitemap,html}
  (+ optional `source_rank`); both flow to the outbox payload.
- **SSRF for non-HTTPX clients (hard rule).** curl_cffi bypasses the HTTPX
  `_SSRFTransport`, so `_fetch_html` calls `framework/allowlist.assert_host_allowed(url,
  self.source_hosts)` **before every request** — the single source of truth extracted
  from `_SSRFTransport` (`http_client.py` now delegates to it). **Any new non-HTTPX
  outbound client MUST call `assert_host_allowed` itself; the transport guard does not
  cover it.** Plus per-source `scraping_rate_limit.acquire_scrape_slot` (curl_cffi
  bypasses the HTTPX rate-limit hook too) + `robots.is_allowed`.
- **No Playwright tier.** A Cloudflare interstitial (`is_cloudflare_challenge`:
  `cf-mitigated` header, or a 403/503 from Cloudflare with a challenge body marker, or
  the `challenge-platform`+`cf-chl` script signature) raises `AdapterBlockedError`. The
  cycle wrapper (`tasks.run_source_cycle`) catches it, flips the source to
  `status='blocked'` (`_mark_source_blocked`), records the failed run, emits
  `ingestion_cycle_failed` `reason=cf_challenge`, and **returns without re-raising** (no
  retry storm — `is_source_paused` then no-ops future ticks). A blocked Cloudflare
  source is documented in `contributor-docs/sources.md`, not force-cracked.
- **Shared GitHub enrich.** Scrape adapters call `framework/github_enrich.enrich_repo_facts`
  (+ `parse_github_coords`) from `enrich()` — the `api.github.com` repo-facts +
  `raw.githubusercontent.com` manifest fetch factored out of `mcp_registry.enrich`. A
  feed without GitHub coordinates is a no-op (the item stays low-tier in the
  fuzzy queue). **Each scrape YAML must declare `api.github.com` +
  `raw.githubusercontent.com` in `hosts:`** so the SSRF allowlist + GitHub-App-token
  hook cover the enrich fetch.
- **`kind: scrape` schedules automatically.** `tasks.py` registers a periodic task for
  every `enabled` source whose `kind ∈ {api, scrape}` has a `cadence_cron` (webhook
  sources are dispatched, not cronned). No per-adapter task wiring.
- **Feed adapters:** `smithery` (feed `registry.smithery.ai/servers`,
  `page`/`pageSize`) + `glama` (feed `glama.ai/api/mcp/v1/servers`, Relay `first`/`after`
  cursor). Glama records carry `repository.url` → real tiers; Smithery exposes GitHub
  only via the OSS subset's `homepage`.
- **HTML scrapers — one shared `SitemapHtmlAdapter`** (`framework/sitemap_scraper.py`).
  The 7 sites (`mcp_so`, `pulsemcp`, `clawhub`, `skillsmp`, `skills_sh`, `claudeskills_info`,
  `skillhub_club`) share one shape: a sitemap (often a sitemap-**index**) enumerates
  item-detail URLs; each item page is server-rendered with `og:` meta + a GitHub link.
  The base fetches the sitemap via **curl_cffi** (most hosts are Cloudflare-proxied and
  reject plain HTTPX), recurses one level into child sitemaps matching `item_sitemap_substr`,
  filters item URLs by `item_url_regex`, caps at `max_items`, then per item extracts: the
  GitHub repo (first `github.com/<org>/<repo>` not in the global + per-site
  `github_denylist`), the name (`og:title` stripped of `name_strip`, branding split off;
  or the URL slug at `name_slug_index` when `name_from: slug`), and the description
  (`og:description`). **Every per-site difference lives in the YAML `discovery` block**, so
  each adapter module is a one-line `@register_adapter` subclass. Repo-less items still
  index (fuzzy queue); an unreachable host (clawhub's dead DNS) yields zero items + a log,
  never a crash; a genuine CF challenge raises `AdapterBlockedError` → `status='blocked'`.

> **Deps:** `curl_cffi` (browser-impersonating tier-1 fetch), `trafilatura`
> (`extract_main_content`), `beautifulsoup4` + `lxml` (DOM parsing), `defusedxml`
> (XXE-safe sitemap parse). **No Playwright / Chromium.** lxml is pinned `>=6.0.1` (the
> first release with cp314 wheels; the earlier `~=5.3` predates Python 3.14).

> **No seed migration needed for the 9 aggregator sources.** Migration `0011` already
> seeded one `crawler_cursors` row per source for all 14 (including the aggregators) and
> its CHECK constraints already include every aggregator value — so enabling an aggregator
> adapter is YAML + adapter only, no DB migration (the "add a brand-new value" migration
> in § Adding a provider applies only to a source name not already in the enum).

## Schema-drift recovery (Windows codegen)

`pnpm run generate` now emits **LF on every platform** — the three Python-backed
generators force it at the source: `generate_sqlalchemy_models.py` writes with
`newline="\n"`, `generate_pydantic_models.py` LF-normalizes each
`datamodel-code-generator` output file (the external tool writes CRLF on Windows),
and `generate-openapi.cjs` strips CRLF from the captured Python stdout. So a local
Windows regen is byte-identical to CI and no longer produces phantom whole-file
diffs. (Root cause: Python's text-mode write translates `\n`→`\r\n` on Windows; the
Node-only generators were always LF. `.gitattributes` `* text=auto eol=lf` is the
belt — generators forcing LF is the braces.) If a stray CRLF ever reappears,
`git diff --ignore-all-space` still distinguishes EOL noise from real drift. A scrape
YAML change flows into `source_registry.py::ALL_HOSTS` (the self-derived outbound
allowlist) — that **is** a real diff and must be committed. **Inline `# comment` on a
YAML `hosts:` list entry breaks `validate-outbound-allowlist.cjs`** (its naive line
parser captures the comment into the host string) — put host-list comments on their
own lines.

## Enrichment + quality tiering

`run_cycle` calls `adapter.enrich(client, normalized)` between `normalize()` and the merge — the hook that populates `metadata_files` (manifest/README) + repo signals (stars, a `size`-based commit-count proxy, default branch, license) the quality classifier needs. **An adapter whose listing feed carries no repo signals MUST implement `enrich()`**, or every item classifies `quality_tier='empty'` (`classify_quality_tier`: no README + no manifest + commit_count 0 → `empty`) and the default catalog gate (`quality_tier IN ('high','medium')`, the `list_items` soft gate) hides the whole source while the facet/header counts still count it.

- `github_topics` enriches from `raw.githubusercontent.com`; `mcp_registry` enriches from **both** `api.github.com` (repo facts) **and** `raw.githubusercontent.com` (mcp.json/server.json/README) — its YAML `hosts:` declares all three so the per-adapter SSRF allowlist + the GitHub-App-token hook (`http_client.py`, keyed on `api.github.com` in the host set) cover the fetch. Adding the hosts to the YAML + `pnpm run generate` is the only wiring needed (self-derived allowlist).
- **Re-tier on update**: `merger._apply_update` recomputes `quality_tier` from a re-crawled item **only** when it carries enrichment signals (`_has_enrichment_signals`: any `metadata_files`, `stars is not None`, or a `commit_count` proxy). This heals rows ingested before the source learned to enrich — but a cursor-based feed (mcp_registry) only re-yields a server on a **cursor reset**, so backfilling already-ingested rows requires resetting `crawler_cursors.updated_since` (e.g. to epoch) to force a full re-crawl. A signal-less aggregator update never downgrades a tiered row.

## Conflict resolution

**GitHub always wins.** When sources disagree on author / description / license / etc., GitHub repo data (`SKILL.md`, `mcp.json`, `package.json`, `pyproject.toml`) is the source of truth. Other sources fill blanks but never override an existing GitHub-sourced value. Every disagreement is logged in `ingestion_events.payload.conflicts` with both values, the chosen value, and the reason.

## Dedup and fuzzy queue

- The adapter **fetches** at repo granularity; the scan engine fans out per capability; the **upsert/auto-merge key is the capability slug** (see `naming-conventions.md` § Catalog slugs).
- Name-similarity matching runs ONLY for capabilities WITHOUT a resolved GitHub identity.
- The trigram prefilter uses `display_name % :name` with transaction-local `pg_trgm.similarity_threshold = 0.6` so PostgreSQL can use the existing GIN index; the strict `similarity() > 0.6` filter preserves the boundary, then candidates are ranked by similarity and limited to the nearest 20.
- Threshold for `merge_candidates` queue admission: RapidFuzz `token_set_ratio ≥ 85` OR Jaro-Winkler ≥ 0.90.
- Below threshold → ignored. Above threshold → `merge_candidates` row (`status=pending`). Founder resolves via `saferskills-admin merge-candidates list / approve / reject`.

## Agent-compatibility classifier

Deterministic (no LLM) heuristic writes the **existing** `catalog_items.agent_compatibility` JSONB column. The stored enum values are the hyphenated 8-agent set:

```
claude-code | cursor | codex | copilot | windsurf | cline | gemini | openclaw
```

Rules (in priority order):
1. `anthropics/skills/*` OR `SKILL.md` at root → `claude-code`.
2. `mcp.json` `transport: stdio` → all 8 agents (universal MCP).
3. `mcp.json` `transport: streamable-http` or `sse` → `claude-code` + subset.
4. `.cursorrules` → `cursor`; `.windsurfrules` → `windsurf`; `.claude/hooks/` → `claude-code`.
5. Package name matches `mcp-server-*`, transport unspecified → all 8.
6. No signals → `claude-code` default (skill kind) or all 8 (mcp_server kind).

Classifier version stored on item for re-runnability: `uv run saferskills-admin catalog re-classify <slug>`.

## Content hash

Content hash = JCS/RFC-8785 canonical SHA-256 of the artifact manifest + top-level file list + bytes. Stored on `catalog_items.content_hash_sha256`. Recomputed on every adapter cycle; hash change in a top-500 item triggers immediate Deep re-scan + Slack alert.

## ToS-respect mandates

All adapters MUST follow these rules regardless of source kind:

1. **robots.txt**: check via Protego (`framework/robots.is_allowed`; cached 24h) before any scrape fetch. If `Disallow`, the fetch raises `RobotsTxtDisallow` and the item is skipped + logged. Enforced by `ScrapingAdapter._fetch_html` (see § Scrape fetch policy).
2. **User-Agent + From**: declare on every request (see HTTP client above). Non-negotiable.
3. **Description length**: ≤ 280 characters, paraphrased. Never reproduce a full README or manifest body in the outbox payload or catalog row.
4. **Credit + backlink**: every catalog item sourced from an aggregator carries a `sources[].registryUrl` pointing back to the source listing.
5. **Rate limit**: default 1 req / 10s per source. Configurable in YAML `rate_limit_per_second`. Never exceed the declared limit, even if the remote allows it.

## Outbound allowlist coupling

The outbound allowlist is **self-derived from the YAML `hosts:` lists** — there is no hand-maintained host set in `security.md` or in `validate-outbound-allowlist.cjs`. A new source declares its hosts in its YAML; `pnpm run generate` flows them into `source_registry.ALL_HOSTS`, and the validator builds the allowlist from the same YAMLs. The `validate` CI lane's real guard is the **Python-fetch check**: it greps adapter `.py` files for outbound hosts and fails if any host is fetched but declared in no YAML `hosts:` list. **Never fetch a host in an adapter that isn't in its provider's YAML `hosts:` list.**

## Halt-source procedure

When an aggregator contacts us to request a stop, or when a source becomes unavailable:

1. Founder runs the admin CLI: `uv run saferskills-admin sources pause <source> --reason "<reason>" --contact <email>`.
2. The `crawler_cursors.status` column for that adapter flips to `paused` / `blocked` / `disabled` within 60s.
3. The cycle task no-ops on next tick (checks status before fetching).
4. `contributor-docs/sources.md` is updated to reflect the change.
5. `/sources` page reflects the new status.

The `disabled` state is permanent until manually re-enabled. `paused` is temporary (operator pause). `blocked` indicates a persistent technical block (e.g. Cloudflare tier-3 failure + no response from operator).

## Periodic tasks (popularity / auto-scan / archive / authors / retention / alerts)

All run in the in-process Procrastinate worker under advisory lock `0x5AFE5C13`, registered via `import_paths` in `app/ingestion/__init__.py`. Each delegates to a testable session-taking inner function (`recompute_all`, `run_reconcile`, `run_archive_check`, `sweep_access_log`, `evaluate_alerts`) so the task wrapper is just `AsyncSessionLocal()` + the call. **Every catalog/scan query hard-filters `source_kind='github' AND visibility='public'`** — uploads + unlisted shadow rows are never ranked, auto-scanned, or archived.

- **Popularity (`popularity_recompute`, nightly 02:00 + on-add `recompute_one_item`)** — the weighted-blend formula lives in `app/ingestion/popularity.py`; weights are version-locked in the `popularity_formulas` table (`active=true` row, seeded `popularity_v1`). Writes `popularity_score` (the [0,1] score scaled to the 0-100 int column), `popularity_breakdown` (per-term jsonb), and `popularity_rank_tier` (`top500`/`top5k`/`long_tail`, rank-based — **distinct** from the pre-existing `popularity_tier` scan-tier). On-add is best-effort (a defer failure never breaks the merge — the nightly run is the guarantee).
- **Auto-scan — see § Durable auto-scan pipeline below.** (Replaces the popularity-gated `auto_scan_trigger_deep`/`_lite` triggers, which on a fresh DB never ran.)
- **Archive (`archive_check`, daily 03:00)** — flips `availability` on the 404 timeline: 3-6 consecutive 404s → `unavailable`; 7+ → `archived` (+`archived=true`); back to 0 → recover to `available`. The `consecutive404_count` is advanced inside the MergeEngine (a repo-level 404 fans across every capability row sharing the `github_url`); this task only reads it. Emits `catalog_item_archived` per archived row.
- **Authors (`author_summary_refresh`, nightly 04:30)** — `REFRESH MATERIALIZED VIEW CONCURRENTLY author_summary` (needs the autocommit connection, not a transaction).
- **Retention (`access_log_retention`, daily 04:00)** — DELETEs `access_log` rows older than 30 days (privacy.md § Retention). IPs are already /24-//48-redacted at write time, so this is a row sweep, not a redaction pass.
- **Job retention (`procrastinate_job_retention`, daily 04:45)** — deletes `succeeded` Procrastinate jobs with no event in the last 7 days, 5k at a time with a pause between commits. `failed` jobs stay, because `/admin/sources` reads them as dead letters. `procrastinate_events` rows go by FK cascade. Batched rather than `job_manager.delete_old_jobs`, whose single statement sorts the full jobs x events join.
- **Latest-scan backfill (`latest_scan_backfill`, hourly at :20)** — fills `catalog_items.latest_scan_*` for rows that have none, walking the primary key 5k at a time and committing per batch (`app/ingestion/tasks_latest_scan.py`). It stays scheduled as a safety net, since rows with nothing to fill aren't written. See `database.md` § Latest-scan columns; the module docstring has the query that confirms it has finished.
- **Alerts (`alert_evaluator`, every 15 min)** — per-source health from the `ingestion_events` outbox + `crawler_cursors.last_successful_cycle_at`, data-driven over the 14 YAML sources. **Warn** (failure_rate > 5% / 1h) → PostHog `ingestion_cycle_failed`. **Page** (>25% / 1h OR >10% / 24h OR no successful cycle in 2× the YAML `cadence_cron`) → Slack `SLACK_ALERTS_WEBHOOK_URL`. A failure is any `http_status` not in {200, 304, 0}. The rug-pull/hash-change alert is not yet implemented.
  - **Platform label.** The page message is prefixed with `settings.env` (`[staging]` / `[production]`) since both envs post to the same channel — the `slack_invite_health` broken-invite page shares the prefix. Only the page POST changes; `alerts_page` still counts conditions met (dashboard semantics unchanged).
  - **Per-source cooldown (durable).** `alert_evaluator` is level-triggered + stateless, so a sustained condition would re-post every 15-min tick (the `#saferskills-alerts` npm-spam incident). A stable **signature** (`"|".join` of the active page reasons `silent`/`fr_1h`/`fr_24h`) plus the last-page timestamp live on the per-source `crawler_cursors.{alert_signature,last_alerted_at}` row (migration 0026 — durable so a worker restart doesn't reset the throttle and resume the spam). The Slack POST is **suppressed** when `INGESTION_ALERT_COOLDOWN_S > 0` and the same signature paged within the window; it re-pages once the window elapses or the signature changes. **Recovery** (no page condition) clears both columns to re-arm — there is **no** "✅ resolved" note (by decision). The cooldown only gates the POST; a `crawler_cursors` write commits once per tick iff any cooldown row changed. The former residual cause — a transient blip's 6h `IngestionRetry` step holding the `queueing_lock` and keeping an hourly source quiet → `silent_too_long` — is fixed by the cadence clamp (§ Procrastinate worker, Retry schedule).

## Durable auto-scan pipeline

**Every indexed public-github capability is automatically + durably scanned.** Indexing leads to scanning — the catalog is never a wall of unscored rows. Lives in `app/ingestion/tasks_scan.py`; all three pieces run in the in-process Procrastinate worker. This is a **deliberate exception** to the on-demand scan pattern: bulk scan is queue-shaped (durable Procrastinate jobs); the interactive `POST /scans` path stays `asyncio.create_task` (latency-sensitive, SSE). See `tech-stack.md`.

| Piece | What it does |
|---|---|
| `scan_capability_repo` (queue `scan`, `retry=3`, per-defer `queueing_lock`/`lock` = `scan:<github_url>`) | The durable per-repo scan **job**. Conditionally resolves the repo ref (`app/scan/fetch.py::resolve_ref` sends `If-None-Match`/`If-Modified-Since` from `repo_fetch_state` — a 304 is free), then: **unchanged ref + current rubric+engine** → skip (bump `last_checked_at`); **rubric/engine bump only (content same)** → re-evaluate from STORED `artifact_blobs` (no GitHub re-crawl, `source='rescan_rules'`); **content changed / never scanned** → full fetch + scan (`source='ingestion'`). **Size-gated hybrid fetch:** a repo whose reported `size` exceeds `SCAN_LARGE_REPO_SIZE_KB` (~20 MiB) skips the 25 MiB-capped tarball and uses `engine.run_repo_scan_via_trees` (Git Trees API — 1 REST call pinned to HEAD SHA — + per-blob `raw.githubusercontent.com` fetch of every file ≤5 MiB, fan-out bounded by `SCAN_TREES_FETCH_CONCURRENCY`); a smaller repo uses `engine.run_repo_scan` (tarball). **The in-memory file index is bounded on BOTH paths** by `SCAN_MAX_INDEX_FILES` / `SCAN_MAX_INDEX_TOTAL_BYTES` (the shared `fetch.IndexBudget`), applied in **sorted-path order**, so the kept fileset is identical regardless of fetch path — the 25 MiB tarball cap is compressed-stream-only, so the tarball/walk path previously loaded the WHOLE uncompressed repo into RAM (the OOM driver); over-budget files are skipped + reported. Because `size` is approximate, a tarball that blows the cap raises `TarballTooLargeError` (a `FetchError` subclass) and `_full_scan` retries once via the trees path before marking the run failed; a truncated tree / deleted repo / invalid ref stays a plain `FetchError` → run `failed` + recency stamped. Both paths converge on `_score_file_index` → `persist_completed_scan_run` with the identical fileset, so scores/snapshot/`.zip`/`content_hash_sha256` are byte-identical regardless of fetch path. Persists + stamps `last_scanned_at`/`scanned_*_version` on every public-github cap of the repo. Idempotent on `(github_url, ref_sha, rubric_version)`. Bounded by `SCAN_MAX_CONCURRENCY` (in-body semaphore). Pure decision helper: `decide_scan_action`. |
| `auto_scan_reconcile` (periodic, every 10 min, `queueing_lock` + execution `lock` — ticks never overlap; three overlapping ticks each held a worker slot in Dec 2026) | The coverage + versioned-re-eval + freshness **drainer**. Selects public-github not-archived repos with a resolved `github_url` (`github_url IS NOT NULL`) — **ANY quality tier** (the `quality_tier IN ('high','medium')` gate was removed so every indexed, repo-resolved capability is scanned, matching the merger's tier-less on-add scan hook; only repo-less rows — uploads / unresolved registry listings — stay excluded since there is nothing to fetch) — that are `last_scanned_at IS NULL` (coverage) OR `scanned_rubric_version`/`scanned_engine_version` ≠ current (rule/engine bump) OR `last_checked_at < now() - SCAN_FRESHNESS_DAYS` (freshness), **popularity-first**, deduped per repo URL, bounded by `SCAN_RECONCILE_BATCH`, and `defer_scan_job`s each (the `queueing_lock` dedups against in-flight jobs). **Back-pressure:** before selecting, `run_reconcile` reads the `scan`-queue backlog (`scan_backlog_count` — a cheap `count(*)` of `todo` `scan` jobs in `procrastinate_jobs`, guarded by `to_regclass`) and SKIPS the entire tick when it is at/above `SCAN_RECONCILE_MAX_BACKLOG` (default 500; staging 200) — never deepening the queue or the shared-PG pressure on a worker already behind; the 10-min cadence re-checks next tick. Testable inner: `run_reconcile` (the `backlog` counter is injected so tests simulate queue depth without the procrastinate schema). Gated off by `SCAN_AUTOSCAN_ENABLED=false`. |
| `recover_orphaned_jobs_at_boot` (worker boot, `tasks_scan.py`) | Called after the connector opens and before the supervisor. Uses the shared heartbeat-based recovery helper across all queues; only ownerless jobs or jobs whose owner is stale beyond the watchdog grace are retried. A live peer remains protected during overlapping deployments. |
| `scan_stalled_retrier` (periodic, every 15 min) | Recovers abandoned `scan` jobs using owner heartbeat and a fresh ownership check; a long-running job with a fresh owner is never retried merely because of its age. |
| `ingestion_stalled_retrier` (periodic, every 15 min) | The same owner-liveness recovery for ingest and periodic queues, so abandoned jobs do not retain execution locks indefinitely. Shares the watchdog grace and recovery boundary described above. |
| `ingestion_run_reaper` (periodic, every 15 min; `app/ingestion/tasks.py`) | Reaps orphaned `ingestion_runs` **records** a reload left in `status='running'` (a restart between `record_run_started`/`record_run_finished`) — `mark_stale_ingestion_runs` flips every `running` row older than `INGESTION_STALLED_SECONDS` to `failed`/`StaleRunReaped`. **Distinct from `ingestion_stalled_retrier`**: that re-queues a stalled *job*; this reaps a *run-record* (which has no job to retry). Also runs at boot (`app/main.py`, after `recover_stale_scans`). Without it the eagle-eye view shows phantom `stuck`/inflated-`running`. See `database.md` § Ingestion runs. |
| `ingestion_overdue_reconciler` (periodic, every 15 min; `app/ingestion/tasks.py`) | The **missed-cron safety net** — the ingestion mirror of `auto_scan_reconcile`. Procrastinate's periodic deferrer only backfills a *recent* tick on worker boot, so a daily-cron source (`github_topics`, `pypi`, every aggregator) whose `0 1 * * *`-style tick fired hours before a **frequently-restarting** worker last booted is **never deferred** — the hourly sources (`mcp_registry`/`npm`) stay healthy while the daily ones silently never run (the staging "skills frozen / github_topics dead 8 days" bug). `reconcile_overdue_sources` re-defers any enabled `api`/`scrape` source whose latest cron tick has not been attempted — "last attempt" = `max(ingestion_runs.started_at)`, written at cycle START for **every** attempt (`record_run_started`, success **or** fail), so a consistently-failing source is re-fired once per scheduled tick, never every 15 min. The `defer_source_cycle` pre-check skips queued or running cycles; the per-source queueing lock bounds waiting jobs and the execution lock serializes running cycles, including periodic cron races; paused/blocked/disabled sources are skipped (`is_source_paused`). `reconcile_overdue_sources` is the testable injected-deferrer entry point. |

- **Merger on-ingest hook** (`framework/merger.py::_defer_on_add_scan`) — best-effort `defer_scan_job` on a **new** item (after `_insert_new`) and on a **content-hash change** (the `content_hash_sha256 != raw_hash` branch in `_apply_update`), so a fresh arrival / drift scans promptly without waiting for the next drainer tick. The `queueing_lock` means the hook + the drainer can't double-enqueue. Fuzzy / no-coordinate rows never reach this branch. A defer failure never breaks the upsert (the drainer is the steady-state net).
- **Lock pre-check is index-backed.** `defer_scan_job`, `tasks.defer_source_cycle` and the admin force-cycle ask `ResilientJobManager.lock_busy_async(lock)` (via `app.ingestion.resilient_job_manager()`) whether a job already holds the lock, before deferring. It queries the two Procrastinate partial unique indexes (`queueing_lock` for `todo`, `lock` for `doing`). Never use `list_jobs_async(queueing_lock=…)` for this: it has no status predicate, so neither index applies and every call scans the whole jobs table — once per repo during a reconcile tick and once per new item during a crawl.
- **Unified GitHub auth** — scan fetch (`app/scan/fetch.py`) shares the ingestion identity: `_auth_headers` prefers `GITHUB_TOKEN`, else the GitHub App installation token (`app/core/github_app_token.py`, the same provider the adapters use), else anonymous. One identity, one 5,000 req/h budget.
- **Feed exclusion** — `GET /api/v1/scans` excludes `source IN ('ingestion','rescan_rules')` (the bulk firehose); the feed is submissions + drift/appeal. Item scores still surface on `/items` + item pages.

## Admin endpoints + CLI

`POST/GET /api/v1/admin/*` (`app/routers/admin.py`) are gated by the `X-Admin-Key` header (`SAFERSKILLS_ADMIN_KEY`; **fails closed** — every endpoint 403s when the secret is unset, **except** local development where `ENV=development` with no key configured is exempt and audits as the `local-dev` fingerprint; staging/production always set `ENV` so the exemption never applies on a deploy). Every mutation writes one `admin_audit_log` row (`security.md` § Audit Trail). Surface: `sources` (list / runs / pause / unpause / force-cycle), `merge-candidates` (list / decide), `catalog` (re-classify / inspect-events / archive / un-archive), `popularity` (recompute-now / top-n). **`force-cycle` is lock-aware** (mirrors `tasks_scan.defer_scan_job`): it pre-checks the per-source `queueing_lock` and returns **409** `"a cycle is already queued or running"` when a cycle is already `todo`/`doing` (catching `AlreadyEnqueued` as the race backstop) — an honest "busy", NOT the old broad-except "not schedulable" mislabel; a webhook/disabled source (no registered `ingest_cycle_*` task → `TaskNotFound`) returns **400** `"… has no periodic cycle (webhook or disabled source)"`; any other error is a real **500** (not swallowed). The TUI's force-cycle-ALL (`c`) tallies a 409 as **acknowledged-with-note** (the source is cycling, not failed), so an already-running source is never counted as a failure. `re-classify` re-runs the deterministic classifier on stored signals (no network re-fetch — `metadata_files` are reconstructed from the stored `kind_signals` so file-derived kind/agent classifications are preserved).

### Eagle-eye health view (ingestion observability)

`GET /admin/sources` is the **eagle-eye pipeline snapshot** — additive over the original list (every prior field name preserved): a top-level `generated_at` + `summary` (overall `healthy`/`degraded`/`critical` rollup, `by_status` counts, `critical_count`/`warn_count`) + deduped `critical[]` (one highest-severity signal per source), and per provider the nested `live` / `last_run` / `schedule` / `health` objects. Built from cheap reads only — `crawler_cursors` (status/streak/last-success), `ingestion_runs` (last run + rolling 1h/24h failure windows + oldest running row), and `procrastinate_jobs` (live `doing` → `live.running`, exhausted `failed` → `dead_letter`, pending `scheduled_at` → `schedule.next_retry_at`) — fed through the **pure** state machine in `app/ingestion/framework/health.py` (8 states `disabled/blocked/paused/running/never_run/failing/overdue/healthy`; critical reason-codes `blocked/dead_letter/stuck/stale/failure_rate/consecutive_failures`, warn `paused/overdue/failure_rate_warn`). It imports the failure-rate thresholds + `cadence_seconds` from `framework/alerts.py` so the dashboard and the 15-min pager agree. `procrastinate_jobs` is guarded by `to_regclass` (absent on a fresh DB / under the test transport).

`GET /admin/sources/{source}/runs` is the keyset-paginated (`limit` ≤200, `before` on `started_at`) `ingestion_runs` drill-down (`{"data":[…], "next_before":…}`, 404 on unknown source). Both are reads → no `admin_audit_log` write.

The operator CLI is the **separate** `tools/saferskills-admin/` uv package (a thin Typer client over these endpoints — no DB access; mirrors `tools/data-seed/` but mutates production). Dangerous verbs (`merge-candidates approve/reject`, `catalog archive/un-archive`, `sources disable`, `popularity recompute-now`) require `--yes` or `SAFERSKILLS_ADMIN_CONFIRM=yes-i-mean-it` (`shared/safety.py`). The `sources` group adds **`sources dashboard`** (a `textual` TUI over the eagle-eye snapshot — navigable 14-source overview → per-source drill-down → force-cycle/pause/unpause via a confirm modal, 5s auto-refresh; the overview's `c` key force-cycles **all** sources at once, reporting the acknowledged/failed tally) + **`sources runs <source>`** (scriptable history); `sources list`/`status` project a flat column subset from the enriched payload.

## When to update this rule

| Change | Updates here |
|---|---|
| New adapter added | "Adding a provider" — confirm YAML + `pnpm run generate` (security.md/allowlist/loader are auto-derived); CHECK migration only for a brand-new value |
| Scrape fetch policy / tier / Cloudflare handling change | "Scrape fetch policy" + `framework/scraping_adapter.py` + `tasks.run_source_cycle` blocked path + `contributor-docs/sources.md` |
| New non-HTTPX outbound client | "Scrape fetch policy" § SSRF — it MUST call `allowlist.assert_host_allowed` itself |
| Provider-registry generator change | "The YAML directory is the single source of truth" + `scripts/generate-ingestion-sources.cjs` + `schema-driven-development.md` pipeline table |
| Outbox payload shape change | "Outbox invariant" — re-verify no raw bytes in payload |
| Procrastinate version or retry schedule change | "Procrastinate worker" |
| HTTP client TTL / size cap change | "HTTP client" + `environment-config.md` + `app/core/config.py` |
| Conflict resolution rule change | "Conflict resolution" — needs a documented exception |
| Classifier enum or heuristic change | "Agent-compatibility classifier" + `naming-conventions.md` if the agent enum changes |
| New ToS-respect mandate | "ToS-respect mandates" + adapter review checklist in PR template |
| Halt procedure change | "Halt procedure" + admin CLI docs |
| New source added to allowlist | "Outbound allowlist coupling" — add the YAML `hosts:` + `pnpm run generate` (self-derived; no `security.md`/validator hand edit) |
| Popularity formula / weights change | "Periodic tasks" — bump `popularity_formulas` (new `active` row + migration) + `app/ingestion/popularity.py` |
| Auto-scan pipeline change (drainer / scan job / change-gate / merger hook) | "Durable auto-scan pipeline" — `app/ingestion/tasks_scan.py` + the `last_scanned_at`/`scanned_*_version` columns + `repo_fetch_state` (`database.md`) + the `SCAN_*` vars (`environment-config.md`) |
| Archive timeline / alert-tier threshold change | "Periodic tasks" — `tasks_archive.py` / `framework/alerts.py` |
| Alert platform-label / cooldown / signature change | "Periodic tasks" (Alerts) — `framework/alerts.py` (`evaluate_alerts`) + `crawler_cursors.{last_alerted_at,alert_signature}` (migration 0026, `database.md`) + `INGESTION_ALERT_COOLDOWN_S` (`environment-config.md`) + `slack_invite_health.py` (`[env]` prefix) |
| New admin endpoint / CLI verb | "Admin endpoints + CLI" + `app/routers/admin.py` (+ `admin_audit_log`) + `tools/saferskills-admin/` + `security.md` Audit Trail; dangerous verbs → `shared/safety.py::DANGEROUS_OPS` |
| Force-cycle error-classification change | "Admin endpoints + CLI" (409/400/500) + `app/routers/admin.py::admin_force_cycle_source` + the TUI `_confirm_force_cycle_all` 409 tally |
| Stale-running-run reaper change | "Durable auto-scan pipeline" (`ingestion_run_reaper` row) + `app/ingestion/tasks.py` + `app/main.py` boot hook + `database.md` § Ingestion runs |
| Overdue-cycle reconciler change (missed-cron net) | "Durable auto-scan pipeline" (`ingestion_overdue_reconciler` row) + `app/ingestion/tasks.py` (`reconcile_overdue_sources` / `defer_source_cycle`) + `tests/test_ingestion/test_overdue_reconciler.py` |
| Eagle-eye health state / reason-code / snapshot-shape change | "Eagle-eye health view" + `app/ingestion/framework/health.py` + `database.md` § Ingestion runs; keep thresholds shared with `framework/alerts.py` |
