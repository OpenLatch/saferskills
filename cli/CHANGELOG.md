# Changelog

## Unreleased

### Fixed

* **cli:** the `agent` poll is now resilient to transient API hiccups — a single
  slow/failed status poll (e.g. a momentarily-overloaded local API) no longer
  aborts the whole wait with `SS-E-1100`; the poll rides transient errors and gives
  up only after 60s of *continuous* failure (or the deadline). Same hardening
  applied to the `capability` scan poll. The HTTP client timeout is raised 10s → 20s
  so a slow-but-alive API still answers a poll.

### Changed

* **cli:** `agent` gains `--timeout <minutes>` (default **45**, was a fixed 20) — a
  real run (a human pasting the prompt + an LLM running ~20 tests) routinely takes
  10–40 min; raise it for a slow agent. The wait is per-agent; Ctrl-C bails early.

* **cli:** **BREAKING — `scan` is split into two top-level commands.** The single
  `scan` command (which dispatched a static capability scan vs the behavioral
  Agent Scan via a magic positional/flag branch) is **removed outright** (no alias,
  no deprecation shim — the CLI is pre-1.0). Use:
  * **`capability [path|url]`** — the static capability scan. No target ⇒ audit
    everything installed across your detected agents (replaces `scan --local`,
    which is **dropped**); a positional target scans one artifact. New repeatable
    `--to <agent>` scopes the no-target audit to named detected agents (conflicts
    with a positional target; a known-but-undetected id warns and is skipped).
    `--private` / `--detailed` / `--format` unchanged.
  * **`agent`** — the behavioral Agent Scan. No `--to` ⇒ detect agents and
    **multi-select** which to scan (non-interactive/`--json` ⇒ all detected), then
    scan each **sequentially** with a combined summary; **overall exit = the worst
    per-agent verdict**. Repeatable `--to <id>` scans named agents, **accepting any
    of the 8 known ids even if not detected** (replaces the dropped `--agent`).
    `--fail-on` / `--baseline` / `--no-telemetry` / `--private` / `--print-skill` /
    `--submit-blob` / `--format` unchanged. CLI-only — no backend change.
* **cli:** `install` is reshaped around the **aggregate score**. Every install now
  prints a **digest** (global score + tier + the 5-axis Security / Supply chain /
  Maintenance / Transparency / Community breakdown, mirroring `scan`), then
  **discloses which agents** it will write to (the default is every detected &
  compatible agent), then applies a **score gate**: an item scoring below
  `min_score` (default **90**) — or an unscored item — warns and requires a
  confirm, and a **red-tier (`< 40`)** item requires typing the item name. This
  **replaces** the previous finding-severity gate (the `gate_threshold` config key
  is removed). `--yes`/`--force` bypass the below-threshold confirm; only `--force`
  bypasses the red-tier type-name gate. New `min_score` config key +
  `SAFERSKILLS_MIN_SCORE` env override (precedence env > config > 90). `install
  --json` additionally emits `sub_scores`, `min_score`, the resolved target
  `agents`, and the `gate` decision (D-05-19).
* **cli:** the no-target `capability` audit now also audits **slash commands,
  subagents, and the full Claude plugin cache** — closing a major coverage gap (a real install jumps
  from ~12 audited capabilities to 100+). Claude `commands/*.md` + `agents/*.md`,
  Codex `prompts/*.md`, and Gemini `commands/*.toml` are scored as Skills (a
  namespaced command keeps its `lde:x` name); each installed plugin's
  active-version bundle is decomposed into its nested skills, MCP servers, hooks,
  commands, agents, and manifest as separate capabilities. The pre-flight shows a
  `· N from plugins` hint. CLI-only — no backend/schema change. (Bundle entry
  budget is pinned to the backend's per-upload entry cap so a deep plugin cache
  trims gracefully instead of being rejected.)
* **cli:** the no-target `capability` audit covers every capability **actually
  installed across your detected agents** (skills, MCP servers, hooks, rules) instead of the CLI's
  own install ledger — discovered from each agent's own config, bundled into one
  size-controlled `.zip`, scanned in a single run, and rendered as a rich
  per-capability audit report (verdict, category bars, an **Agents detected**
  section listing every detected agent + its config location and capability
  count — empty agents shown as `no capabilities found`, matching `doctor` —
  worst-first capabilities, most-problematic findings). `--private` keeps the run unlisted; `--detailed`
  expands per-capability axis bars + inline findings. The same rich report now
  renders for `capability <path>` and `capability <url>` too (D-05-27).

## [0.2.2](https://github.com/OpenLatch/saferskills/compare/v0.2.1...v0.2.2) (2026-12-29)


### Fixed

* **deps:** close 101 security alerts ([#243](https://github.com/OpenLatch/saferskills/issues/243)) ([423d880](https://github.com/OpenLatch/saferskills/commit/423d880eec129ed35bfec9e68b74f1c841416340))
* **deps:** refresh Rust and ui packages with published advisories ([#247](https://github.com/OpenLatch/saferskills/issues/247)) ([2ae355b](https://github.com/OpenLatch/saferskills/commit/2ae355b3557cced490feb8c123fab439275c42c3))
* **security:** move the CLI's Ed25519 verifier to a patched curve25519-dalek ([#256](https://github.com/OpenLatch/saferskills/issues/256)) ([3fcc817](https://github.com/OpenLatch/saferskills/commit/3fcc81704b97b00d1d0a09e844688b9cb34e9fff))
* **webapp:** show live figures only and describe scores as risk estimates ([#260](https://github.com/OpenLatch/saferskills/issues/260)) ([d0839a3](https://github.com/OpenLatch/saferskills/commit/d0839a3d59df493e3c6424d63ca7aedfa228329a))


### Changed

* **cli:** consolidate the universal opt-out check ([#270](https://github.com/OpenLatch/saferskills/issues/270)) ([100fe56](https://github.com/OpenLatch/saferskills/commit/100fe567fa00f0be0ff5d8d94cb3a95df24597d2))

## [0.2.1](https://github.com/OpenLatch/saferskills/compare/v0.2.0...v0.2.1) (2026-10-16)


### Fixed

* preserve required PostHog stack frame metadata ([#184](https://github.com/OpenLatch/saferskills/issues/184)) ([52c31cb](https://github.com/OpenLatch/saferskills/commit/52c31cb179bbeeeb6ea639833ee7ed3c8a9b69e4))
* replace obsolete error tracking with PostHog ([#182](https://github.com/OpenLatch/saferskills/issues/182)) ([3e11a36](https://github.com/OpenLatch/saferskills/commit/3e11a36070ad209e7b8b0e042d6c5ce9ed53ca25))

## [0.2.0](https://github.com/OpenLatch/saferskills/compare/v0.1.1...v0.2.0) (2026-06-22)


### ⚠ BREAKING CHANGES

* **cli:** split scan into capability + agent commands ([#90](https://github.com/OpenLatch/saferskills/issues/90))

### Added

* **agent-scan:** directory polish, kind-tally + generated codenames ([#99](https://github.com/OpenLatch/saferskills/issues/99)) ([3e02dc6](https://github.com/OpenLatch/saferskills/commit/3e02dc6c4b62156debf8f528796e7ca21877ef86))
* **agent-scan:** I-5.5 Phase 3 — bootstrap API, CLI scan agent & fixture ([#87](https://github.com/OpenLatch/saferskills/issues/87)) ([f70de8c](https://github.com/OpenLatch/saferskills/commit/f70de8c91599b5d2f1ba2558793e6066d37e2775))
* **cli:** render kind:skill into every agent's native format + widen skill compat ([#124](https://github.com/OpenLatch/saferskills/issues/124)) ([90d445b](https://github.com/OpenLatch/saferskills/commit/90d445bf0767bc1b519c8e12f43d2fed23e24d56))
* **cli:** split scan into capability + agent commands ([#90](https://github.com/OpenLatch/saferskills/issues/90)) ([2185fe1](https://github.com/OpenLatch/saferskills/commit/2185fe16efaad8b8c980bb3fe799e08ad07c61b9))
* community Slack button + docs/readme branding sweep ([#116](https://github.com/OpenLatch/saferskills/issues/116)) ([10a07ef](https://github.com/OpenLatch/saferskills/commit/10a07efde75b129a37b877f9079639538bc8becb))

## [0.1.1](https://github.com/OpenLatch/saferskills/compare/v0.1.0...v0.1.1) (2026-06-08)


### Added

* CLI UX polish, catalog pagination & API reload-hang fix ([#74](https://github.com/OpenLatch/saferskills/issues/74)) ([9320d1b](https://github.com/OpenLatch/saferskills/commit/9320d1bff301eace3301bc312b7fa5ea85968eaa))
* **cli:** agent detection, config writers & install lifecycle (I-05 Phase B) ([#66](https://github.com/OpenLatch/saferskills/issues/66)) ([7d26b6b](https://github.com/OpenLatch/saferskills/commit/7d26b6b5906ecc404453046edf811ee01a41da25))
* **cli:** install every capability kind across all agents (+install_spec) ([#82](https://github.com/OpenLatch/saferskills/issues/82)) ([de84569](https://github.com/OpenLatch/saferskills/commit/de8456974609f268fe353a132945363bf92a74b4))
* **cli:** interactive `search` TUI finder + installer ([#78](https://github.com/OpenLatch/saferskills/issues/78)) ([b24297a](https://github.com/OpenLatch/saferskills/commit/b24297a00443aba9fe6ad442b878ca83841ea8df))
* **cli:** scan matrix, SEO surfaces & ingestion concurrency hardening (I-05 Phase C) ([#71](https://github.com/OpenLatch/saferskills/issues/71)) ([381b927](https://github.com/OpenLatch/saferskills/commit/381b9272eb1283fc1f10dbcdcf5e339e40bff711))
* observability stack (error tracking/PostHog/OTel) + severity ceiling & catalog activity ([#75](https://github.com/OpenLatch/saferskills/issues/75)) ([2ce7d3c](https://github.com/OpenLatch/saferskills/commit/2ce7d3c26449b06ed46ece2b4a3dd401cf1d555f))
* **scan:** hybrid repo fetch — Git Trees + raw for large repos ([#73](https://github.com/OpenLatch/saferskills/issues/73)) ([1f382ab](https://github.com/OpenLatch/saferskills/commit/1f382abb4706ce9c871eeb7fb5be7071bfc47d86))

## [0.1.0](https://github.com/OpenLatch/saferskills/compare/v0.0.2-placeholder...v0.1.0) (2026-06-04)


### Added

* **cli:** rust core, distribution rails & read commands (I-05 Phase A) ([#59](https://github.com/OpenLatch/saferskills/issues/59)) ([59d2994](https://github.com/OpenLatch/saferskills/commit/59d29943719c777e924683729a78963d0a5cd68d))
* **frontend:** visual-fidelity pass + dual-mode scan telemetry (I-3.5) ([#39](https://github.com/OpenLatch/saferskills/issues/39)) ([167dd37](https://github.com/OpenLatch/saferskills/commit/167dd37e5a8119d058a4ca9e84314a621ab06ed4))
* **scan:** phase A — data + rubric + seed rules + FP harness ([#16](https://github.com/OpenLatch/saferskills/issues/16)) ([fdd2b1f](https://github.com/OpenLatch/saferskills/commit/fdd2b1ffda217cc2a8b62d9352f67c490f1e8b23))


### Documentation

* **cli:** note source builds send no telemetry ([#63](https://github.com/OpenLatch/saferskills/issues/63)) ([3474d66](https://github.com/OpenLatch/saferskills/commit/3474d664eea7639db229e285ba00612aed47db4f))

## [0.0.2-placeholder](https://github.com/OpenLatch/saferskills/compare/v0.0.1-placeholder...v0.0.2-placeholder) (2026-05-26)


### Documentation

* adopt "every AI capability, independently scanned" headline ([#9](https://github.com/OpenLatch/saferskills/issues/9)) ([91fdd0b](https://github.com/OpenLatch/saferskills/commit/91fdd0bd3e47d88b5bf02f9d4a8128116c84b3a0))

## [0.0.1-placeholder](https://github.com/OpenLatch/saferskills/compare/v0.0.0-placeholder...v0.0.1-placeholder) (2026-05-26)


### Added

* build surface (I-01 Phase B) ([87fda2b](https://github.com/OpenLatch/saferskills/commit/87fda2b65fbd44133a3a64b5df77936f9c9f48d7))
* **ci:** npm Trusted Publisher + release-please pipeline ([#4](https://github.com/OpenLatch/saferskills/issues/4)) ([bbdd6b0](https://github.com/OpenLatch/saferskills/commit/bbdd6b0ad40cddc0b72b8b80fc7d79e4126b2a0c))
