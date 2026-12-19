# Production migration to line ids, metric keys and metric themes (D-236 – D-243)

Rehearsed on a restore of the original (pre-migration) data: every step below ran from a clean
start, in about two minutes, and each second run changed nothing. Run it on the same
build that is deployed afterwards. Every one-time tool is deleted after the production run.

## Before
1. **Stop writers.** Pause the Gotham workers and the ratio engine, and keep admins from editing rows or mappings. Do not deploy yet: the old code cannot read the new data, and the new code cannot read the old.
2. **Back up the whole database** (`mongodump`, gzip). Row paths are changed and no collection keeps the old ones, so the dump is the only way back for rows. Restore it once on a scratch database and count the rows. The tools keep their own copy of what they change in charts, themes and mappings: `bi_charts_pre_sankey_ids`, `bi_charts_before_line_ids`, `bi_theme_before_metric_keys`, `concepts_standard_mapping_before_metric_key`.
3. **Unfreeze the frozen companies** (`freeze_states`, admin screen). A frozen company is skipped and listed, never written. Write down which they are.

## Run, in this order
Set `MONGO` to the production URI and `DB=normalize_data`. Every tool is a dry run until `--apply`; read the dry run first.

| # | Command (from) | What it does |
|---|---|---|
| 1 | `node scripts/sankey-repair/repair-missing-aliases.mjs --uri "$MONGO"` then `--apply` (backend) | Old concept names into row aliases. Skip when the dry run lists nothing to apply. |
| 2 | `node scripts/sankey-repair/convert-sankey-charts.mjs --uri "$MONGO"` then `--apply` (backend) | Old Sankey charts to node bindings. "0 convertible" means it is already done. Needs `mongodb` from the backend's `node_modules`. |
| 3 | `ratio-engine --mongo-uri "$MONGO" merge-mapping-labels` then `--apply` (ratio-engine) | One mapping per metric, with a `metric_key`. |
| 4 | `ratio-engine --mongo-uri "$MONGO" seed-mappings` | Adds the built-in metrics that are missing (never changes existing ones). |
| 5 | `node scripts/create-indexes.js` (admin_backend) | Unique `metric_key` index, `company_lines` indexes. Only after 3: a mapping without a key breaks the unique index. |
| 6 | `python -m gotham.interface.scripts.normalization.migrate_line_ids --report out.json` then `--apply --report out.json` (gotham) | Line ids, merges, one path per row, charts to lines. About 1.5 minutes. |
| 7 | `python -m gotham.interface.scripts.normalization.migrate_line_ids --verify` | Must print `OK`. Exit code 1 on any problem. |
| 8 | `python -m gotham.interface.scripts.normalization.migrate_theme_metrics` then `--apply` (gotham) | Themes from metric names to metric keys. It refuses to run before 3 and 4. |

Gotham tools read `MONGODB_URI` and `DATABASE_NAME`.

## After
1. Deploy gotham, calculations, ratio-engine, backend, admin_backend and both frontends together.
2. Start the workers, then run the engine once for everyone: `ratio-engine normalize --all`, `fundamental --all`, `market --all`.
3. Re-freeze the companies from "Before 3". Run 6 and 7 once more for any company that was frozen: unfreeze it, run `migrate_line_ids --apply --cik <cik>`, freeze it again.
4. Delete `migrate_line_ids.py`, `migrate_theme_metrics.py`, `merge-mapping-labels`, `scripts/sankey-repair`.

## What to expect (numbers from the rehearsal; production will differ a little)
- About 335,000 rows get a line id and 130,000 rows get a new path.
- About 2,000 charts are converted; the unconverted ones are deleted charts of the pre-binding format (about 120). They are kept, and the app has no old-format code: restoring one shows it empty.
- Sankey nodes that never had a row (about 340 live charts) wait for someone to pick a row; `--verify` prints the count. They had no row before the migration either.
- `rows_of_other_statements` are equity, segment and comprehensive income rows: lines cover income, balance sheet and cash flow only.
- Themes: about 80 are rewritten. Names that match no metric stay as they are and are listed (company segments such as "iPhone"); nothing is dropped.

## Rolling back
Before deploy: restore the dump (all collections of step 2). After deploy, new filings carry line ids, so a restore loses them; restore only if the deploy is rolled back too.
