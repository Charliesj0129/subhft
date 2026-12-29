# Research data inventory: method

This describes how the research data inventory is built. It holds no results. The inventory itself is kept outside the repository with the ledgers.

## Scope
- Data roots: the research data root, the official and archive data directories, the platform research data directories, and the run and evidence roots.
- Held-out windows are read for metadata only: file names, sizes, schema, and the date column.
- Sealed directories, credential files and environment files are never opened.

## Unit of the inventory
- One row per source, instrument, granularity, period and mark.
- Period buckets: before the discovery window, discovery, held-out by calendar year, and forward (after the last held-out day).
- Each row carries exactly one mark: seen, unseen or unknown.

## Counting trading days
1. Read only the date column of each file (a timestamp column is cast to a date).
2. Take the distinct dates. Dates outside every window get the pre-window or forward bucket.
3. For files named by day (npz, npy, json, zip), take the date from the file name.
4. Count distinct days per row. Do not count files.

## Marks
- seen: a ledger event, a run record, a config that assigns the day to a split, or a strategy that traded live on that day. Quote the path and line.
- unknown: any day without such evidence. A file's existence, a fetch record, or a parsed artifact alone is not evidence of seen.
- unseen: needs a positive reason, such as a ledger that lists the day as never read. Absence of a record is not enough.

## Clean days
- The clean days for the confirm zone are the days marked unseen, with a positive reason, in the forward window.
- If any unknown days sit in a window that could be used, state the count as a range from the known clean days to the known plus unknown days.

## Checks
- Schema and row counts come from file metadata.
- Each row's day list must sum to the file-level distinct-day count.
- Re-run the count after any source changes.

## Limits
- Remote databases and local databases that need credentials are not inventoried.
- Live-trading records are not inspected unless a source is named.

## State on 2026-12-26

- Every period carries a mark. No day has a positive reason to be marked unseen, so the confirm zone has 0 known clean days in the data that exists; it must start with trading days after 2026-12-24.
- An upper bound that counts the unknown days is not computed: the rows hold day counts, not day lists, so days shared by several sources cannot be removed.
- Building the inventory exposed fields of one trial result by mistake. The trial family is marked seen in the inventory.
