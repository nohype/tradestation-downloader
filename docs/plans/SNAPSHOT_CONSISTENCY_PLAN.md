# Snapshot Consistency Plan — Coherent Full Downloads for Mutable Continuous Futures

Status: draft for implementation. Owner: implementing team.
Source: investigation of nondeterministic `--full` downloads (December 2026), plus seven rounds of adversarial plan review (40 findings total, all incorporated — see section 10 traceability).

## 1. Goal and scope

**Goal.** Every stored bar series is one coherent vendor generation. A `--full` download produces an authoritative, atomic replacement of the symbol store — never a union of old and new upstream generations. Incremental updates never silently mix pre-roll and post-roll continuous-contract data. Partial or failed downloads never touch the canonical store.

**In scope:** `tradestation/downloader.py` (fetch loop, error semantics), `tradestation/storage.py` (atomic writes, replacement, staging, archives), roll/generation detection (new module), concurrency guard, migration of existing stores, validation, CLI/docs/tests.

**Out of scope:** switching to unadjusted custom continuous symbols (`@NG=105XN`) or building continuous series locally from individual contracts (both remain valid future semantic alternatives — see section 3.2); healing vendor-side holes; cross-validating continuous data against raw contracts; orders mode (already has correct `--full` semantics).

## 2. Problem statement and evidence

Established empirically during the investigation (do not re-verify; accept as given):

1. **Vendor continuous series are mutable.** `@NG`/`@AD` rolls back-adjust all pre-roll history. Measured: a uniform +0.398 constant on every overlapping close 2016–2026 after the December 2026 roll; metadata `Underlying` changed to `NGG27`.
2. **Historical bar availability is mutable server-side.** 341 bars (2026-11-25 05:01–10:45 UTC) exist in the user's old file but are no longer returned by the API for `@NG` or even the individual contracts. Conversely 1,074 bars on 2018-11-02 are now returned that the old file lacks. "Market closed" does not mean the continuous-futures database is frozen.
3. **`--full` is not a replacement.** It re-downloads from `start_date` but then calls `storage.append()`, which union-merges old+new by timestamp (`drop_duplicates(keep="last")`). Rows absent from the new API response survive forever as stale islands on the old adjustment scale. Demonstrated merged artifact: close 3.318 at 05:00 → 3.715 at 05:01 (stale island) → back to 3.250 at 10:46. This is the direct cause of the user's "shifted bars".
4. **Exhausted retries masquerade as end-of-history.** `_api_request` returns `None` after final retry; `_fetch_bars` breaks on falsy data and merges whatever was fetched as if complete. Failure point varies per run — the main client-side amplifier of run-to-run differences.
5. **Successful repeated runs are deterministic.** Two controlled full `@NG` downloads with a pinned endpoint were byte-for-byte identical (3,680,864 bars). Backward `barsback` paging is not the corruption root, but its runtime-dependent chunk boundaries are unnecessary nondeterminism.
6. **The final bar is dropped unconditionally** (`df.iloc[:-1]`), even when the market is closed and the bar is complete. The API provides `BarStatus` (`"Open"`/`"Closed"`).
7. **API facts.** Minute bars have whole-minute bar-end timestamps. Date-range requests (`firstdate`/`lastdate`) use strict-overlap inclusion (verified, section 5.3). Max 57,600 bars/request; a UTC month has at most 44,640 minute slots. The symbol-details endpoint returns `Underlying` for plain continuous symbols (`@NG`) but not for custom continuous (`@NG=105XN`) or individual contracts.

## 3. Root cause and semantic decision

**Root cause (architectural).** The store is treated as an append-only accumulation of an immutable history, but the upstream continuous series is a mutable, restated snapshot. Union-merging two different generations by timestamp produces internally inconsistent data — the exact corruption reported.

### 3.1 Decided semantics: Option A — vendor-adjusted continuous with coherent snapshots

Keep `@AD`, `@NG`, etc. as-is. Accept that the vendor restates history at every roll and may revise historical coverage. The downloader's job is to ensure the store always represents **one** coherent vendor generation, never a mixture, and that generation transitions (rolls) are detected and handled explicitly.

Consequences the team must document for users:

- Historical values change at every roll. This is inherent to adjusted continuous series, not a bug.
- Vendor-vanished rows (fact 2) are permanently dropped by later replacements. Archives (D6) preserve prior generations locally.
- Corrected/restored rows appear on the next replacement.

### 3.2 Alternatives (documented, not implemented)

| Option | Trade-off | Decision |
|---|---|---|
| A. Vendor-adjusted continuous + coherent snapshots (this plan) | Smallest change; history mutable at rolls by design | **Chosen** |
| B. Unadjusted custom continuous (`@NG=105XN` — verified accepted for all 26 configured roots) | Prices immutable across rolls, but roll gaps contaminate returns; fixed roll rule may not match market-specific defaults; vendor revisions still possible | Future option |
| C. Individual contracts + locally built continuous series | Maximum reproducibility and control; large implementation cost (chains, roll rules, stitching) | Future option |

If strict long-term bitwise reproducibility becomes a hard requirement, migrate to option C. Nothing in this plan precludes it.

## 4. Design decisions

### D1. Two write paths with different merge semantics

- **Full / replacement path** (triggered by `--full`, by roll detection, by migration, **or by the absence of any existing store** — a first download is a full download; a torn legacy store whose `load()` returns `None` is treated as no-store and routed here too, which also prevents stale orphaned partitions surviving in partitioned layouts): the fetched snapshot is authoritative. It **replaces** the entire store. Never unioned with prior content.
- **Incremental path** (default, and only when a readable store exists): union-merge **only within the re-fetched window** (from the last stored bar forward). Correctness across rolls comes exclusively from roll detection (D7 / Step 7), never from re-downloading history.

### D2. Monthly forward date-range chunking replaces backward `barsback` paging

One shared fetch loop for both modes. Chunk = one UTC calendar month. Termination, boundary, and unit rules in section 5.3. `_calc_barsback` and the backward walk are deleted. `max_bars_per_request` is no longer used for chunking: keep parsing the config key for backward compatibility, log a deprecation warning if set non-default, document removal in README/CLAUDE.md.

### D3. Hard failure semantics

Exhausted retries, non-2xx responses (after the documented retry policy), invalid JSON, and validation failures raise typed exceptions. A legitimate empty response (`200` + zero bars) is a distinct, non-error outcome. Nothing is ever written for a failed symbol. Nonzero process exit if any symbol hard-fails (section 7).

### D4. Atomic publishes

- **Single-file stores** (the user's actual layout): write complete parquet to a temp file in the same directory with a suffix that matches no storage glob (`.tmp`, no `.parquet` extension), fsync, then `os.replace` onto the canonical path. Single rename = atomic on Windows for files.
- **Partitioned stores** (daily/monthly): Windows cannot atomically replace a non-empty directory. Use the journaled two-rename protocol (Step 5, item 4). Atomicity is per-rename; the journal is what makes the dance crash-safe. This is stated honestly in docs.
- **Incremental writes** get the same tmp+replace treatment per file/partition (they currently write parquet directly to canonical paths — a crash truncates the file, `load()` swallows the error and returns `None`, and the next run silently re-downloads from `start_date`, permanently losing vendor-vanished rows).
- All renames get bounded retry-with-backoff on `PermissionError` (Windows AV/indexer/reader locks): e.g. 5 attempts, 1s/2s/4s/8s/16s. Final failure = typed error, staging preserved for inspection, canonical untouched.

### D5. Never replace a non-empty store with an empty snapshot

A full download yielding zero bars is an error, full stop — even if every month legitimately returned empty. The legitimate "clear this symbol" case requires an explicit new flag (`--force-empty`); without it the previous store is kept. Rationale: API behavior mutates (fact 2); an all-empty response pattern is far more likely to be an API regression/delisting/param bug than a true signal. `--force-empty` semantics, pinned: the canonical store is **removed** (after archival per D6) rather than replaced with an empty parquet — a symbol with no store behaves exactly like a never-downloaded symbol downstream; the sidecar records `cleared: true` with a timestamp so migration does not re-trigger a full for it. Document that a cleared/delisted symbol should be removed from the config `symbols` list — otherwise the next run attempts and refuses one more fresh full (exit 1), and every run after that reports `skipped-refused` until the symbol is removed or the config changes.

### D6. Archive every replaced generation

Every replacement (full, roll-forced, or migration) archives the previous store first. Mechanism differs by layout: **single-file stores archive by copying** canonical → archive path (the canonical path never ceases to exist — no reader-visible gap, and a crash before the final `os.replace` leaves the old canonical fully intact); **partitioned stores archive by rename** as part of the journaled protocol (Step 5, item 4), where the journal covers the gap window. Location and naming (D11) are chosen so no storage glob or discovery function can ever match archive content. Default retention: keep the 2 most recent archives per store, older ones pruned at the end of a successful replacement. Configurable via `archive_retention` config key (default 2; 0 = keep nothing — documented as dangerous). Archive paths are logged at completion.

### D7. Roll/generation detection with fail-safe defaults

Rules (implementation in Step 7):

- The pre-update symbol-details fetch uses a **strict** fetcher: any failure (network, non-200, missing symbol entry) = typed failure, skip the symbol this run, never append unprotected. The existing `fetch_symbol_details` helper is unsuitable as-is — it swallows per-batch failures (`continue`); either add a strict mode or write a dedicated single-symbol fetch.
- `Underlying` missing from details (individual contracts, equities, custom continuous like `@NG=105XN`): record `null`, log once, detection disabled for that store. Documented limitation. Fail-safe edge case: if the sidecar holds a non-null `underlying` but the current details response *omits* the field entirely (API schema change), treat generation as unknown ⇒ one forced full replacement; the new sidecar records `null` and detection is disabled thereafter. Never silently append in that state.
- The before/after comparison around downloads is **unconditional** (two cheap calls), not just for "long" downloads — and it applies to **both** paths: full downloads compare before-first-chunk vs after-last-chunk; incremental walks compare pre-walk vs post-walk. The incremental walk is not exempt: a catch-up incremental can span weeks or months of chunks (D15), and the walk always fetches at least the current partial month, so the post-walk details call is always meaningful.
- Mid-download generation change on the **full** path: discard staging, typed skip-with-warning ("rolled during download; will retry next run"), not a hard error. Month-granular staged work is reusable only if the generation matches (D9).
- Mid-walk generation change on the **incremental** path — the critical asymmetry: incremental appends publish per-partition immediately (D15), so there is no staging to discard and the mixed-scale tail is already in the canonical store. The pinned remedy is therefore **not** deferral: immediately run the forced full replacement for that symbol (all machinery exists — D1 replacement path, D9 staging, D13 validation), in the same run. Deferring to the next run is rejected because the corrupted tail would remain canonical for a full update cycle and any CSV/session exports generated in between would silently carry mixed-scale data — exactly what this plan exists to prevent. The immediate forced full is itself subject to the full-path rules (its own mid-download roll ⇒ `skipped-roll`; refusal ⇒ D8 `last_refusal` lifecycle), so no loop is possible. The sidecar is **not** written as a same-generation append when a mismatch is detected (the invariant below would be violated). Instead, when the post-walk mismatch is detected **and the walk appended at least one bar**, the sidecar is updated with `mixed_tail: true` — this is a statement of fact about the store (the appended tail is post-roll data merged onto a pre-roll-scale history) and it is written *before* the forced full starts, so the marker survives whatever happens next. (A flip detected after a zero-append walk needs no flag: the store is untouched and still coherent — the forced full still runs immediately since the generation change was detected, but there is no contamination to mark.) While the flag is set, the incremental path is **structurally blocked** — the walk is not entered at all for that symbol; the only forward paths are a successful forced full or explicit user action (`--force` / `--full`) — making append-blocking a mechanism rather than an emergent property of the comparison rules. Any successful publish rewrites the sidecar wholesale and the flag disappears with it (D8 clearing rule). If the forced full cannot complete — refused, zero-bar, hard error, or itself rolled — the flag persists and consequences apply: exports are blocked for the symbol (Step 8) and further incremental appends are impossible in practice because every subsequent run either re-triggers the forced full (underlying comparison differs) or skips via the refusal lifecycle.
- Null-comparison semantics, pinned: a sidecar holding `underlying: null` / `generation_status: "unknown"` while the details response **provides** `Underlying` counts as *differs* ⇒ one forced full (unless an applicable `last_refusal` skips first, per D8 ordering — the refusal check always evaluates before this rule). This is the lapse re-trigger: without it, a store whose generation was never established (e.g. mixed-tail refusal survivor) would receive unprotected incremental appends forever. Conversely, when the details response *omits* `Underlying` (individual contracts, equities, custom continuous), detection is disabled and no comparison happens at all — a permanently-null sidecar for such a symbol must never re-trigger fulls.
- Post-walk details-fetch failure (the second call in an incremental walk): same strict-fetcher treatment — hard error, exit 1, symbol skipped, and crucially the sidecar is **not** written as a same-generation append. The already-appended tail stays (it is same-generation with overwhelming probability) and detection self-heals next run: the stale sidecar forces the differs comparison to be re-evaluated against fresh details.
- Sidecar is written **after** the store swap/append completes, never before. Invariant: the sidecar never claims a generation newer than the store. Roll metadata is **not** updated after plain appends within the same generation — the sidecar's `underlying` still correctly describes the store.

### D8. Sidecar format and placement

Per-store JSON sidecar, **not** `metadata.json` (which `--metadata` regenerates wholesale):

- single-file: `<data_dir>/<store_file_stem>.snapshot.json` e.g. `@NG_index_1_1min.snapshot.json` (ends `.json`, cannot match the `*_1min.parquet` glob);
- partitioned: inside the store directory root, e.g. `@NG_index_1/snapshot.meta.json`.

Contents: `schema_version`, `symbol`, `interval`, `unit`, `underlying` (string or null), `generation_status` (`"known"` or `"unknown"`), `last_full_completed_at` (UTC ISO **or null** — null when no full has ever completed for this generation), `last_incremental_at` (UTC ISO or null), plus optional outcome fields `last_refusal` (object: `reason`, `at` UTC timestamp, `config_hash`, `underlying_at_refusal`), `mixed_tail` (boolean — the store currently contains post-roll data merged onto pre-roll-scale history; set on mid-walk roll detection per D7, cleared by any successful publish), and `cleared` (for `--force-empty`).

Migration rule: sidecar absent + store exists ⇒ generation unknown ⇒ force one full replacement per store (section 6).

Refusal lifecycle, pinned (closes the re-trigger loop for **all** forced-full triggers, not just migration): a migration or replacement attempt that is **refused** (D13) or rejected as empty (D5) still writes/updates the sidecar — creating it if absent, even for a storeless first download — with `underlying: null`, `generation_status: "unknown"` (or preserves prior values when updating a sidecar that already describes the untouched store), `last_full_completed_at` unchanged (null if never completed), and `last_refusal` recording reason + config hash + the underlying observed at refusal time. Two pins for the mixed-tail case: a mixed-tail store is never "untouched" for purposes of that parenthetical — its generation was never established, so the primary clause applies (`underlying: null` / `unknown`); and the refusal write **preserves any existing `mixed_tail: true`** — only a successful publish clears the flag, so a refusal must never silently unblock exports of a contaminated store. This is legal because a refusal claims no new generation. Conversely — and this transition is essential — **any successful publish (replacement or append) writes the sidecar without `last_refusal`**: the field exists only while the refusal it describes still reflects the state of the store. Without this, a successful `--force` retry would leave `underlying_at_refusal` matching the current underlying forever and the refusal check would skip the symbol on every subsequent run despite the store being current. The config hash uses the same definition as D9's (start_date/interval/unit/storage_format/datetime_index) — one shared helper. Subsequent runs evaluate the refusal check **first, before any forced-full trigger**: a `last_refusal` whose config hash matches the current config **and** whose `underlying_at_refusal` still equals the current details underlying ⇒ the symbol is **skipped** with the distinct loud outcome `skipped-refused` (warning logged every run, process exit 0 — the user was already told with exit 1 at the refusal run). This applies regardless of `generation_status` — it covers both never-migrated stores (`"unknown"`) and known-generation stores whose roll-forced full was refused (without this ordering the differs-rule would re-trigger the refused full every run — the very loop this mechanism exists to close). Automatic retry happens only when the config changes or the underlying generation changes again (a new roll means genuinely new conditions); immediate retry is always available via `--force`. The sidecar is written immediately after the swap; a crash in that narrow window costs one extra forced full next run (safe direction, accepted and documented).

### D9. Resumable full snapshots at month granularity

Full downloads are expensive (~10 min/symbol, and monthly rollers like `@CL`/`@NG`/`@HO`/`@RB` will trigger roll-forced fulls regularly). Staging persists across runs **for genuine crash/interruption recovery only** — never as a cache for deliberate fresh runs:

- staging layout per store: parts tree `data_dir/.staging/<store-safe-name>/` plus a manifest file `data_dir/.staging/<store-safe-name>.manifest.json` that lives **outside the parts tree** — critically, because for partitioned formats the parts tree itself is renamed into canonical during the swap, and a manifest inside it would be carried into the live store (same defect class as the journal, D11);
- the manifest records `run_id`, `state` (`in_progress` / `completed`), `underlying`, `started_at`, config hash (start_date/interval/unit/**storage_format/datetime_index** — resuming across a layout switch is forbidden), and per-month completion state;
- durability ordering, pinned: every staged part is written via tmp+replace (D4's atomic write helper applies to staging too, not just canonical paths) and a month's completion state is recorded in the manifest **only after** its part is durably written. A month whose part is missing or torn is re-fetched on resume regardless of what the manifest says (part existence/validity is re-verified at resume time — the manifest is a hint, not proof). Without this, a crash window could publish a silent month gap that no D13 check can catch;
- state machine, pinned: `state` is `in_progress` while chunks are fetched; `state=completed` is written after final validation (D13) passes and **before** the swap/publish. Reuse requires `in_progress` — a `completed` manifest means the data was already published (or crashed mid-publish, in which case the swap journal/atomic rename governs correctness) and its staging must never be reused as a "fresh" fetch;
- a staged month is reused only when **all** of: manifest `state` is `in_progress` (the previous attempt ended abnormally), the manifest's `underlying` equals the current generation, and the config hash matches. Otherwise staging is wiped and restarted;
- publish cleanup, per layout: single-file — delete the parts tree and manifest after the atomic `os.replace`; partitioned — the parts tree no longer exists at the staging path (it became canonical), so cleanup is just the manifest file. In particular, a deliberate `--full` after a successful run always re-fetches every month — staging must never silently re-publish a previous fetch as a "fresh" snapshot, because vendor revisions between the two runs (fact 2) are exactly what a fresh full must capture. (Consequence for the section 8 smoke test: the second back-to-back run genuinely re-downloads, so byte-identity is a real determinism check, not a reuse artifact.);
- orphaned staging (parts trees and manifests) older than 7 days with no matching in-progress run is swept at startup (logged);
- per-symbol progress logging: `month 47/130 (2018-11)`, bars so far, elapsed.

### D10. Single-writer lock

Per-`data_dir` lockfile `data_dir/.download.lock` using an **OS-level byte-range lock** (`msvcrt.locking` with `LK_NBLCK` on Windows, `fcntl.flock` on POSIX — both are released automatically by the OS when the holding process dies, even on a hard crash, so stale locks are impossible by construction and no pid-liveness heuristic is needed). Lifecycle pinned: the file is created once and **never deleted** — deleting it on exit would open a classic race (a second process recreating the file while a third still holds a handle to the old inode); an unlocked leftover file is harmless because only the byte-range lock state matters. The file content (pid, host, process start time, wall-clock timestamp) is informational only, used for the conflict error message: "another download is running (pid X on host H since T); wait for it or investigate that process — staging from any interrupted earlier run will be reused automatically". There is deliberately **no** `--break-lock` flag: a held OS-level lock means a live process really holds it, and overriding that would violate the single-writer invariant. Parallelism within one run (`-w N`) is unaffected — the lock is per process, not per symbol. Documented limitation: byte-range lock semantics on network shares vary; multi-host writing to one `data_dir` is unsupported (single-writer-per-host assumption stated in README).

### D11. Staging/archive placement is invisible to discovery

- Staging: `data_dir/.staging/...`; archives: `data_dir/.archive/<store>/<utc-ts>/...`; swap journals: `data_dir/.journal/<store-safe-name>.json` (top-level dot-directory — critically **outside both the staging and canonical trees**, because the swap renames the staging directory itself; a journal inside it would be carried into the live store mid-protocol and become unwritable/unfindable); lock: `data_dir/.download.lock`.
- `_symbol_of` treats any un-suffixed directory as a base-tag store candidate, but discovery (`list_symbols`, `detect_storage_format`) additionally requires `year=*`/`year_month=*` **direct** children. Since `.staging`/`.archive` contain store/run-level subdirs rather than partition dirs, they are invisible. A regression test pins this (section 8).
- Same-volume requirement: staging and archive live inside `data_dir` so renames never cross volumes.
- Disk pre-flight: before a full replacement, require free space ≥ **3×** current store size for single-file layout (staged parts + assembled tmp + archive copy all coexist briefly) and ≥ **2×** for partitioned layouts (staged tree + existing canonical; the archive step is a rename, not a copy). First downloads have no store to measure — the check is vacuous and skipped (fails safe: worst case ENOSPC mid-staging, which the resume path recovers). Warn-and-abort before downloading, not just warn.

### D12. Fixed schema streaming

`_bars_to_dataframe` currently drops absent columns per batch, so chunk schemas can differ (e.g. `open_interest`/`total_ticks` missing in some months). The new pipeline normalizes every chunk to the full fixed 12-column output schema with fixed dtypes before writing.

Assembly, single-file: concat staged month parts in order → finalize validation → write tmp → `os.replace`.

Assembly, partitioned: bars are filed **by their own stamp**, exactly as `save()` already groups them — never filtered to the chunk's calendar month. This matters because of the pinned boundary rule (section 5.3): the bar stamped exactly at a month boundary is *fetched* by the prior month's chunk but *belongs* to the partition of its own stamp (the next month). Filtering chunk M to month M would silently delete that bar — a systematic one-bar-per-month gap — so it is explicitly forbidden. Mechanically: each chunk's bars are grouped by stamp-derived partition (month or day) and appended to per-partition staged parts (for monthly partitioning a chunk contributes to one partition plus at most one boundary bar to the next; for daily partitioning a chunk spans ~30 day-partitions — the rule is the same, file-by-stamp); at finalize, parts for each partition are concatenated in chunk order into the complete staged partition tree before the swap. Integrity assertion (hard fail, replaces the forbidden filter): every bar in a chunk must satisfy the strict-overlap inclusion for that chunk's `(firstdate, lastdate)` — a violation means the chaining math or API behavior changed, which must stop the pipeline rather than be silently worked around.

### D13. Pre-publish validation

Before any replacement is published:

1. per-chunk sanity cap: for `unit=Minute` the cap is **⌈44,640 / interval⌉** bars per month (44,640 is the 1-minute slot count of the longest UTC month; using the unscaled 44,640 for interval=N would let exactly N× duplication pass validation, defeating the cap's purpose). For non-Minute units the caps are small but must account for boundary straddling under strict-overlap inclusion: the fetch window effectively extends one bar-interval beyond the month, so the correct values are daily ≤ 31, **weekly ≤ 6** (a 38-day effective window can contain six weekly stamps — pinning 5 would hard-fail legitimate months with no override), monthly ≤ 1 per month-chunk; T0 derives and confirms these empirically per unit rather than trusting the arithmetic alone. Any excess indicates duplication/bug → hard fail;
2. strictly increasing timestamps after a mandatory final dedupe (dedupe is a safety net, not a substitute for correct chaining — note the dedupe also means the strictly-increasing check cannot detect duplication by itself, which is exactly why the per-chunk cap in item 1 must be exact);
3. comparison against previous store: hard-refuse if (a) new bar count < 90% of old count, or (b) new last timestamp < old last timestamp, unless `--force` (vendor holes can legitimately reduce coverage slightly; 10% is the noise floor — document the heuristic). Document the false-positive cases explicitly: shrinking `start_date` in config (e.g. 2007 → 2015) legitimately reduces coverage below 90% and will refuse — and migration of legacy island-inflated stores (union-accumulated rows from multiple generations can exceed any single generation's count) can also approach the floor — the resolution in both cases is `--force` once, or aligning config intent; the recorded `last_refusal` (D8) prevents an auto-retry loop in the meantime;
4. first/last timestamp and total bar count are logged for every published snapshot.

### D14. `BarStatus` final-bar rule — newest bar of the whole download only

The open/closed decision applies **only to the single newest bar of the entire download** (last chunk). Intermediate bars are kept unconditionally — chunk-boundary bars in historical months are always `Closed` and must never be dropped. Missing `BarStatus` on the newest bar ⇒ drop it (conservative, preserves today's behavior). No "refetch" logic: the next incremental run naturally re-fetches from the last stored timestamp. Live `Open` bars are never persisted, so session resample and CSV exports never see partial bars.

### D15. Incremental mode semantics (fully specified)

- Same monthly forward chunk loop as full mode. First chunk's `firstdate` = `last_timestamp − one bar interval` (re-fetches the last stored bar so a previously dropped-as-open or corrected bar is overwritten; strict-overlap inclusion means `firstdate = last_timestamp` exactly would exclude it — see 5.3).
- Termination: walk through the current partial month; `lastdate` of the final chunk = now (UTC).
- Merge: union within the re-fetched window only (unchanged `append()` semantics), written via tmp+replace per affected file/partition.
- A mid-window crash can leave some partitions updated and others not; this is safe because every write is individually complete and the next run re-fetches the tail. Document this.
- Roll protection: the walk is bracketed by before/after generation checks with the mid-walk remedy pinned in D7 (immediate forced full on mismatch, because the appended tail is already published and cannot be discarded).

### D16. Empty months never terminate the walk

`200` + empty bars ⇒ skip the month, continue. This is essential: late-listed symbols (e.g. crypto listed years after `start_date`) and legitimate empty/holiday months must not truncate history. Zero bars across the **entire** full download ⇒ hard error per D5. Optional optimization (not required): a first-available-date probe to skip leading empty months for late-listed symbols.

### D17. Non-Minute units

Monthly chunks are trivially below any size cap for Daily/Weekly/Monthly units, so the same loop is used. However, strict-overlap chaining was verified only for minute bars. Implementation includes a scripted live-boundary verification task for each of Daily/Weekly/Monthly (section 8, task T0) **before** relying on chaining; if semantics differ, adjust the boundary math for those units and pin it in tests. No silent assumption.

## 5. Implementation steps (dependency order)

The steps are ordered so each builds only on landed predecessors. Steps 2–4 reshape the same `_fetch_bars` loop and should land as **one refactor** (the shared chunk-fetch pipeline), reviewed as a unit.

### Step 1 — Typed failure semantics (was: hard failures)

1. Define exception types in `downloader.py` (or a new `errors.py`): `DownloadError` base; `ApiRequestError` (exhausted retries/non-2xx/invalid JSON); `ValidationError`; `SwapError`; `RollDuringDownload` (skip-class, not error); `DetailsUnavailable`.
2. `_api_request` raises `ApiRequestError` after final retry instead of returning `None`. Keep existing 429 Retry-After and 401 refresh behavior; permanent 4xx (other than 401/429) fails fast without exhausting retries.
3. Empty `Bars` with HTTP 200 returns a typed `EmptyChunk` result distinct from failure.
4. Update all callers. Delete every `return None` failure path.
5. Tests: exhausted-retry raises; 429-then-success still works; empty chunk is not an error.

### Step 2–4 — Shared monthly chunk-fetch pipeline (one refactor)

Replaces `_fetch_bars`/`_calc_barsback` for both modes.

1. Month iterator: from the month containing `start` through the current partial month, yielding `(firstdate, lastdate)` per the pinned convention in 5.3.
2. Per chunk: strict request → `EmptyChunk` or normalized bars (D12 fixed schema) → write staged month part immediately (streaming, D9/D12) → progress log.
3. Newest-bar `BarStatus` rule applied once, at the end, to the single newest bar overall (D14).
4. Memory: never accumulate more than one month of raw JSON plus staged parts.
5. `max_bars_per_request` deprecated (D2); `_calc_barsback` deleted.
6. Tests: month iteration across DST/year boundaries; empty-month skip; schema normalization with missing columns; final-bar open/closed/missing-status cases; chunk part written per month.

### Step 5 — Atomic write infrastructure

1. tmp+replace helper with `PermissionError` retry/backoff (D4), shared by all backends. Reuse the precedent in `orders.py` (tmp + `Path.replace`).
2. Apply to incremental `save`/`append` paths in all three backends.
3. Replacement machinery for full snapshots:
   - single-file: assemble staged parts → validated final parquet → tmp in the canonical directory; **copy** canonical → archive path (plain file copy — the canonical path must never cease to exist; see D6); then `os.replace` tmp → canonical. The copy archive step happens only after the replacement tmp is fully written and validated, immediately before the atomic rename;
   - partitioned: journaled protocol (below).
4. Journaled directory swap (partitioned only). The journal lives at `data_dir/.journal/<store-safe-name>.json` — outside both the staging and canonical trees (D11), because the staging directory itself is renamed mid-protocol:
   1. staging complete + validated, files fsynced;
   2. write journal (canonical path, staging path, archive path, state=`started`), fsync;
   3. rename canonical → archive; update journal state in place;
   4. rename staging → canonical; update journal state in place;
   5. delete journal;
   6. on startup, scan `data_dir/.journal/`; any journal present ⇒ inspect which of the three paths exist and resolve deterministically, log loudly. Recovery policy pinned: **roll forward** (complete the swap) whenever the staging tree and archive both exist and the canonical is missing or incomplete — the staging content is a fully validated snapshot, so finishing the publish is strictly better than reverting to the older generation; roll back (restore archive → canonical) only when the staging tree is missing/torn. Pin the state machine in tests (monkeypatch renames to crash between steps), including a test that the journal is never inside a renamed tree.
5. Archive pruning per D6.
6. Startup sweep of orphaned staging (D9), interrupted swaps, and stray `.tmp` files in canonical store locations (residue of crashes between tmp-write and `os.replace`).
7. Lockfile (D10).
8. Tests: tmp+replace retry logic; crash-between-renames recovery for each journal state; archive naming/retention; discovery-invisibility regression; lock conflict fails fast.

### Step 6 — Wire the replacement path into `download_symbol`

1. Full/roll-forced/migration downloads use staging + validation (D13) + swap; never `append()`.
2. D5 empty-snapshot guard; `--force` / `--force-empty` flags added to CLI; `archive_retention` config key wired into `config._parse_config` (D6) with validation.
3. Incremental keeps union-merge within re-fetched window (D15).
4. Disk pre-flight (D11).
5. Update `--full` help text: "Full download: atomically replace the symbol store with a fresh snapshot (previous generation archived)". README/CLAUDE.md updated, including alignment with `orders --full` semantics and removal of any stale "Resume Capability" claims that no longer apply (or restatement of the new month-granular resume).

### Step 7 — Roll/generation detection

1. Strict single-symbol details fetcher (D7).
2. Sidecar read/write (D8), written only after successful swap/append.
3. Incremental flow: details fetch → failure means skip symbol with `DetailsUnavailable` (hard error, exit 1); `underlying` differs from sidecar ⇒ forced full replacement for that symbol (loud log); missing `Underlying` ⇒ null + detection disabled, logged once per run. After the walk's last chunk, re-fetch details unconditionally and compare: match ⇒ write sidecar as a normal same-generation append; mismatch ⇒ write `mixed_tail: true` to the sidecar first, then immediately run the forced full replacement for that symbol in the same run (D7 mid-walk remedy — the mixed tail is already published; if the forced full cannot complete it survives the run but flagged, export-blocked, and append-blocked per AC2). The null-comparison rule of D7 applies to the pre-walk check: null/unknown sidecar + details providing `Underlying` + no applicable refusal ⇒ forced full, never unprotected appends.
4. Full flow: capture `underlying` before first chunk and after last chunk, unconditionally; differ ⇒ discard staging for months that don't match the new generation (in practice: wipe and mark `RollDuringDownload` skip), warn "rolled during download; will retry next run".
5. Migration integration (section 6): sidecar absent + store exists ⇒ forced full.
6. Resume validation: staged month reuse requires manifest `underlying` == current (D9).
7. Tests: forced full on generation change; details failure never appends; missing-`Underlying` symbols still download; mid-download roll discards; sidecar written only post-swap; sidecar-absent migration triggers.

### Step 8 — Product/DX finish

1. `_log_summary` extended: per-symbol outcome — `replaced` / `appended` / `skipped-roll` / `skipped-details` / `skipped-refused` / `failed-<reason>`, plus composite labels for the mid-walk-remedy paths (`mixed-tail-replaced` when the immediate forced full succeeds; `mixed-tail-incomplete` when it cannot complete), plus archive paths.
2. **Export gating (load-bearing, not cosmetic):** all plain-text and session exports must **exclude any symbol whose sidecar carries `mixed_tail: true`**, with a loud warning each run naming the symbol and the reason. Placement pinned: implement the gate in the **shared export writers** (`run_export_csv` / `run_export_ts_csv` in `csv_export.py`, or equivalently `_setup_export`'s target resolution) — not at the post-download call site — because export-only runs (`--export-csv` / `--export-ts-csv`, cli.py) invoke those writers directly, bypassing `_export_to_plain_text` entirely, and without `-s` they target *all stored symbols*. Gating only the download-path call site would leave export-only runs silently re-exporting mixed-tail stores on every invocation. Session exports are gated separately at their own call site in `cli.py` (the existing `failed_symbols` gate there is **retained unchanged** — it serves a different purpose; the new flag-keyed exclusion is additional, and the statement below about ordinary failures governs only the flag-keyed gate). Rationale: a mixed-tail store is internally inconsistent — neither a coherent pre-roll nor post-roll generation — so exporting it propagates the exact corruption this plan exists to prevent into every downstream consumer, repeatedly, until the user resolves it. Ordinary failures do **not** block export: a store left stale-but-coherent by a network failure or lock conflict is still valid data, just older. The gate keys off the persistent sidecar flag (not the in-run outcome), so the exclusion correctly persists across runs until a successful publish clears it.
3. Progress logging per D9.
4. Exit codes (section 7).
5. Docs: README, CLAUDE.md, config template comments, `docs/plans/README.md` index update. State the Windows directory-swap honesty note (D4) and the vendor-mutability reality (section 3.1 consequences).

### 5.3 Pinned boundary convention (normative)

Verified empirically for minute bars: `firstdate`/`lastdate` inclusion is strict overlap — a bar covering `(t−interval, t]` is included iff `t > firstdate` **and** `t − interval < lastdate`. Therefore:

- month M chunk: `firstdate = YYYY-MM-01T00:00:00Z`, `lastdate = <first instant of next month>T00:00:00Z`;
- chaining is exact: the bar stamped exactly at a month boundary **is fetched by** the prior month chunk (its start precedes the boundary) and is excluded from the next chunk (its end equals `firstdate`, failing strict `>`), so adjacent months have zero overlap and zero gaps by construction. Note this is fetch-membership only — the bar is *filed* in the partition of its own stamp (D12);
- final partial chunk: `lastdate = now` UTC;
- config `start_date` is a date: first chunk `firstdate = <start_date>T00:00:00Z` (bars stamped exactly at midnight are excluded — immaterial in practice, documented);
- incremental first chunk: `firstdate = last_stored_timestamp − interval` (D15);
- timestamps formatted `%Y-%m-%dT%H:%M:%SZ` as today.

Regression tests pin boundary inclusion with synthetic API responses at exact month boundaries. The implementing team must not "simplify" this convention without re-verifying against the live API.

## 6. Migration of existing stores

Existing stores contain mixed-generation islands; the fix does not repair them retroactively by itself. Migration is self-triggering:

1. First run after deployment: for each store with no sidecar, log a prominent migration notice naming every affected symbol **before downloading anything**, with the expected cost (one full download per symbol, minutes each; roughly proportional to history length). Users can Ctrl-C and run symbol-by-symbol with `-s`.
2. Each migrated store: full replacement per this plan; previous content archived (D6) — the archive preserves vendor-vanished rows that only exist locally.
3. After migration, sidecar exists and normal semantics apply.
4. Anti-loop guarantee (D8): if a migration full is refused by validation (D13) or rejected as empty (D5), the sidecar is still written with `last_refusal` — subsequent runs do **not** re-attempt the expensive forced full automatically; the user resolves with `--force` or a config change. The canonical example: shrinking `start_date` (2007 → 2015) legitimately cuts coverage below the 90% ratio and must not burn a ~10-minute full download per symbol per run forever.
5. Document in README/release notes: later replacements may permanently drop vendor-vanished rows from the **canonical** store; they remain in archives subject to retention.

## 7. Failure classes and exit codes

| Condition | Class | Symbol outcome | Process exit |
|---|---|---|---|
| Exhausted retries / non-2xx / invalid JSON | hard error | failed, nothing written | 1 |
| Validation refusal (D13) | refused — protective, not a malfunction | previous store kept; sidecar records `last_refusal` | 1 (first occurrence) |
| Prior refusal still applicable (D8) | protective skip | skipped-refused, warning logged, nothing written | 0 |
| Details fetch failure | hard error (fail-safe) | skipped-details, nothing written (pre-walk fetch; a post-walk failure keeps the already-appended tail and does not write the sidecar — D7) | 1 |
| Mid-download roll (full path) | skip (expected, monthly) | skipped-roll, staging wiped | 0 (noted in summary) |
| Mid-walk roll (incremental path) | recoverable | `mixed_tail: true` written immediately; immediate forced full in the same run; success ⇒ `mixed-tail-replaced`, store coherent again; failure of any kind ⇒ `mixed-tail-incomplete`, symbol blocked from exports and further appends until repaired | per forced-full outcome (skipped-roll exit 0; refusal/hard error exit 1) |
| Zero-bar full snapshot (including first downloads) | hard error | nothing written to the store; sidecar records `last_refusal` (created if absent) | 1 |
| Empty individual months | normal | skipped month, walk continues | — |
| Lock held by a live process | hard error | run aborts before any work, message names holder pid/host/start time | 1 |
| All symbols clean | — | replaced/appended | 0 |

## 8. Validation and test plan

T0 (pre-implementation, scripted live probes — one time, results pinned in test fixtures):
- boundary inclusion for Daily/Weekly/Monthly units (D17);
- confirm minute-bar boundary behavior once more on a liquid symbol.

Regression tests (API-mocked, following existing suite conventions):
1. **Stale-island test (fact 3):** seed a store with rows absent from mocked new responses; full replacement must drop them; incremental must not resurrect them.
2. **None-as-end-of-history (fact 4):** exhausted retry raises; partial data never written; exit 1.
3. **Boundary chaining** per storage format: synthetic month-boundary bars land in exactly one chunk/partition.
4. **Crash-between-renames:** monkeypatched `os.replace`/rename failures at each journal state; startup recovery completes or rolls back.
5. **Empty-snapshot guard:** zero-bar full never replaces a non-empty store; `--force-empty` **removes** the store (after archival per D6, sidecar `cleared: true`) — it does not write an empty parquet.
6. **BarStatus:** open newest dropped; closed newest kept; missing status dropped; intermediate chunk bars never dropped.
7. **Roll detection:** each D7 rule.
8. **Discovery invisibility:** staging/archive/lock/journal artifacts never appear in `list_symbols()` or affect `detect_storage_format()`.
9. **Lock:** a second concurrent run fails fast while the holder is alive; after the holder process is killed hard, the OS-level byte-range lock is released automatically and the next run proceeds without manual intervention.
10. **Validation:** count-ratio refusal, last-timestamp regression refusal, `--force` override; per-interval cap arithmetic (⌈44,640 / interval⌉ — a 5-minute month duplicated exactly 5× must fail).
11. Storage round-trips per format for the new write paths (extend existing `test_storage.py` patterns).
12. **Schema normalization:** chunks missing `open_interest`/`total_ticks` assemble into the fixed 12-column schema.
13. **Staging discipline (D9):** a deliberate `--full` after a successful run re-fetches every month (no reuse); a crashed run's staging is reused only when manifest state/underlying/config all match; post-publish staging is gone; a month whose manifest entry exists but whose part file is missing/torn is re-fetched (not skipped); `state=completed` staging is never reused even if it survives.
14. **Boundary-bar partition filing (D12):** in monthly and daily formats, the synthetic bar stamped exactly at a month boundary lands in the partition of its own stamp (the new month) — both formats agree with the single-file output row-for-row.
15. **Migration anti-loop / refusal lifecycle:** a refused migration writes `last_refusal` (with config hash and `underlying_at_refusal`); the next run yields `skipped-refused` with exit 0 (no re-download, no unprotected appends, roll detection effectively suspended but harmless because nothing is written); a changed config or a newly changed underlying re-triggers the full; `--force` retries immediately. Also: a refusal-created sidecar never carries a non-null `underlying` for a store whose generation was never established; and a successful `--force` retry **clears** `last_refusal` — the run after a successful retry must download/update normally, never `skipped-refused`.
16. **Single-file archive ordering:** the canonical path exists continuously throughout a replacement (no reader-visible gap), verified by interleaving the copy/replace steps with reader checks in test.
17. **Mid-incremental roll:** mock the details `underlying` flipping between the incremental walk's first and last chunk. Assert: the post-walk re-check fires; the sidecar is never written as a same-generation append; `mixed_tail: true` is written before the forced full starts; a forced full replacement is triggered in the same run; and the final canonical store is entirely the post-roll generation — never a silent exit-0 mixed-scale append. Failure branches: when the forced full cannot complete, the flag persists and both plain-text and session exports exclude the symbol (with warning) in the same run and in subsequent runs until a successful publish clears it — including a subsequent **export-only** run (`--export-csv` / `--export-ts-csv` with no download), which must exclude the symbol with warning rather than bypassing the gate; ordinary failures of *other* symbols do not block their exports.
18. **Null-sidecar comparison semantics:** a null/unknown sidecar with details providing `Underlying` and no applicable refusal ⇒ forced full (lapse re-trigger); a missing-`Underlying` symbol's permanently-null sidecar ⇒ detection disabled, incremental proceeds, never a re-triggered full.

Live smoke test before rollout: one full `@NG` download into a scratch `data_dir`, twice back-to-back **while the market is closed** (or otherwise with no new bar closing between the runs — during market hours the second run legitimately contains newly closed bars, so byte-identity is unachievable by design; the alternative comparison truncates both outputs to the first run's last timestamp); outputs byte-identical; verify archive creation and sidecar contents.

## 9. Acceptance criteria

1. Two consecutive successful `--full` runs of the same symbol — with no intervening roll **and no new bar closing between the runs** (in practice: market closed, or comparison truncated to the first run's last timestamp) — produce byte-identical canonical stores.
2. A simulated roll (mocked generation change) never produces mixed-scale data **silently**: pre-walk detection forces full; mid-download roll (full path) discards staging; mid-walk roll (incremental path) triggers an immediate forced full in the same run. In the failure branches a mixed-tail store can survive — by design, since deletion is never the safe direction — but it is never *unflagged*: it carries `mixed_tail: true`, is excluded from all exports, cannot receive further appends, and surfaces as exit 1 or a loud skip until repaired. (The honest phrasing matters: "never in any surviving canonical store" is unfalsifiable-by-construction wrong — D13 refusals keep the previous store, so the guarantee is *flagged and contained*, not *nonexistent*.)
3. Killing the process at any point never leaves a torn canonical file: every canonical parquet is always a complete, valid file.
4. A failed download (network cut after N months) leaves the previous store byte-identical and resumable staging.
5. Migration of the production `data/` directory completes with archives created and sidecars present for every store.
6. The fact-3 stale-island scenario is impossible by construction and pinned by test.

## 10. Review-finding traceability

Round 1 (13 findings): Windows swap atomicity → D4/Step 5 item 4; empty-snapshot wipe → D5; migration story → section 6 + D6/D8; roll-detection laundering → D7/Step 7; final-bar ambiguity → D14; incremental unspecified → D15 + D4 incremental writes; staging placement → D11; forward-walk semantics → D16/D17/5.3; concurrency → D10; boundary pinning/validation/tests → 5.3/D13/section 8; single-file streaming → D12; step ordering → section 5 preamble; product/DX (resume, exit codes, sidecar collision, progress) → D8/D9/section 7/Step 8.

Round 2 (7 findings + 3 minor): partitioned boundary-bar loss → D12 (file-by-stamp, filter forbidden, integrity assertion); stale staging republish → D9 (attempt-bound manifest, completed runs never reused, publish deletes staging); copy-vs-rename contradiction → D6/Step 5 item 3 (single-file archives by copy, canonical never disappears); journal inside renamed tree → D11/Step 5 item 4 (journal in `data_dir/.journal/`); migration re-trigger loop → D8/section 6 item 4 (`last_refusal` anti-loop); dangling cross-references → repaired; stale lock blocking resume → D10. Minor: sidecar-non-null + details-field-missing → fail-safe forced full (D7); `--force-empty` semantics pinned (D5); label corrected (section 7).

Round 3 (11 findings): post-refusal lifecycle → D8 (`generation_status`, refusal sidecar contents pinned, `skipped-refused` outcome, config-hash+underlying matching, anti-loop scope widened to all forced-full triggers); `completed`-state transition → D9 (written post-validation pre-swap, reuse requires `in_progress`); staged-part durability → D9 (tmp+replace for parts, manifest-after-part ordering, part re-verified at resume); smoke-test/acceptance timing → section 8/9.1 scoped to no-new-bar-between-runs; remaining dangling reference → section 3.1 repointed to D6; test 5 wording → aligned with D5 removal semantics; first-download path → D1 (no-store routes to replacement path, torn stores included); manifest carried into canonical → D9 (manifest outside parts tree); lock mechanism → D10 (OS-level byte-range lock — stale locks impossible by construction, no `--break-lock`); per-interval cap → D13 item 1 (⌈44,640/interval⌉, pinned non-Minute caps); disk pre-flight arithmetic → D11 (3× single-file, 2× partitioned). Below-threshold notes also incorporated: daily-format parenthetical reworded (D12), config hash extended with storage_format/datetime_index (D9), roll-forward recovery pinned (Step 5 item 4), "is fetched by" phrasing (5.3), `archive_retention` wiring (Step 6 item 2).

Round 4 (3 findings + notes): `last_refusal` never cleared on success → D8 (any successful publish writes the sidecar without `last_refusal`; pinned in test 15); storeless-refusal contradiction → D8/section 7/D5 aligned (sidecar created even when absent; one refusing attempt then `skipped-refused`); weekly cap arithmetic → D13 item 1 (weekly ≤ 6 accounting for boundary straddling, T0 derives empirically). Notes incorporated: lockfile never deleted (D10), shared config-hash helper (D8), migration island-inflation clause (D13 item 3).

Round 5 (1 finding): mid-walk roll on the incremental path unprotected — appends publish per-partition immediately, so D7's discard-staging remedy was mechanically inapplicable and a generation flip mid-walk would have silently published a mixed-scale tail with exit 0. Fixed in D7 (before/after comparison extended to incremental walks, unconditionally; remedy pinned as immediate forced full in the same run — deferral rejected because the corrupted tail would survive a full update cycle and contaminate exports; no loop possible because the forced full is itself subject to the full-path rules), D15 (roll bullet), Step 7 item 3 (post-walk re-check; no same-generation sidecar write on mismatch), section 7 table (mid-walk roll row), test 17, acceptance criterion 2.

Round 6 (3 findings + notes): remedy failure branches still exported the mixed tail — `mixed_tail: true` sidecar flag (D8), written before the forced full starts (D7/Step 7 item 3), export gating keyed off the persistent flag for plain-text and session exports (Step 8 item 2 — ordinary failures do not block export, only mixed-tail contamination does), composite outcome labels (Step 8 item 1), section 7 row and test 17 extended; AC2 headline literally falsified by its own failure branches — reworded to the honest guarantee (never *silent*; surviving mixed stores are flagged, export-blocked, append-blocked); null-sidecar comparison semantics unpinned — D7 null-comparison rule (null/unknown + details-provided `Underlying` + no applicable refusal ⇒ forced full; details omitting the field ⇒ detection disabled, never a re-trigger) plus test 18. Notes incorporated: header finding count corrected; post-walk details-fetch failure pinned as hard error with no same-generation sidecar write (D7).

Round 7 (2 findings + notes): export-only runs (`--export-csv` / `--export-ts-csv`) bypass `_export_to_plain_text` — gate placement pinned at the shared export writers / `_setup_export` target resolution (Step 8 item 2), test 17 extended with an export-only run; refusal-write recipe silent about `mixed_tail` — D8 refusal lifecycle now pins flag preservation and the primary null/unknown clause for mixed-tail stores. Notes incorporated: Step 7 item 3 overstatement aligned with AC2; section 7 details-failure cell clarified for post-walk case; `failed_symbols` gate retention made explicit; `mixed_tail` conditioned on ≥ 1 appended bar (zero-append flip is uncontaminated); incremental path structurally blocked while the flag is set (append-blocking as mechanism, not emergent property).

Round 8: **APPROVE**, no blocking findings. Verified: repair-path enumeration complete (a mixed-tail symbol is always repairable — automatic re-trigger, `--force`, or `--full` — in every enumerated state; the structural append-block cannot interfere with repair); migration ordering, single-file assembly mechanics, crash windows, and all factual code references verified accurate against the codebase. Non-blocking notes left for the implementing team's awareness: Step 7 item 3 compresses the structural-block mechanism (D7 governs); section 7 mid-walk row doesn't repeat the zero-append flag condition (D7 governs); explicit `--full` vs. refusal-skip interaction deliberately defaults to the safe convergence on `--force`; the flag+detection-disabled corner no-ops loudly at export time; staged-part durability reads naturally as plural per D12; export gating does not extend to sidecar-absent unmigrated stores (out of scope, no regression); Minute cap exactness for phase-shifted grids is covered by T0's empirical derivation mandate; Steps 2–4 item 2 staging wording is full-path context; lock-conflict exception type naming is implementation detail.
