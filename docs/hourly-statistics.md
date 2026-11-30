# Hourly Statistics: Rollout, Verification and Rollback

Audience: a Home Assistant owner who can install a HACS integration, open
**Settings**, and read entity attributes. No SQL or SSH is needed for the normal
path.

This runbook covers the selective hourly port in version **1.5.0**. It preserves
the existing statistic ids, all daily history and the authentication/keepalive
behaviour. It does **not** claim that PSE&G's real hourly contract has been proven:
the promotion gate exists precisely because the vendor's hourly start/end,
timezone and zero semantics are still unverified.

## What changes

- Recent polls request both an authoritative **daily** chart and an **hourly**
  chart for the same 14-day window.
- A closed New York calendar day is promoted from one daily row to hourly rows only
  when it is complete: exactly the expected 23/24/25 UTC hourly starts, every value
  finite (zero is data), both raw labels carrying an explicit timezone/offset and
  naming `[x, x+1h)`, and the hourly sum agreeing with the daily total within
  rounding tolerance. Date-only or bare wall-clock labels are
  `timestamp_semantics_unverified` and keep the daily fallback.
- The New York-midnight daily row is overwritten by the first hourly value in the
  same statistic id (`pseg:<meter_id>_energy_consumption` /
  `pseg:<meter_id>_energy_cost`). A promoted day is never downgraded by a later
  daily retry.
- Sensor history and `latest_*` values stay authoritative **daily**; hourly rows
  are for statistics and provenance only.
- One pending journal entry covers the complete mutation for **both** series,
  including daily corrections and their re-chained sums. Provenance commits only
  after both series and their cumulative sums are read back. An unfinished mutation
  is replayed idempotently before new work, and an unloaded entry retires its old
  coordinator so it cannot overwrite the new one.
- Manual `pseg.backfill_history` stays daily-only. A daily total that contradicts a
  promoted day is rejected for the whole import before any write, and logged.
- A chart redirect to the anonymous portal home is treated as a mode-specific
  authentication loss, never as a successful daily fallback.
- Cost stays an estimate (`kWh × configured rate`). Daily cost keeps cents; hourly
  cost keeps six decimals so 24 hours do not accumulate cent rounding.
- The connection status sensor shows `statistics_imports_enabled`; the consumption
  sensor shows `statistics_granularity`, `statistics_hourly_complete_days` and
  `statistics_hourly_incomplete_days`.

## Before you start

1. Home Assistant 2026.10.2 or newer, HACS installed, and the PSE&G entry currently
   **connected**.
2. A recent Home Assistant backup. This integration does not create or restore
   recorder backups; keep using your own backup/export process.
3. Know the statistic ids for the account you are changing. In **Developer Tools** >
   **Statistics**, search for `pseg:` and note the
   `..._energy_consumption` / `..._energy_cost` pair.
4. Do not start while a planned keepalive soak or other maintenance is still
   running.
5. Do not uninstall or downgrade the integration as part of this rollout.

## Rollout (repeatable)

1. In HACS, update **PSE&G Energy (NJ and Long Island)** to **1.5.0** (or install the
   reviewed build). Confirm the manifest shows `1.5.0`.
2. Restart Home Assistant when the maintenance window allows it.
3. Open **Settings** > **Devices & Services** > **PSE&G**. Confirm the entry is
   loaded and the Connection Status sensor reads **Connected**.
4. Open the consumption sensor and record these attributes:
   - `statistics_granularity`
   - `statistics_hourly_complete_days`
   - `statistics_hourly_incomplete_days`
   - `statistics_last_import`
5. Wait for one normal poll (the integration polls every 4 hours) or press the
   **Refresh** button.
6. Open **Settings** > **System** > **Logs**, filter for `pseg`, and read the line
   beginning `PSE&G hourly statistics:`. It reports how many days were promoted and
   the reasons any day was not.
7. Open **Settings** > **Dashboards** > **Energy** and inspect yesterday's
   electricity bars. A promoted day shows hourly detail; an unpromoted day keeps
   the daily total.
8. Confirm the statistic ids did not change. The Energy Dashboard configuration and
   all older history stay attached.

### Expected first result

- **`daily`** is the expected, safe result until the vendor's real hourly payload
  has been observed on an approved deployment. The existing daily statistics are
  imported exactly as before.
- **`mixed`** means some closed days validated and others did not. The reasons in
  the log identify the incomplete days.
- **`hourly`** means every closed day in that poll validated. This is evidence for
  the poll window, not permanent proof of the vendor contract.

## Verify a promoted day

1. In the consumption sensor attributes, confirm `statistics_granularity` is
   `hourly` or `mixed` and `statistics_last_import` is recent.
2. In the log, confirm the promoted count is greater than zero and there is no
   `rejected` line for the same poll.
3. In the Energy Dashboard, compare the day's total with the daily figure shown
   before promotion. The total should be unchanged within rounding; only its
   distribution across hours is new.
4. Check the cost statistic for the same day. Its day delta should be approximately
   `kWh × configured rate`; small differences are expected because the rate is an
   estimate and daily cost is stored in cents.
5. Confirm the day has hourly rows, not a daily row plus hourly rows. The promoted
   midnight row is the first hour's value, not the whole day's total.

### Optional advanced check

Home Assistant owns the recorder schema; it can change between releases. If you are
comfortable with SQLite, stop Home Assistant cleanly first and query a **copy** of
the recorder database. Do not edit the live database. The normal path above is
enough for acceptance.

## Rollback

Hourly statistics are not reversible by reinstalling the old 1.4.2 daily importer:
that importer would append a daily row beside the hourly rows or overwrite the first
hour, double-counting or corrupting the day. Use the supported stop instead.

1. Open **Settings** > **Devices & Services** > **PSE&G** > **Configure**.
2. Turn off **Import Long-Term Statistics** and save.
3. The entry reloads. Confirm the Connection Status sensor still reads **Connected**
   and its `statistics_imports_enabled` attribute is `false`.
4. Automatic, startup-deferred and manual statistics imports now stop. Sign-in, the
   credential-free 4-5 minute (portal) or 10-minute (Okta) keepalive probe, bounded
   cookie renewal and polling continue.
5. Leave the existing statistics untouched. They remain readable in the Energy
   Dashboard; they are simply no longer updated by this integration.
6. Restoring or editing recorder data is a separate operation. Use a verified
   private backup/export and Home Assistant's supported recorder recovery path. The
   integration does not provide a restore action and does not clear history.
7. To resume later, turn **Import Long-Term Statistics** back on. The next poll runs
   the pending-journal recovery first, then continues normal reconciliation.

### Pending journal

Before any recorder write, the exact rows for both series are saved to
`.storage/pseg.statistics.<entry_id>` and the coordinator waits for that save to
complete. Completion alone is not trusted: the exact snapshot is read back from the
Store path and validated. Recovery refuses to replay an in-memory mutation while a
physical save is outstanding, failed, stale or unreadable; it retries after the
bytes are durable. The journal is
cleared only after both series and their cumulative sums verify. If Home Assistant
stops between the two series or the commit wait times out, the next poll verifies
both series and either commits the provenance or replays the same rows. Do not
delete this file to "fix" a day; a repeated failure is a recorder problem, not a
reason to clear history.

Replay only accepts statistic ids it recognizes (`_energy_consumption`,
`_energy_cost`, `_electricity_return`). A journal naming anything else is refused
before any recorder write and stays pending; new imports wait behind it. The
same happens when a journal row is malformed: a start that is not an exact UTC
hour, a missing or non-finite value, rows out of order or before the journal's
first start. Every pending entry is checked before anything is read back or
written, so a bad entry never produces a half-replayed batch.

### Solar export statistic

Net-metered (solar) accounts also get `pseg:<meter_id>_electricity_return`:
energy returned to the grid in kWh, as its own cumulative series next to the
consumption and cost pair. It is reconciled after that pair under the same lock,
with its own rows, promoted days and journal entry, so a problem with export
never changes consumption or cost rows and never fails a poll (it is logged).
A manual backfill still reports an export failure; running it again repairs the
missing export rows without touching the consumption or cost rows already
written. A day without a proven export reading is left as a gap, never imported
as zero. Hourly export rows replace a day only under the same rules as
consumption (closed, complete, labels proven, total within tolerance of the
daily export).

Next to it, `pseg:<meter_id>_electricity_return_compensation` (USD, named
"PSE&G Electricity Return Compensation (Estimated)") values each export day.
The integration reconciles them together after consumption and cost. It uses
one journal from a common first day and replays an interrupted write before
the next import. Only series with changed rows enter the journal.

- For a day without compensation, use the stored cost divided by the stored kWh
  for the same New York day. Both series must have a midnight row or the complete
  hourly set, and both day totals must be positive. Read that snapshot under the entry lock
  after any pending journal is settled and before the same run writes
  consumption or cost, so a backfill that re-estimates cost at today's rate
  cannot change the rate used for those days. Any other day uses the configured
  price per kWh, read once per import (0 is allowed).
- Unchanged export keeps the exact stored compensation rows. An unchanged
  quantity promoted from daily to hourly keeps the stored dollar total. The
  integration splits the total across hours in proportion to kWh and allocates
  the rounding remainder at six decimals. A real kWh correction uses the day's
  stored dollars per stored kWh. A zero-export, zero-dollar day is priced like
  a new day if positive export arrives.
- If the stored export and compensation rows of a day do not line up (different
  starts, negative or missing values), the stored compensation is kept and the
  log says `PSE&G export compensation: N day(s) kept their stored estimate`.
  A compensation day whose export is missing keeps its rows while the export
  is repaired.
- A recorder read error while taking the rate snapshot stops the export family
  for that run (`Could not read the gross statistics that price export
  compensation`). Consumption and cost can still import.
- Portal cost evidence and the dollar figure on an incoming daily record are
  never used.

Each changed series re-chains every stored row from the import's first day,
including any newer rows outside the requested backfill. One fully hourly
731-day span fits under the 20,000-row journal limit. Two such series exceed
it. If the export mutation would exceed the limit, the integration reports
`Could not journal the export statistics mutation` before either export
series is written, with no pending export journal. Gross imports proceed
through their own journal and size check.

If the recorder already holds an export or compensation row that is not on an
exact UTC hour (for example one written by another tool in a half-hour time
zone) or has no state, no import can replace it. The integration then leaves
that day and every earlier day of both series in the import unchanged, imports
only the later days, and
logs `PSE&G export statistics: N day(s) hold stored rows that cannot be
replaced`. Nothing is left pending, so consumption and cost keep importing. The
integration never deletes recorder rows; to let those days import again, the
stray row has to be removed from the recorder by hand, after a backup.

To roll back solar statistics, pause imports as above, back up
the recorder and `.storage/pseg.statistics.<entry_id>`, and if **Download
diagnostics** shows `statistics.pending_recovery: true`, resume imports on the
current release until it reads `false` (the pending export rows are then
settled), pause again, and only then downgrade. Journal replay requires a
release that recognizes all IDs in the pending mutation. Leave the recorded
export and compensation rows in place and remove any Energy dashboard
selections if you stop using them. To correct or remove estimated compensation,
back up the recorder and scope the procedure to the compensation statistic ID.

## Troubleshooting

| Symptom | Meaning | Action |
|---|---|---|
| `statistics_granularity: daily` for several polls | The hourly chart was absent, daily-shaped, or did not validate | Keep the daily fallback; do not force hourly. Report sanitized logs if it persists. |
| `granularity_not_hourly` | The payload did not look hourly | Safe fallback; the vendor contract may not be honoured for this account. |
| `missing_hours` | A closed day lacked one or more usable hourly readings | Safe fallback. Check whether the portal published a partial day or conflicting readings for one meter and hour. |
| `sum_mismatch` | Hourly points did not add up to the daily total | Safe fallback; never force a promotion. |
| `label_mismatch` | A raw label contradicted the UTC hour | Safe fallback; the vendor timestamp semantics need review. |
| `timestamp_semantics_unverified` | Labels were date-only, bare wall-clock, or missing an explicit offset | Safe fallback; do not force hourly until aware start/end labels are observed. |
| `interval_end_mismatch` | An aware end label did not name `x + 1h` | Safe fallback; `x` may be an interval end. |
| `open_day` | Today's New York day is still open | Expected; it promotes on a later poll after midnight. |
| `no_daily_total` | No independent daily total was available | Safe fallback; the hourly rows are not authoritative alone. |
| `rejected before any statistics were written` | A daily total contradicts a promoted day | Nothing was written. Wait for a complete hourly poll, or use the kill switch and a backup. Do not hand-edit statistics. |
| `PSE&G gross statistics: ... stored rows that cannot be replaced` | The recorder holds a start outside the New York hourly grid or a missing state that the import cannot fill | Consumption and estimated cost through the affected day stay as stored. Later days can still import. |
| `Recorder did not commit ...` | The commit barrier timed out | The journal stays pending. Check recorder health; the next poll retries. If it repeats, disable imports. |
| `Conflicting daily readings from the portal ...` | The portal returned two different totals for one meter and day | Nothing was written. Wait for the portal to settle; see "Conflicting daily readings" below. |
| `hourly` shows 23 or 25 rows | A DST day | Expected: 23 hours in spring, 25 in fall, always at New York midnights. |

### Repeated hourly readings

For delivered and exported energy, identical readings repeated for the same
meter and hour count once. Every copy must support the interval before the day
can be promoted. Conflicting readings leave the hour unknown and the day uses
its daily total. Readings are compared before rounding, and readings from
different meters still add together.

### Date labels and fall-back DST

- Date-only labels (`MM/DD/YYYY`) from the vendor portal may be unpadded (for example `11/1/2026`). These are accepted when the parsed calendar date matches the expected interval.
- On the fall-back DST day (such as Nov 1, 2026), the vendor portal sends 24 wall-clock points (not 25) with both 1 AM hours merged into a single 01:00 point, so that day stays daily (`dst_ambiguous`) by design rather than guessing how to split the hour.

## Conflicting daily readings

Since the daily-reading validation was added, the integration refuses to guess
when the portal contradicts itself. This failure is rare, deliberately loud, and
safe.

### How to recognise it

- The **Connection Status** sensor (`sensor.pseg_connection_status`) reads
  `error` and its icon is a red octagon. `auth_required` stays `false`: this is
  a data problem, not a signed-out session.
- The consumption sensor keeps its last good values, and no new day appears in
  the Energy dashboard.
- In **Settings** > **System** > **Logs**, filter for `pseg`, and look for:

  `Transient error communicating with PSE&G: Conflicting daily readings from
  the portal for one meter and date; refusing to choose a value`

### Why it refuses to guess

The portal returned two **different** daily totals for the same meter and the
same New York calendar day in one response. Picking one of them, or adding them
together, would silently corrupt that day's kWh and cost and every cumulative
sum after it. The poll therefore fails as a transient error before anything is
written: no energy statistics row, no hourly row, no backfill import, no change
to the pending journal. The previous statistics stay exactly as they were.

### What to do

1. **Wait.** A conflicting response is usually the portal restating or
   half-publishing a day. Polling retries on the normal schedule (every four
   hours) and on the **Refresh data** button on the PSE&G device. The
   integration recovers by itself as soon as a response is consistent again.
2. **Check the PSE&G site** (`mysmartenergy.nj.pseg.com`) for that day. If the
   site itself shows one stable value, the next poll usually succeeds. Do not
   hand-edit, delete or re-create statistics to "fix" the day.
3. **Do not clear the integration, reinstall it, or press backfill repeatedly.**
   None of those change the portal's answer, and they are not needed for
   recovery.
4. **Sign in again only if the status becomes `auth_required`.** During a
   Remember-Me renewal the same daily data proves the account identity. Two
   consecutive conflicting responses can spend both renewal attempts, and the
   next expiry then asks you to reauthenticate. Use the normal reauth prompt;
   that is a sign-in, not a data repair.
5. **Confirm recovery.** The status returns to `connected`,
   `last_successful_update` advances, and **Download diagnostics** shows
   `coordinator.status: connected`, `statistics.last_import` with a newer
   timestamp and `statistics.pending_recovery: false`. `complete_days` and
   `incomplete_days` then describe the latest hourly evaluation again.

If the same log line keeps appearing for more than a day while the PSE&G site
shows a settled day, open an issue with the diagnostics file (it is already
redacted) and the log timestamp. Nothing has been lost or half-written while
the integration was refusing.

## Limits and guarantees

- The poll window is 14 days. Manual backfill remains daily and can cover up to two
  years.
- Promotion requires an independent daily total; point count alone is never enough.
- Cost is an estimate, never a PSE&G bill. Changing the rate affects future imports;
  it does not rewrite already promoted days through a daily-only retry.
- Portal-reported actual dollar cost (`UsageType: "3"`) is governed by the
  independent portal cost contract in `docs/portal-cost.md`. In v1.7.0, cost evidence
  is non-authoritative and isolated; it does not write to recorder statistics or
  alter the estimated cost series (`_energy_cost`). A zero observation in portal cost
  is valid data and is never replaced by an estimate.
- Statistic ids, metadata and the existing history are preserved. No history clear
  or reset is performed.
- Authentication, CAPTCHA handling and keepalive are unchanged by this migration.
  The separate auth hardening in the same release adds one bounded, cookie-only
  renewal on a typed portal expiry (see the README section "How background renewal
  works"); it never runs from a network error, a 5xx or a maintenance page.
  Its poll/keepalive budget survives ordinary reload and failed startup, and
  malformed budget metadata refuses renewal. A process or disk crash can lose a
  recent best-effort metadata save. Roll back auth alone to reviewed hourly base
  `2285845`, retaining all hourly rows, provenance and the pending journal; never
  restore the 1.4.2 daily importer after hourly writes.
- The vendor's real hourly start/end, timezone and zero semantics remain unverified
  until an approved live poll observes them. A `daily` result is the designed
  fallback, not a bug.
