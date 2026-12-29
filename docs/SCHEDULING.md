# DQT Scheduling — running DQT without a person

> **Status:** operational guide. The code is the source of truth; this file
> shows how to hand DQT to a scheduler and how to read what comes back.
> Start at `docs/00-START-HERE.md`.

## The shape of the loop

DQT is a set of one-shot runs with a contract, not a daemon. A scheduler
(cron, Task Scheduler, systemd) starts the run; DQT reports through three
channels and exits:

- **Exit code** (the DQT-06 contract): `0` clean, `1` error/critical
  findings, `2` warning findings under `--fail-on warning`, `3`
  configuration error, `4` internal error.
- **Webhook alerts** (`actions` in each member's config), fired per run on
  the trigger ladder: `all`, `on_failure`, `on_critical_failure`, `warning`.
- **`/health/ready`**: the "did it run at all" channel. A scheduled job
  that dies silently leaves the newest run older than the configured
  window; an external monitor reading the endpoint sees the 503 and turns
  red. This is the channel that catches the scheduler dying, which no exit
  code can.

The scheduler owns the clock; DQT owns the answer.

## Recipes

### cron, daily (Linux)

```cron
17 3 * * * cd /opt/dqt && dqt fleet --config /etc/dqt/fleet.yaml --store /var/lib/dqt/runs.db >> /var/log/dqt-fleet.log 2>&1
```

### cron, every 15 minutes with the change gate

The gate lives in each member's config, not on the command line:

```yaml
# fleet.yaml
members:
  - pg-prod.yaml   # whose pipeline section carries:
                   #   only_if_changed: true
                   #   change_probe_column: id
```

```cron
*/15 * * * * cd /opt/dqt && dqt fleet --config /etc/dqt/fleet.yaml --store /var/lib/dqt/runs.db >> /var/log/dqt-fleet.log 2>&1
```

An unchanged database then costs one probe per table and one store row, not
a full profile. See "The change gate, honestly" below for what it assumes.

### Windows Task Scheduler

```powershell
schtasks /Create /TN "DQT fleet" /TR "dqt fleet --config C:\dqt\fleet.yaml --store C:\dqt\runs.db" /SC DAILY /ST 03:17
```

### systemd — one-shot

```ini
# /etc/systemd/system/dqt-fleet.service
[Unit]
Description=DQT fleet profile

[Service]
Type=oneshot
ExecStart=/usr/local/bin/dqt fleet --config /etc/dqt/fleet.yaml --store /var/lib/dqt/runs.db

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/dqt-fleet.timer
[Unit]
Description=Daily DQT fleet profile

[Timer]
OnCalendar=*-*-* 03:17:00
Persistent=true

[Install]
WantedBy=timers.target
```

### systemd — the native loop

```ini
[Service]
Type=simple
Restart=always
ExecStart=/usr/local/bin/dqt schedule --config /etc/dqt/fleet.yaml --interval 3600 --store /var/lib/dqt/runs.db
```

`dqt schedule` is the loop itself: run the fleet, report, sleep, repeat. It
never dies on a bad iteration — a schedule that quits on its first bad day
is a schedule nobody trusts — and Ctrl-C stops it between iterations,
gracefully. `--once` is what cron calls. A service manager restarts the
process when the machine or the process dies; the loop does not restart
itself, and should not: a loop that supervises itself supervises nothing.

## Reading what comes back

| Signal | Meaning | Action |
|---|---|---|
| exit 0 | Clean run (or a gated no-op) | Nothing |
| exit 1 / 2 | Findings at or above the threshold | The run's issues; the webhook already fired |
| exit 3 | Config or DSN wrong | Fix the member config |
| exit 4 | DQT broke inside a run | The run's report; its `stage_errors` names the stage |
| `/health/ready` 503 | The loop is not running | The scheduler, the machine, or the store |

## The change gate, honestly

`only_if_changed` plus `change_probe_column` compare `MAX(column)` per
table against the previous run's recorded probes (`run_table_probes` in
the store). What the gate knows:

- **The first run always profiles.** Absence of a previous probe is
  unknown, never "unchanged".
- **A scope change re-runs fully.** The stored probe set must match the
  current scope exactly; a table added or removed by the filters is a
  difference, not a match.
- **The column must be monotonic in what matters** — appending, or updating
  upward. A column that rewrites rows in place without moving upward
  answers the question wrongly. `id` and `created_at` are the safe
  answers; `updated_at` is safe only if it truly never moves downward.

What the gate costs: one probe per table per poll, and one run row plus one
HTML report per poll even when nothing changed — the store is the single
source of truth for "did the loop run", and a gate that hid itself from
`/health/ready` would reintroduce the silent failure it exists to catch.
Size the poll interval against that, not against the profile cost.

## What DQT deliberately does not do

No daemon inside the library, and no database triggers or event listeners:
a tool that watches the database itself cannot be trusted to report its own
death. The OS supervises the process; `/health/ready` supervises the loop;
the alerts carry the findings to a person. That division is the design.