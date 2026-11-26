# What this fork adds

This is a fork of [Harvey](https://github.com/ethanplusai/harvey) (AGPL-3.0),
based on upstream commit `6b6a23a`. Upstream has moved on since then (it's now
called Sellbird), so compare before merging in either direction.

Start with [LEARNINGS.md](LEARNINGS.md): the lessons are worth more than the code.

## Code changes (marked `local:` in comments)

`git grep -n "local:" -- harvey tests` finds every one.

**Email finding and verification** (`harvey/integrations/email_finder.py`)
- Five more verifiers: MyEmailVerifier, Verifalia, NeverBounce, Abstract
  Email Reputation and Mailboxlayer (keys in `.env.example`), tried free-first:
  Reoon daily → MyEmailVerifier → Verifalia → Abstract → Mailboxlayer → Hunter
  → ZeroBounce → NeverBounce → Reoon paid credits (capped per day) → SMTP.
- A verifier that says it's out of credits, restricted or blocked is paused
  until local midnight (`data/verifier_pause.json`).
- Default-pattern guesses with no evidence aren't sent to a verifier
  (`VERIFY_DEFAULT_GUESSES`); a domain known to be catch-all returns `risky`
  without a call.
- DNS failures (timeouts, SERVFAIL) grade an address `guess`, not `invalid`,
  and aren't cached; a missing MX falls back to the domain's own A record.
- Hunter domain searches cache the company's email pattern.

**Scout** (`harvey/agents/scout.py`, `harvey/collectors/people.py`, `harvey/state.py`)
- The company's published inbox is collected and verified once, beside up to
  N named people; the writer only uses it when no named contact is deliverable.
- The backfill pool brings back companies with only guess/invalid addresses
  after `stale_days`, ordered by how much evidence their site gave.
- Optional daily re-check of guessed addresses (`REVERIFY_GUESSES_PER_DAY`, 0 = off).
- Discovery is skipped while more than 200 companies are waiting to be read.
- Testimonial and review blocks are ignored when reading team cards, and
  "Name - Other Name" or committee labels are no longer taken as people.

**Loop** (`harvey/main.py`)
- While sending is paused, Harvey keeps prospecting instead of writing drafts
  nobody can send.
- The "stalled" notice only pauses when there have also been zero deliverable
  prospects in 24 hours.
- API keys are masked in logs.
- While sending is paused, nothing was sent in 30 days and no conversation is
  open, Harvey doesn't sign in to the mailbox at all.
- Bigger batches: 20 companies / 50 prospects per cycle, 15-minute cycle timeout,
  backlog 60.

**Discovery** (`harvey/collectors/discover.py`)
- Optional junk-filter hook: `addons/junk_filter.py`, if present (see
  `addons/junk_filter.example.py`).

**Dashboard**
- Growth tab: contacts found vs. confirmed emails per day (`harvey/web/growth.js`,
  and a `valid` series in `/api/trend`).
- Setup and Settings know about the new verifier keys (presence only).

## Add-ons (`addons/`, outside Harvey's loop)

| File | What it does |
|---|---|
| `health_check.py` | Hourly check of Harvey's process, activity, DB, Claude, DNS, disk, scheduled tasks, mailbox sign-in, bounces (flags M365's `5.7.708`), and verifier balances. Writes `harvey/web/health.json`. |
| `notify_pending.py` | Every 30 min: emails you about hot leads, escalated replies, held emails and drafts to approve; runs the health check; auto-restarts Harvey on Windows. |
| `daily_report.py` | One-page HTML report each evening (`--preview` writes it to a file). |
| `run_harvey_hidden.py` | Windows launcher for Task Scheduler: no console window, never two copies. |
| `mac/install_mac_services.sh` | Same jobs on a Mac via launchd (`--remove` to undo). |
| `junk_filter.example.py` | Template for keeping job boards, training sites and competitors out. |

Settings for the add-ons are environment variables:

| Variable | Meaning |
|---|---|
| `HARVEY_HOME` | Harvey's folder (default: the folder above `addons/`) |
| `HARVEY_ALERT_EMAIL` | Your personal address for alerts and the daily report |
| `HARVEY_TZ_OFFSET` | Your UTC offset in hours for the report's days (e.g. `5`, `-5`) |
| `HARVEY_WARMUP_START` | Warmup start date `YYYY-MM-DD` for the report banner |
| `HARVEY_REPORT_NAME` | Name shown in the report header |

The alert and report senders use the Microsoft 365 provider; swap in your
provider class if you send through Gmail or SMTP. Create a file named
`HOLD_EMAILS` next to them to pause alerts and reports.

## Tests

New tests: `tests/test_local_free_verifier.py`, `test_local_more_verifiers.py`,
`test_local_abstract_verifier.py`, `test_inbox_idle_paused.py`. The full suite
passes on Windows except `test_the_writer_keeps_a_symlinked_config_a_symlink`,
which needs symlink permission.
