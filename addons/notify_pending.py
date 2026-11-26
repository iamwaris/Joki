"""Email the owner when Harvey has something waiting on them.

Runs every 30 minutes (Windows Task Scheduler, or cron on a Mac:
*/30 * * * * cd ~/Harvey && .venv/bin/python ~/Harvey/addons/notify_pending.py). Reads Harvey's SQLite DB
(read-only) and, only when something NEW needs attention, sends one summary
email from the Harvey mailbox to the owner's personal address.

Urgent (emailed on the next run): hot leads (interested / booking-stage
replies), replies escalated to a human, emails autopilot held for review.
Routine (batched, at most every ROUTINE_HOURS): drafts waiting for approval.

Never includes the dashboard token. Sends nothing to prospects.
"""
import asyncio
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import os
# Harvey's folder: HARVEY_HOME if set, else the folder above addons/.
HARVEY = Path(os.environ.get("HARVEY_HOME") or Path(__file__).resolve().parents[1])
# Where alerts go: your personal address (not the Harvey mailbox).
OWNER = os.environ.get("HARVEY_ALERT_EMAIL", "")
STATE_FILE = Path(__file__).with_name("notify_state.json")
LOG_FILE = Path(__file__).with_name("notify.log")
ROUTINE_HOURS = 6
HELD_PREFIX = "held for your review: "
HOT_STAGES = ("presenting", "negotiating", "closing")

sys.path.insert(0, str(HARVEY))


def log(msg: str):
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"seen": [], "last_routine": 0}


def collect(db: Path) -> dict:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row

    def who(pid):
        r = c.execute("select first_name, last_name, company, title from prospects where id=?",
                      (pid,)).fetchone()
        if not r:
            return "unknown contact"
        name = " ".join(x for x in (r["first_name"], r["last_name"]) if x) or "(no name)"
        return f"{name}, {r['title'] or ''} at {r['company'] or ''}".replace(",  at", " at")

    def last_inbound(thread_json):
        try:
            thread = json.loads(thread_json or "[]")
        except ValueError:
            return ""
        for m in reversed(thread):
            role = str(m.get("sender") or m.get("role") or "").lower()
            if role in ("prospect", "inbound", "them", "user"):
                text = str(m.get("content") or m.get("text") or m.get("body") or "")
                return " ".join(text.split())[:300]
        return ""

    hot, escalated = [], []
    for r in c.execute("select id, prospect_id, intent, stage, status, thread_json, updated_at "
                       "from conversations"):
        item = {"key": f"conv:{r['id']}:{r['updated_at']}", "who": who(r["prospect_id"]),
                "stage": r["stage"], "intent": r["intent"], "said": last_inbound(r["thread_json"])}
        if r["status"] == "needs_human":
            escalated.append(item)
        elif r["status"] not in ("closed",) and (r["intent"] == "interested"
                                                  or r["stage"] in HOT_STAGES):
            hot.append(item)

    held, drafts = [], []
    for r in c.execute("select id, prospect_id, kind, step, subject, error, created_at from outbox "
                       "where status='pending_review'"):
        item = {"key": f"out:{r['id']}", "who": who(r["prospect_id"]),
                "subject": r["subject"] or "", "kind": r["kind"] or "", "step": r["step"]}
        if (r["error"] or "").startswith(HELD_PREFIX):
            item["why"] = r["error"][len(HELD_PREFIX):][:200]
            held.append(item)
        else:
            drafts.append(item)

    paused = c.execute("select value from settings where key='sending_paused'").fetchone() \
        if c.execute("select name from sqlite_master where name='settings'").fetchone() else None
    c.close()
    return {"hot": hot, "escalated": escalated, "held": held, "drafts": drafts,
            "paused": bool(paused and paused[0] not in ("", "0", "false", "null", None))}


def compose(d: dict) -> tuple[str, str]:
    lines = []
    if d.get("health"):
        lines.append("SOMETHING STOPPED WORKING (routine check):")
        lines += [f"  - {h}" for h in d["health"]]
        lines.append("  Ask Claude in the Harvey folder to look at it.")
        lines.append("")
    if d["hot"]:
        lines.append(f"HOT LEADS ({len(d['hot'])}) - reply or approve Harvey's answer soon:")
        for h in d["hot"]:
            lines.append(f"  - {h['who']}  [stage: {h['stage']}]")
            if h["said"]:
                lines.append(f"      They said: \"{h['said']}\"")
        lines.append("")
    if d["escalated"]:
        lines.append(f"NEEDS YOU PERSONALLY ({len(d['escalated'])}) - Harvey will not reply to these:")
        for e in d["escalated"]:
            lines.append(f"  - {e['who']}")
            if e["said"]:
                lines.append(f"      They said: \"{e['said']}\"")
        lines.append("")
    if d["held"]:
        lines.append(f"HELD FOR REVIEW ({len(d['held'])}) - autopilot stopped these, please check:")
        for h in d["held"]:
            lines.append(f"  - To {h['who']}: \"{h['subject']}\"  (why: {h.get('why', '')})")
        lines.append("")
    if d["drafts"]:
        lines.append(f"WAITING FOR YOUR APPROVAL: {len(d['drafts'])} email(s) in the Outbox.")
        for x in d["drafts"][:10]:
            lines.append(f"  - To {x['who']}: \"{x['subject']}\"")
        if len(d["drafts"]) > 10:
            lines.append(f"  ... and {len(d['drafts']) - 10} more")
        lines.append("")
    if d["paused"]:
        lines.append("Note: sending is PAUSED, so approved emails will not go out yet.")
        lines.append("")
    lines += ["Open the dashboard on the Harvey computer: in the Harvey folder run",
              "  harvey dashboard --url",
              "and go to Today / Outbox / Conversations.",
              "",
              "- Harvey (automatic alert)"]
    parts = []
    if d.get("health"):
        parts.append(f"{len(d['health'])} problem(s)")
    if d["hot"]:
        parts.append(f"{len(d['hot'])} hot lead(s)")
    if d["escalated"]:
        parts.append(f"{len(d['escalated'])} need you")
    if d["held"]:
        parts.append(f"{len(d['held'])} held")
    if d["drafts"]:
        parts.append(f"{len(d['drafts'])} to approve")
    return "Harvey: " + ", ".join(parts), "\n".join(lines)


async def send(subject: str, body: str) -> bool:
    os.chdir(HARVEY)
    from harvey.config import load_config, load_env
    # Written for the Microsoft 365 provider; swap in your provider class if you use Gmail/SMTP.
    from harvey.integrations.microsoft import MicrosoftProvider
    provider = MicrosoftProvider(load_config(), load_env())
    result = await provider.send_email(OWNER, subject, body)
    if not result.ok:
        log(f"send failed: {result.error}")
    return result.ok


HEALTH_MINUTES = 55


def run_health(state: dict) -> list:
    """Hourly service check (health_check.py). Returns failures not alerted before."""
    if time.time() - state.get("last_health", 0) < HEALTH_MINUTES * 60:
        return []
    state["last_health"] = time.time()
    try:
        sys.path.insert(0, str(Path(__file__).parent))
        import health_check
        data = health_check.main()
    except Exception as e:
        log(f"health check error: {type(e).__name__}: {e}")
        return []
    fails = [f"{r['name']}: {r['detail']}" for r in data["items"] if r["status"] == "fail"]
    new = [f for f in fails if f.split(":")[0] not in state.get("health_alerted", [])]
    state["health_alerted"] = [f.split(":")[0] for f in fails]  # alert again only after it recovers
    return new


KEEP_STOPPED = Path(__file__).with_name("KEEP_HARVEY_STOPPED")


def restart_if_down() -> str | None:
    """If Harvey's loop isn't running, start it
    again through the "Harvey Run" task (its launcher never starts a second
    copy). Windows only. Create the file KEEP_HARVEY_STOPPED next to this
    script to keep Harvey stopped on purpose. Returns a note for the alert."""
    if os.name != "nt" or KEEP_STOPPED.exists():
        return None
    try:
        sys.path.insert(0, str(Path(__file__).parent))
        import health_check
        if health_check.check_harvey_process()["status"] == "ok":
            return None
        import subprocess
        r = subprocess.run(["schtasks", "/Run", "/TN", "Harvey Run"], capture_output=True, text=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        time.sleep(15)  # let the launcher appear before the health check looks
        ok = health_check.check_harvey_process()["status"] == "ok"
    except Exception as e:
        log(f"auto-restart error: {type(e).__name__}: {e}")
        return f"Harvey restart: Harvey had stopped and the automatic restart failed ({type(e).__name__})."
    log(f"auto-restart: Harvey was down; schtasks rc={r.returncode}; running now={ok}")
    if ok:
        return f"Harvey restart: Harvey had stopped; it was restarted automatically at {datetime.now():%H:%M}."
    return "Harvey restart: Harvey had stopped and the automatic restart did not bring it back. Ask Claude to look."


def main():
    test = "--test" in sys.argv
    if not OWNER:
        log("HARVEY_ALERT_EMAIL is not set; nothing to send to.")
        return
    d = collect(HARVEY / "data" / "harvey.db")
    state = load_state()
    restarted = restart_if_down()
    health_new = run_health(state)
    if restarted:
        health_new = [restarted] + [f for f in health_new if not f.startswith("Harvey running")]
    try:  # optional: your own junk rules (see junk_filter.example.py)
        import junk_filter
        junk_filter.run()
    except ImportError:
        pass
    except Exception as e:
        log(f"junk filter failed: {type(e).__name__}: {e}")
    if health_new:
        d["health"] = health_new
    STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    seen = set(state.get("seen", []))
    urgent_new = [x for k in ("hot", "escalated", "held") for x in d[k] if x["key"] not in seen]
    drafts_new = [x for x in d["drafts"] if x["key"] not in seen]
    routine_due = drafts_new and time.time() - state.get("last_routine", 0) >= ROUTINE_HOURS * 3600

    if not test and not urgent_new and not routine_due and not d.get("health"):
        log(f"nothing new (hot={len(d['hot'])} esc={len(d['escalated'])} "
            f"held={len(d['held'])} drafts={len(d['drafts'])})")
        return
    subject, body = compose(d)
    if Path(__file__).with_name("HOLD_EMAILS").exists():  # create HOLD_EMAILS next to this script to pause alerts
        log(f"held (HOLD_EMAILS): {subject}")
        return
    if test:
        subject = "Harvey alerts are set up (test)"
        body = ("This is a test. From now on you'll get an email here when Harvey has a hot "
                "lead, a reply that needs you, an email held for review, or drafts waiting "
                "for approval (batched, at most every 6 hours).\n\nCurrent state:\n\n" + body)
    if asyncio.run(send(subject, body)):
        all_keys = [x["key"] for k in ("hot", "escalated", "held", "drafts") for x in d[k]]
        state["seen"] = sorted(seen | set(all_keys))[-2000:]
        if drafts_new or test:
            state["last_routine"] = time.time()
        STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        log(f"sent: {subject}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never crash the scheduler silently
        log(f"error: {type(e).__name__}: {e}")
        raise
