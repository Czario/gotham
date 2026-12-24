# Production migration to line ids, metric keys and metric themes (D-236 – D-245)

Everything a new filing gets by itself has to be built once for the data that is already
there: line ids, charts, metric keys, themes, and the ratio engine's numbers. When a load
starts doing something new, add the step for the stored data to the table below.

Rehearsed on a restore of the original (pre-migration) data: every step below ran from a clean
start, in about two minutes, and each second run changed nothing. Run it on the same
build that is deployed afterwards. Every one-time tool is deleted after the production run.

## Before
1. **Stop writers.** Pause the Gotham workers and the ratio engine, and keep admins from editing rows or mappings. Do not deploy yet: the old code cannot read the new data, and the new code cannot read the old.
2. **Back up the whole database** (`mongodump`, gzip). Row paths are changed and no collection keeps the old ones, so the dump is the only way back for rows. Restore it once on a scratch database and count the rows. The tools keep their own copy of what they change in charts and themes: `bi_charts_pre_sankey_ids`, `bi_charts_before_line_ids`, `bi_theme_before_metric_keys`.
3. **Unfreeze the frozen companies** (`freeze_states`, admin screen). A frozen company is skipped and listed, never written. Write down which they are.

## Run, in this order
Export the connection variables once before running:
```bash
export MONGO="<production-mongodb-uri>"
export DB="normalize_data"
export MONGODB_URI="$MONGO"
export DATABASE_NAME="$DB"
export DB_NAME="$DB"
```
Every tool is a dry run until `--apply` (or `DRY_RUN=false` for `create-indexes.js`); read the dry run first.

| # | Command (from) | What it does |
|---|---|---|
| 1 | `node scripts/sankey-repair/repair-missing-aliases.mjs --uri "$MONGO" --db "$DB"` then `--apply` (backend) | Old concept names into row aliases. Skip when the dry run lists nothing to apply. |
| 2 | `node scripts/sankey-repair/convert-sankey-charts.mjs --uri "$MONGO" --db "$DB"` then `--apply` (backend) | Old Sankey charts to node bindings. "0 convertible" means it is already done. Needs `mongodb` from the backend's `node_modules`. |
| 3 | `python -m gotham.interface.scripts.normalization.migrate_line_ids --report out.json` then `--apply --report out.json` (gotham) | Assigns `line_id`s, converts legacy per-cadence `company_lines.merged_into` and row `merged_line_ids` into single-value `company_lines.merged_into` (`{"line_id", "by", "at"} | null`), copies all absorbed lines' `concepts` onto their surviving `company_lines.concepts`, breaks any opposite-cadence cycles, enforces unique paths, converts charts to lines, and `$unset`s `aliases`, `name_history`, `merged_line_ids`, `parent_path`, `parent_concept`, `parent_concept_id`, and `concept_id` from all `normalized_concepts_*` rows. Never deletes `company_lines` docs. About 1.5 minutes. |
| 4 | `python -m gotham.interface.scripts.normalization.migrate_line_ids --verify` | Must print `OK` (verifies every row has a valid `line_id`, `0` rows still carry `aliases`, `merged_line_ids`, `parent_path`, `parent_concept`, `parent_concept_id`, or `concept_id`, `0` `company_lines` docs have legacy per-cadence `merged_into`, and no `merged_into` chain has a cycle or missing target). Exit code 1 on any problem. |
| 5 | `python -m gotham.interface.scripts.normalization.give_metric_keys --report keys.json` then `--apply` (gotham) | The metric keys of the lines (D-244). Writes `company_lines.metrics` and `metric_reviews` (D-245). Keep `METRIC_LLM_SUGGEST` off. This script stays. |
| 6 | `python -m gotham.interface.scripts.normalization.migrate_theme_metrics` then `--apply` (gotham) | Themes from metric names to metric keys (reads `gotham.domain.metrics.catalog.METRICS` plus any legacy `concepts_standard_mapping` labels). |
| 6b | `python scripts/load_stock_splits.py` (stock_prices, with its `.env` on production) | `stock_splits`. Before 7, which uses the splits for Q4 share counts, and 8b. The engine needs it in 9 to value old prices with share counts on the same split basis. |
| 7 | Export all CIKs to `ciks.txt`, then run `main --file ciks.txt --cal-q4 --replace` (gotham) | Rebuilds Q4 values across all companies using Gotham's real Q4 engine (`mode=replace`), removing legacy full-year Q4 values and preserving genuine 8-K/6-K earnings rows. |
| 8 | Rename `concept_merge_aliases` to `merge_log` in MongoDB, then run `DRY_RUN=false node scripts/create-indexes.js` (admin_backend) | Creates indexes on `company_lines`, `metric_reviews`, `merge_log`, and all other collections once every collection exists. |
| 7b | `python -m gotham.interface.scripts.normalization.settle_breakdown_links --report links.json` then `--apply` (gotham) | `company_lines.breakdown_of` that names the wrong total (D-345). Needs the final paths of 3 and the Q4 values of 7. The report keeps each link as it was. |
| 8b | `python -m gotham.interface.scripts.normalization.adjust_stock_splits --report splits.json` then `--apply` (gotham) | `split_adjusted` beside every share figure (D-344). Needs 6b and 7. Read the count of `review` figures. Afterwards run it with `--apply` after every price update. |
| 9 | `ratio-engine --mongo-uri "$MONGO" --mongo-db "$DB" worker --once --force` (ratio-engine) | `standardized_financials`, ratios and valuations of every company from the metric keys. Compare, compare charts and ratios read these. Needs 5 and 7: it refuses a company without metric keys. Read the count of failed companies; it must be 0. |
| 10 | `ratio-engine --mongo-uri "$MONGO" --mongo-db "$DB" worker --once` | The check of 9: nothing is left to do, so it reports `0 fundamental ratio snapshots saved, 0 failed`. |

Do not let an old ratio engine run after 9. It takes the numbers back to the old tags within minutes, because it does not know the new `source_fingerprint`.

## After
1. Deploy gotham, calculations, ratio-engine, backend, admin_backend and both frontends together.
2. Start the workers.
3. Re-freeze the companies from "Before 3". A company that was still frozen during the run has none of this yet: unfreeze it, run steps **3, 5, 7, 7b, 8b, and 9** for that CIK (`migrate_line_ids --apply --cik <cik>`, `give_metric_keys --apply --cik <cik>`, `main --companies <cik> --cal-q4 --replace`, and `ratio-engine --mongo-uri "$MONGO" --mongo-db "$DB" pipeline --cik <cik> --skip-fetch --force`), then freeze it again.
4. Delete `migrate_line_ids.py`, `migrate_theme_metrics.py`, and `scripts/sankey-repair`; `$unset` any remaining `aliases`, `name_history`, `merged_line_ids`, `parent_path`, `parent_concept`, `parent_concept_id`, and `concept_id` on `normalized_concepts_annual` and `normalized_concepts_quarterly`; and drop the obsolete `concepts_standard_mapping`, `concept_aliases`, and `filings` collections from MongoDB.

## What to expect (numbers from the rehearsal; production will differ a little)
- About 335,000 rows get a line id and 130,000 rows get a new path.
- About 2,000 charts are converted; the unconverted ones are deleted charts of the pre-binding format (about 120). They are kept, and the app has no old-format code: restoring one shows it empty.
- Sankey nodes that never had a row (about 340 live charts) wait for someone to pick a row; `--verify` prints the count. They had no row before the migration either.
- `rows_of_other_statements` are equity, segment and comprehensive income rows: lines cover income, balance sheet and cash flow only.
- Themes: about 80 are rewritten. Names that match no metric stay as they are and are listed (company segments such as "iPhone"); nothing is dropped.

## Rolling back
Before deploy: restore the dump (all collections of step 2). After deploy, new filings carry line ids, so a restore loses them; restore only if the deploy is rolled back too.
