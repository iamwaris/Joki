"""Example junk filter: keep Harvey from spending effort on companies that will never buy.

Copy to addons/junk_filter.py and fill in KEEP / VENDORS for your market.

  .venv/bin/python addons/junk_filter.py           # apply
  .venv/bin/python addons/junk_filter.py --dry     # show, change nothing
  .venv/bin/python addons/junk_filter.py --undo DOMAIN

Two hooks use it:
  - harvey/collectors/discover.py calls reason_for() on every new search hit,
    so junk never enters the database (set HARVEY_NO_LOCAL_JUNK=1 to skip);
  - notify_pending.py calls run() every 30 minutes for companies already there.
A company is excluded when it's a competitor/vendor (VENDORS), a job board,
staffing/recruiting firm, or a training/course/template site, unless its
domain is in KEEP. Excluding = its 'new' prospects become 'rejected' (no
verifier credits, no drafts) and the company is marked checked, so Scout and
the site reader skip it. Nothing is deleted; --undo puts it back.
Record: junk_excluded.json, log: junk_filter.log.
"""
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

HARVEY = Path(os.environ.get("HARVEY_HOME") or Path(__file__).resolve().parents[1])
DB = HARVEY / "data" / "harvey.db"
HERE = Path(__file__).parent
RECORD = HERE / "junk_excluded.json"
LOG = HERE / "junk_filter.log"
FAR = "2099-12-31 00:00:00"

# Real businesses your patterns would wrongly catch.
KEEP: set[str] = set()

# Competitors and vendors who sell what you sell (they show up in searches, never buy).
VENDORS: set[str] = set()

DOMAIN_RE = re.compile(
    r"job(?!shop)s?|career|hiring|staffing|recruit|talent|resume|salary|freelanc|remotejob"
    r"|training|courses?\.|tutorial|udemy|quizlet|studocu|simplilearn"
    r"|template|download|cdkey|keys\."
    r"|oraclecloud|selectminds|ultipro|workforcenow|dayforce|applicantpro", re.I)
# A company's own careers page ("careers.example.com") is the company, not a job board.
OWN_CAREERS = re.compile(r"^(careers?|jobs|recruiting|talents?)\.", re.I)
NAME_RE = re.compile(
    r"job board|job search|jobs in\b|job vacanc|job openings|career cent|\d[\d,]* \w+ jobs"
    r"|staffing|recruit(ing|ment|ers)\b|\btraining\b|\bcourses?\b|\btemplates?\b|salary", re.I)


def log(msg):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def load():
    try:
        return json.loads(RECORD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def reason_for(domain, name, industry="", mentions=False):
    """Why this company is junk, or "" to keep it."""
    d = (domain or "").lower().removeprefix("www.")
    if d in KEEP or any(d.endswith("." + k) for k in KEEP):
        return ""
    if d in VENDORS or any(d.endswith("." + v) for v in VENDORS):
        return "competitor/vendor"
    if not OWN_CAREERS.search(d) and DOMAIN_RE.search(d):
        return "jobs/training/template site (domain)"
    if name and NAME_RE.search(name):
        return "jobs/training/template site (name)"
    return ""


def run(dry=False):
    con = sqlite3.connect(DB, timeout=60)
    done = load()
    rows = con.execute("SELECT id, domain, name, industry FROM companies").fetchall()
    hits = []
    for cid, domain, name, industry in rows:
        if cid in done:
            continue
        r = reason_for(domain, name, industry)
        if r:
            hits.append((cid, domain, name, r))
    if dry:
        for h in hits:
            print(f"{h[1]:40} {(h[2] or '')[:35]:35} {h[3]}")
        print(len(hits), "would be excluded")
        return len(hits), 0
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rejected = 0
    for cid, domain, name, r in hits:
        pids = [p for (p,) in con.execute(
            "SELECT id FROM prospects WHERE company_id=? AND status='new'", (cid,))]
        con.executemany("UPDATE prospects SET status='rejected', updated_at=? WHERE id=?",
                        [(now, p) for p in pids])
        con.execute("UPDATE companies SET prospects_checked_at=?, "
                    "profile_checked_at=COALESCE(profile_checked_at, ?) WHERE id=?",
                    (FAR, now, cid))
        done[cid] = {"domain": domain, "reason": r, "prospects": pids, "day": now[:10]}
        rejected += len(pids)
    con.commit()
    con.close()
    RECORD.write_text(json.dumps(done, indent=0), encoding="utf-8")
    if hits:
        log(f"excluded {len(hits)} companies ({rejected} contacts set aside)")
    return len(hits), rejected


def undo(domain):
    done = load()
    con = sqlite3.connect(DB, timeout=60)
    n = 0
    for cid, info in list(done.items()):
        if info["domain"] == domain:
            con.executemany("UPDATE prospects SET status='new' WHERE id=? AND status='rejected'",
                            [(p,) for p in info["prospects"]])
            con.execute("UPDATE companies SET prospects_checked_at=NULL WHERE id=?", (cid,))
            del done[cid]
            n += 1
    con.commit()
    con.close()
    RECORD.write_text(json.dumps(done, indent=0), encoding="utf-8")
    print(f"restored {n} company record(s) for {domain}; add it to KEEP so it isn't excluded again")


if __name__ == "__main__":
    if "--undo" in sys.argv:
        undo(sys.argv[sys.argv.index("--undo") + 1])
    else:
        print(run(dry="--dry" in sys.argv))
