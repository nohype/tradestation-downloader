# Plans index

## Active plans

- `SNAPSHOT_CONSISTENCY_PLAN.md` — every store is a coherent vendor-generation
  snapshot: atomic replacement publishes, per-store sidecars (generation,
  refusals, `mixed_tail`, `cleared`), resumable staging, journaled directory
  swaps, archives, writer lock. Companion notes in
  `SNAPSHOT_CONSISTENCY_IMPLEMENTATION_NOTES.md`.

## Completed plans

Historical; describe changes, not current behaviour. See `README.md` and `CLAUDE.md` for current behaviour.

- `completed/ORDERS_MODE_PLAN.md` — orders mode: account order history to CSV. Implemented in 8cad200 and related feat commits.
- `completed/TDPRO_CONVERTER_PLAN.md` — orders-to-tdpro converter (TradingDiary Pro import). Implemented in d56a2a3 and 51e8025.
- `completed/SESSIONS_UTC_PLAN.md` — session bars exported in UTC with DST-correct local grids. Implemented in 43f73b9.
- `completed/CSV_DST_FIX_PLAN.md` — TradeStation ASCII export time basis: exchange-local default (changed from UTC), configurable. 89ad0a9 made UTC the default; a0abb82 changed it to exchange-local.
- `completed/INTERVAL_STORAGE_PLAN.md` — interval-keyed storage so non-1-minute bars get their own tagged stores. Implemented in 35d25b4.

`docs/plans/SESSIONS_PLAN.md` was removed as superseded in 7ee76d1 (recoverable from git history, e.g. commits ea51b3d and 43f73b9).
