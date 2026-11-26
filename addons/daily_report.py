"""Daily visual progress report for Harvey, emailed to the owner.

Runs once a day (Windows Task Scheduler "Harvey Daily Report", or cron on a Mac:
0 21 * * * cd ~/Harvey && .venv/bin/python ~/Harvey/addons/daily_report.py).
Reads Harvey's SQLite DB read-only and sends one HTML email from the Harvey
mailbox to the owner's personal address. Sends nothing to prospects and never
includes the dashboard token.

  --test     send now with "(test)" in the subject
  --preview  write report_preview.html next to this script, send nothing
"""
import asyncio
import html
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Harvey's folder: HARVEY_HOME if set, else the folder above addons/.
HARVEY = Path(os.environ.get("HARVEY_HOME") or Path(__file__).resolve().parents[1])
OWNER = os.environ.get("HARVEY_ALERT_EMAIL", "")   # your personal address
LOG_FILE = Path(__file__).with_name("report.log")
DAYS = 14                       # history shown in the charts
TZ_HOURS = float(os.environ.get("HARVEY_TZ_OFFSET", "0"))   # your UTC offset in hours, e.g. 5 or -5
LOCAL = timezone(timedelta(hours=TZ_HOURS))
# Warmup start (YYYY-MM-DD); first sends are allowed 14 days later. Empty = no warmup banner.
_ws = os.environ.get("HARVEY_WARMUP_START", "")
WARMUP_START = date.fromisoformat(_ws) if _ws else None
FIRST_SEND = WARMUP_START + timedelta(days=14) if WARMUP_START else None
BRAND = os.environ.get("HARVEY_REPORT_NAME", "Harvey")
HOT_STAGES = ("presenting", "negotiating", "closing")

sys.path.insert(0, str(HARVEY))

# colours (inline styles only: email clients drop <style> blocks and scripts)
INK, MUTED, LINE, CARD, BG = "#1f2328", "#656d76", "#d8dee4", "#ffffff", "#f3f4f6"
ACCENT, GOOD, WARN, BAD = "#2563eb", "#15803d", "#b45309", "#b91c1c"


def log(msg: str):
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def local_day_sql(col: str) -> str:
    # DB timestamps are UTC (CURRENT_TIMESTAMP); bucket them by your local date
    return f"date({col}, '{TZ_HOURS:+g} hours')"


def collect() -> dict:
    c = sqlite3.connect(f"file:{HARVEY / 'data' / 'harvey.db'}?mode=ro", uri=True)
    one = lambda q, *a: (c.execute(q, a).fetchone() or [0])[0] or 0
    today = datetime.now(LOCAL).date()
    days = [today - timedelta(days=i) for i in range(DAYS - 1, -1, -1)]
    since = days[0].isoformat()

    def per_day(q: str) -> dict:
        return {d: n for d, n in c.execute(q, (since,)).fetchall()}

    series = {
        "Companies found": per_day(f"select {local_day_sql('created_at')} d, count(*) from companies "
                                   f"where d >= ? group by d"),
        "Companies researched": per_day(f"select {local_day_sql('observed_at')} d, count(distinct company_id) "
                                 f"from observations where d >= ? group by d"),
        "Contacts found": per_day(f"select {local_day_sql('created_at')} d, count(*) from prospects "
                                  f"where d >= ? group by d"),
        "Emails drafted": per_day(f"select {local_day_sql('created_at')} d, count(*) from outbox "
                                  f"where d >= ? group by d"),
        "Emails sent": per_day(f"select {local_day_sql('sent_at')} d, count(*) from outbox "
                               f"where sent_at is not null and d >= ? group by d"),
        "Replies": per_day(f"select {local_day_sql('created_at')} d, count(*) from conversations "
                           f"where d >= ? group by d"),
    }
    email_status = dict(c.execute("select coalesce(email_status,'none'), count(*) from prospects "
                                  "group by 1").fetchall())
    hot = one("select count(*) from conversations where status != 'closed' and "
              "(intent = 'interested' or stage in (?,?,?))", *HOT_STAGES)
    needs_you = one("select count(*) from conversations where status = 'needs_human'")
    paused = one("select value from settings where key = 'sending_paused'")
    claude_today = one(f"select count(*) from usage_events where {local_day_sql('created_at')} = ?",
                       today.isoformat())
    totals = {
        "companies": one("select count(*) from companies"),
        "websites_read": one("select count(*) from companies where profile_checked_at is not null"),
        "contacts": one("select count(*) from prospects"),
        "sendable": email_status.get("verified", 0),
        "awaiting_approval": one("select count(*) from outbox where status = 'pending_review'"),
        "approved": one("select count(*) from outbox where status = 'approved'"),
        "sent": one("select count(*) from outbox where status = 'sent'"),
        "replies": one("select count(*) from conversations"),
        "hot": hot, "needs_you": needs_you,
    }
    by_industry = c.execute("select coalesce(nullif(industry,''),'other'), count(*) from prospects "
                            "group by 1 order by 2 desc limit 8").fetchall()
    c.close()
    return {"today": today, "days": days, "series": series, "email_status": email_status,
            "totals": totals, "paused": bool(paused and str(paused) not in ("0", "false", "")),
            "claude_today": claude_today, "by_industry": by_industry}


# ── HTML pieces ──

def esc(s) -> str:
    return html.escape(str(s))


def stat(label: str, value, note: str = "", color: str = INK) -> str:
    return (f'<td width="25%" style="padding:6px;vertical-align:top">'
            f'<div style="background:{CARD};border:1px solid {LINE};border-radius:8px;padding:12px">'
            f'<div style="font-size:12px;color:{MUTED}">{esc(label)}</div>'
            f'<div style="font-size:26px;font-weight:700;color:{color};line-height:1.2">{esc(value)}</div>'
            f'<div style="font-size:11px;color:{MUTED}">{esc(note)}</div></div></td>')


def bar_row(label: str, value: int, top: int, color: str, right: str = "") -> str:
    pct = 0 if not top else max(2 if value else 0, round(value * 100 / top))
    return (f'<tr><td style="font-size:12px;color:{INK};padding:3px 8px 3px 0;white-space:nowrap" width="110">{esc(label)}</td>'
            f'<td style="padding:3px 0"><table width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td width="{pct}%" style="background:{color};height:14px;border-radius:3px;font-size:0">&nbsp;</td>'
            f'<td width="{100 - pct}%" style="font-size:0">&nbsp;</td></tr></table></td>'
            f'<td style="font-size:12px;color:{MUTED};padding:3px 0 3px 8px;text-align:right;white-space:nowrap" width="60">{esc(right or value)}</td></tr>')


def section(title: str, inner: str, subtitle: str = "") -> str:
    sub = f'<div style="font-size:12px;color:{MUTED};margin-top:2px">{esc(subtitle)}</div>' if subtitle else ""
    return (f'<div style="background:{CARD};border:1px solid {LINE};border-radius:8px;padding:16px;margin:12px 6px">'
            f'<div style="font-size:15px;font-weight:700;color:{INK}">{esc(title)}</div>{sub}'
            f'<div style="margin-top:10px">{inner}</div></div>')


def daily_chart(name: str, data: dict, days: list, color: str) -> str:
    vals = [data.get(d.isoformat(), 0) for d in days]
    top = max(vals) or 1
    cells = []
    for d, v in zip(days, vals):
        h = 0 if not v else max(3, round(v * 60 / top))
        cells.append(
            f'<td style="vertical-align:bottom;text-align:center;padding:0 2px" width="{100 // len(days)}%">'
            f'<div style="font-size:10px;color:{MUTED}">{v if v else ""}</div>'
            f'<div style="background:{color if v else LINE};height:{h or 2}px;border-radius:2px 2px 0 0;font-size:0">&nbsp;</div></td>')
    labels = "".join(f'<td style="font-size:9px;color:{MUTED};text-align:center;padding-top:3px">'
                     f'{d.day if (i % 2 == 0 or i == len(days) - 1) else ""}</td>'
                     for i, d in enumerate(days))
    return (f'<div style="font-size:12px;color:{INK};margin:10px 0 4px">{esc(name)} '
            f'<span style="color:{MUTED}">· today {vals[-1]} · {DAYS}-day total {sum(vals)}</span></div>'
            f'<table width="100%" cellpadding="0" cellspacing="0" style="height:80px"><tr>{"".join(cells)}</tr>'
            f'<tr>{labels}</tr></table>')


def health_section() -> str:
    """Latest routine check (health_check.py writes harvey/web/health.json hourly)."""
    import json
    try:
        h = json.loads((HARVEY / "harvey" / "web" / "health.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    colour = {"ok": GOOD, "warn": WARN, "fail": BAD}
    word = {"ok": "Working", "warn": "Check", "fail": "Problem"}
    items = sorted(h.get("items", []), key=lambda r: {"fail": 0, "warn": 1, "ok": 2}[r["status"]])
    bad = [r for r in items if r["status"] != "ok"]
    rows = "".join(
        f'<tr><td style="padding:3px 8px 3px 0;font-size:12px;color:{colour[r["status"]]};font-weight:700;white-space:nowrap">{word[r["status"]]}</td>'
        f'<td style="padding:3px 8px 3px 0;font-size:12px;white-space:nowrap">{esc(r["name"])}</td>'
        f'<td style="padding:3px 0;font-size:12px;color:{MUTED}">{esc(r["detail"])}</td></tr>' for r in bad)
    s = h.get("summary", {})
    head = (f'{s.get("ok", 0)} working, {s.get("warn", 0)} to check, {s.get("fail", 0)} problem(s). '
            f'Checked {h.get("checked_at", "")}.')
    inner = (f"<table cellpadding='0' cellspacing='0'>{rows}</table>" if bad
             else f'<div style="font-size:13px;color:{GOOD}">Everything is working.</div>')
    return section("Routine check of all services", inner, head)


def build(d: dict) -> tuple[str, str]:
    t, today = d["totals"], d["today"]
    warm_day = (today - WARMUP_START).days + 1 if WARMUP_START else 0
    to_send = (FIRST_SEND - today).days if FIRST_SEND else 0
    s_today = {k: v.get(today.isoformat(), 0) for k, v in d["series"].items()}

    if t["hot"] or t["needs_you"]:
        banner_color, banner = BAD, (f"{t['hot']} hot lead(s) and {t['needs_you']} reply(ies) need you. "
                                     "Open the dashboard: Conversations.")
    elif to_send > 0:
        banner_color, banner = ACCENT, (f"Warmup day {warm_day} of 14. First emails can go out on "
                                        f"{FIRST_SEND:%a %d %b} ({to_send} day(s) to go). Sending is paused until you approve.")
    elif d["paused"]:
        banner_color, banner = WARN, ("Warmup is done, but sending is still PAUSED. Approve the first batch "
                                      "in the Outbox and tell Claude to resume sending.")
    else:
        banner_color, banner = GOOD, "Sending is live. Harvey sends approved emails inside the daily limit."

    kpis = ("<table width='100%' cellpadding='0' cellspacing='0'><tr>"
            + stat("Companies", f"{t['companies']:,}", f"+{s_today['Companies found']} today")
            + stat("Contacts", t["contacts"], f"+{s_today['Contacts found']} today")
            + stat("Drafts to approve", t["awaiting_approval"], f"+{s_today['Emails drafted']} today", ACCENT)
            + stat("Sent", t["sent"], f"+{s_today['Emails sent']} today")
            + "</tr><tr>"
            + stat("Replies", t["replies"], f"+{s_today['Replies']} today")
            + stat("Hot leads", t["hot"], "interested / booking", BAD if t["hot"] else INK)
            + stat("Need you", t["needs_you"], "Harvey won't answer", BAD if t["needs_you"] else INK)
            + stat("Websites read", f"{t['websites_read']:,}", f"+{s_today["Companies researched"]} today")
            + "</tr></table>")

    # funnel
    stages = [("Companies", t["companies"]), ("Websites read", t["websites_read"]),
              ("Contacts", t["contacts"]), ("Confirmed email", t["sendable"]),
              ("Drafted", t["awaiting_approval"] + t["approved"] + t["sent"]),
              ("Sent", t["sent"]), ("Replies", t["replies"]), ("Hot leads", t["hot"])]
    top = stages[0][1] or 1
    funnel = "<table width='100%' cellpadding='0' cellspacing='0'>" + "".join(
        bar_row(n, v, top, ACCENT, f"{v:,}") for n, v in stages) + "</table>"
    funnel_note = "Bars are to scale, so the small stages look tiny next to the company list."

    # email quality
    es = d["email_status"]
    qual_rows = [("Confirmed", es.get("verified", 0), GOOD), ("Catch-all", es.get("risky", 0), WARN),
                 ("Unconfirmed", es.get("guess", 0), MUTED), ("Not real", es.get("invalid", 0), BAD)]
    qtop = max(v for _, v, _ in qual_rows) or 1
    quality = "<table width='100%' cellpadding='0' cellspacing='0'>" + "".join(
        bar_row(n, v, qtop, col) for n, v, col in qual_rows) + "</table>"

    # industries
    itop = max((n for _, n in d["by_industry"]), default=1) or 1
    industries = "<table width='100%' cellpadding='0' cellspacing='0'>" + "".join(
        bar_row(name, n, itop, "#7c3aed") for name, n in d["by_industry"]) + "</table>"

    charts = "".join(daily_chart(name, d["series"][name], d["days"], col) for name, col in [
        ("Companies researched", "#0891b2"), ("Contacts found", GOOD), ("Emails drafted", ACCENT),
        ("Emails sent", "#7c3aed"), ("Replies", BAD)])

    body = (
        f'<div style="background:{BG};padding:16px 10px;font-family:Segoe UI,Helvetica,Arial,sans-serif;color:{INK}">'
        f'<div style="max-width:640px;margin:0 auto">'
        f'<div style="padding:0 6px"><div style="font-size:20px;font-weight:700">Harvey daily report</div>'
        f'<div style="font-size:13px;color:{MUTED}">{esc(BRAND)} · {today:%A %d %B %Y}</div></div>'
        f'<div style="background:{banner_color};color:#fff;border-radius:8px;padding:12px 14px;margin:12px 6px;font-size:13px">{esc(banner)}</div>'
        f'{kpis}'
        + section("Last 14 days", charts, "Each bar is one day (your local time). The number under it is the date.")
        + section("Pipeline", funnel, funnel_note)
        + section("Contact emails", quality, "Only confirmed addresses are emailed. Catch-all ones are skipped by your safety setting.")
        + section("Contacts by industry", industries)
        + health_section()
        + f'<div style="font-size:11px;color:{MUTED};padding:8px 6px;line-height:1.5">'
          f'Claude calls today: {d["claude_today"]} · Sending: {"paused" if d["paused"] else "on"}<br>'
          f'To review drafts, open the dashboard on the Harvey computer (in the Harvey folder run '
          f'<b>harvey dashboard</b>) and go to the Outbox.<br>Automatic report from your Harvey computer.</div>'
        f'</div></div>')

    parts = [f"{t['awaiting_approval']} to approve", f"+{s_today['Contacts found']} contacts"]
    if t["hot"]:
        parts.insert(0, f"{t['hot']} HOT")
    subject = f"Harvey daily report {today:%d %b}: " + ", ".join(parts)
    return subject, body


async def send(subject: str, body_html: str) -> bool:
    os.chdir(HARVEY)
    from harvey.config import load_config, load_env
    # Uses the Microsoft 365 (Graph) provider; adapt for Gmail/SMTP.
    from harvey.integrations.microsoft import MicrosoftProvider
    p = MicrosoftProvider(load_config(), load_env())
    await p._check_identity()          # must be the Harvey mailbox
    msg = {"subject": subject,
           "body": {"contentType": "HTML", "content": body_html},
           "toRecipients": [{"emailAddress": {"address": OWNER}}]}
    draft = await p._request("POST", "/me/messages", json=msg)
    await p._request("POST", f"/me/messages/{draft['id']}/send")
    return True


def main():
    subject, body = build(collect())
    if "--preview" in sys.argv:
        out = Path(__file__).with_name("report_preview.html")
        out.write_text(f"<!doctype html><meta charset='utf-8'><title>{esc(subject)}</title>{body}",
                       encoding="utf-8")
        print(out)
        return
    # always keep a copy the dashboard can show: /static/report.html
    (HARVEY / "harvey" / "web" / "report.html").write_text(
        f"<!doctype html><meta charset='utf-8'><title>{esc(subject)}</title>{body}", encoding="utf-8")
    if Path(__file__).with_name("HOLD_EMAILS").exists():  # create HOLD_EMAILS next to this script to pause reports
        log(f"held (HOLD_EMAILS): {subject}")
        return
    if not OWNER:
        log("HARVEY_ALERT_EMAIL is not set; report saved, not emailed.")
        return
    if "--test" in sys.argv:
        subject += " (test)"
    asyncio.run(send(subject, body))
    log(f"sent: {subject}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"error: {type(e).__name__}: {e}")
        raise
