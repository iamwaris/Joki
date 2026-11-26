"""Routine health check of everything Harvey depends on.

Run by notify_pending.py at most once an hour (no extra scheduled task needed),
or by hand:  .venv\\Scripts\\python.exe addons\\health_check.py
Writes the results to harvey/web/health.json (shown on the dashboard's Services
page and in the daily report) and appends a line to health.log.

Read-only: it checks balances and connections, never spends credits, never
sends email, and never writes a key or token anywhere.
"""
import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

# Harvey's folder: HARVEY_HOME if set, else the folder above addons/.
HARVEY = Path(os.environ.get("HARVEY_HOME") or Path(__file__).resolve().parents[1])
OUT = HARVEY / "harvey" / "web" / "health.json"
LOG = Path(__file__).with_name("health.log")
sys.path.insert(0, str(HARVEY))
os.chdir(HARVEY)

OK, WARN, FAIL = "ok", "warn", "fail"


def item(name, status, detail, group):
    return {"name": name, "status": status, "detail": detail, "group": group}


def env():
    from harvey.config import load_env
    return load_env()


def envvar(key):
    from dotenv import dotenv_values
    return (dotenv_values(HARVEY / ".env").get(key) or "").strip()


# ── individual checks ──

def check_harvey_process():
    if os.name == "nt":
        cmd = ["powershell", "-NoProfile", "-Command",
               "Get-CimInstance Win32_Process | Where-Object { $_.Name -in 'harvey.exe','python.exe','pythonw.exe' "
               "-and $_.CommandLine -match 'harvey(\\.exe)?\"?\\s+run\\b|-m harvey run|run_harvey_hidden' } | "
               "Measure-Object | Select-Object -Expand Count"]
        n = subprocess.run(cmd, capture_output=True, text=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        running = n.isdigit() and int(n) > 0
    else:
        running = subprocess.run(["pgrep", "-f", "harvey run"], capture_output=True).returncode == 0
    return item("Harvey running", OK if running else FAIL,
                "Heartbeat loop is running" if running else "Harvey is NOT running. Sign out and in, or ask Claude to start it.",
                "Harvey")


def check_harvey_activity():
    newest = None
    for p in (HARVEY / "data" / "harvey.log", Path(__file__).with_name("harvey-run.log")):
        if p.exists():
            t = datetime.fromtimestamp(p.stat().st_mtime)
            newest = t if newest is None or t > newest else newest
    if newest is None:
        return item("Harvey activity", WARN, "No log file found", "Harvey")
    mins = (datetime.now() - newest).total_seconds() / 60
    # quiet hours (3-5 AM in the prospects' timezone) can mean ~2h of silence
    st = OK if mins <= 30 else WARN if mins <= 150 else FAIL
    return item("Harvey activity", st, f"Last activity {int(mins)} min ago", "Harvey")


def check_dns():
    bad = []
    for h in ("login.microsoftonline.com", "graph.microsoft.com", "emailverifier.reoon.com",
              "api.zerobounce.net", "api.anthropic.com", "www.google.com"):
        try:
            socket.getaddrinfo(h, 443)
        except OSError:
            bad.append(h)
    if not bad:
        return item("Internet & DNS", OK, "All service addresses look up", "Computer")
    return item("Internet & DNS", FAIL, "Can't look up: " + ", ".join(bad) +
                ". Check the internet connection / DNS (1.1.1.1, 8.8.8.8).", "Computer")


def check_disk():
    free = shutil.disk_usage(str(HARVEY)).free / 1e9
    return item("Disk space", OK if free > 10 else WARN if free > 3 else FAIL, f"{free:.0f} GB free", "Computer")


def check_db():
    try:
        c = sqlite3.connect(f"file:{HARVEY / 'data' / 'harvey.db'}?mode=ro", uri=True, timeout=10)
        r = c.execute("pragma quick_check").fetchone()[0]
        n = c.execute("select count(*) from companies").fetchone()[0]
        c.close()
        return item("Database", OK if r == "ok" else FAIL, f"Healthy, {n:,} companies" if r == "ok" else f"Problem: {r}", "Harvey")
    except Exception as e:
        return item("Database", FAIL, f"Can't open: {type(e).__name__}", "Harvey")


def check_claude():
    exe = shutil.which("claude")
    if not exe:
        return item("Claude", FAIL, "Claude Code not found on PATH", "AI")
    try:
        c = sqlite3.connect(f"file:{HARVEY / 'data' / 'harvey.db'}?mode=ro", uri=True, timeout=10)
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        tot, err = c.execute("select count(*), sum(case when is_error then 1 else 0 end) from usage_events "
                             "where created_at >= ?", (since,)).fetchone()
        c.close()
    except Exception:
        tot, err = 0, 0
    err = err or 0
    if tot and err / tot > 0.3:
        return item("Claude", FAIL, f"{err} of {tot} calls failed in 24h. Is Claude logged in / over quota?", "AI")
    return item("Claude", OK if not err else WARN, f"{tot} calls in 24h, {err} failed", "AI")


def mailbox_idle():
    """local (2026-11-11, owner's request): while sending is paused, no conversation is
    open and nothing was sent in 30 days, don't sign in to Microsoft at all (same rule
    as harvey/main.py inbox_idle_while_paused). Any doubt -> False (check as before)."""
    try:
        c = sqlite3.connect(f"file:{HARVEY / 'data' / 'harvey.db'}?mode=ro", uri=True, timeout=10)
        try:
            paused = c.execute("select value from settings where key='sending_paused'").fetchone()
            if not (paused and paused[0]):
                return False
            if c.execute("select count(*) from conversations where status='open' "
                         "or (status='needs_human' and intent='ooo')").fetchone()[0]:
                return False
            return c.execute("select 1 from outbox where sent_at is not null "
                             "and date(sent_at) >= date('now','-30 days') limit 1").fetchone() is None
        finally:
            c.close()
    except Exception:
        return False


async def check_mailbox():
    """Connection, plus bounces in the last 48h (tonight's 5.7.708 block showed up only as bounces)."""
    if mailbox_idle():
        return [item("Mailbox sign-in", OK, "Not checked while sending is paused "
                     "(checked again once sending resumes)", "Email")]
    try:
        from harvey.config import load_config
        from harvey.integrations.microsoft import MicrosoftProvider
        p = MicrosoftProvider(load_config(), env())
        me = await p._check_identity()
    except Exception as e:
        msg = str(e)
        hint = "Run: harvey microsoft auth" if "auth" in msg or "invalid_grant" in msg else msg[:120]
        return [item("Mailbox sign-in", FAIL, f"Can't connect. {hint}", "Email")]
    out = [item("Mailbox sign-in", OK, f"Connected as {me}", "Email")]
    since = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    bounces, blocked = 0, False
    try:
        for folder in ("inbox", "junkemail"):
            r = await p._request("GET", f"/me/mailFolders/{folder}/messages", params={
                "$top": "50", "$select": "subject,body,receivedDateTime",
                "$filter": f"receivedDateTime ge {since} and startswith(subject,'Undeliverable')"})
            for m in r.get("value", []):
                bounces += 1
                if "5.7.708" in (m.get("body") or {}).get("content", ""):
                    blocked = True
        sent = await p._request("GET", "/me/mailFolders/sentitems/messages", params={
            "$top": "50", "$select": "id", "$filter": f"sentDateTime ge {since}"})
        n_sent = len(sent.get("value", []))
    except Exception as e:
        return out + [item("Outgoing email", WARN, f"Couldn't check bounces ({type(e).__name__})", "Email")]
    if blocked:
        out.append(item("Outgoing email", FAIL, f"Microsoft is BLOCKING outgoing mail (550 5.7.708): {bounces} of "
                        f"{n_sent} emails bounced in 48h. Support request #2611080030000625.", "Email"))
    elif bounces:
        out.append(item("Outgoing email", WARN, f"{bounces} bounce(s) of {n_sent} sent in 48h", "Email"))
    else:
        out.append(item("Outgoing email", OK, f"{n_sent} sent in 48h, no bounces", "Email"))
    return out


async def check_apis():
    out = []
    async with httpx.AsyncClient(timeout=20) as c:
        k = envvar("REOON_API_KEY")
        if k:
            try:
                d = (await c.get("https://emailverifier.reoon.com/api/v1/check-account-balance/", params={"key": k})).json()
                daily, inst = int(d.get("remaining_daily_credits") or 0), int(d.get("remaining_instant_credits") or 0)
                out.append(item("Reoon", OK if inst > 1000 else WARN if daily + inst else FAIL,  # warn when the paid pack runs low
                                f"{daily} daily + {inst} one-time checks left", "Email checking"))
            except Exception as e:
                out.append(item("Reoon", FAIL, f"Not reachable ({type(e).__name__})", "Email checking"))
        k = envvar("HUNTER_API_KEY")
        if k:
            try:
                d = ((await c.get("https://api.hunter.io/v2/account", params={"api_key": k})).json().get("data") or {})
                req = (d.get("requests") or {})
                s, v = req.get("searches") or {}, req.get("verifications") or {}
                sl = (s.get("available", 0) or 0) - (s.get("used", 0) or 0)
                vl = (v.get("available", 0) or 0) - (v.get("used", 0) or 0)
                out.append(item("Hunter", OK if vl > 10 else WARN if vl > 0 else FAIL,
                                f"{sl} searches + {vl} verifications left this month", "Email checking"))
            except Exception as e:
                out.append(item("Hunter", FAIL, f"Not reachable ({type(e).__name__})", "Email checking"))
        k = envvar("ZEROBOUNCE_API_KEY")
        if k:
            try:
                n = int(float((await c.get("https://api.zerobounce.net/v2/getcredits", params={"api_key": k})).json().get("Credits", -1)))
                out.append(item("ZeroBounce", OK if n > 10 else WARN,  # Reoon paid credits cover it
                                f"{n} credits left" if n >= 0 else "Key rejected", "Email checking"))
            except Exception as e:
                out.append(item("ZeroBounce", FAIL, f"Not reachable ({type(e).__name__})", "Email checking"))
        # local: three more verifiers; optional, so a missing key is OK ("Not signed up yet").
        # Balance endpoints only (read-only, no verification credit spent).
        k = envvar("MYEMAILVERIFIER_API_KEY")
        if k:
            try:  # https://client.myemailverifier.com/verifier/getcredits/<key> → {"Credits": "7800"}
                d = (await c.get(f"https://client.myemailverifier.com/verifier/getcredits/{k}")).json()
                n = int(float(d.get("Credits", d.get("credits", -1)) or 0))
                out.append(item("MyEmailVerifier", OK if n > 10 else WARN,
                                f"{n} credits left (100 free a day)" if n >= 0 else "Key rejected", "Email checking"))
            except Exception as e:
                out.append(item("MyEmailVerifier", WARN, f"Not reachable ({type(e).__name__})", "Email checking"))
        else:
            out.append(item("MyEmailVerifier", OK, "Manual daily upload (100 free/day, no API)", "Email checking"))
        vu, vp = envvar("VERIFALIA_USERNAME"), envvar("VERIFALIA_PASSWORD")
        if vu and vp:
            try:  # https://verifalia.com/developers/credits → GET /credits/balance (Basic auth)
                d = (await c.get("https://api.verifalia.com/v2.7/credits/balance", auth=(vu, vp))).json()
                free, packs = float(d.get("freeCredits") or 0), float(d.get("creditPacks") or 0)
                out.append(item("Verifalia", OK if free + packs > 0 else WARN,
                                f"{free:g} free today + {packs:g} bought", "Email checking"))
            except Exception as e:
                out.append(item("Verifalia", WARN, f"Not reachable ({type(e).__name__})", "Email checking"))
        else:
            out.append(item("Verifalia", OK, "Not signed up yet (optional, 25 free/day)", "Email checking"))
        k = envvar("NEVERBOUNCE_API_KEY")
        if k:
            try:  # https://developers.neverbounce.com/reference/account-info
                d = (await c.get("https://api.neverbounce.com/v4.2/account/info", params={"key": k})).json()
                if d.get("status") != "success":
                    out.append(item("NeverBounce", WARN, f"Key rejected ({d.get('status')})", "Email checking"))
                else:
                    ci = d.get("credits_info") or {}
                    free, paid = int(ci.get("free_credits_remaining") or 0), int(ci.get("paid_credits_remaining") or 0)
                    out.append(item("NeverBounce", OK if free + paid > 10 else WARN,
                                    f"{free} free + {paid} paid credits left (one-time)", "Email checking"))
            except Exception as e:
                out.append(item("NeverBounce", WARN, f"Not reachable ({type(e).__name__})", "Email checking"))
        # 20 Nov (owner OK): Hunter, NeverBounce, Abstract and Mailboxlayer removed
        # (keys commented out in .env), so no rows for them unless a key comes back.
        if envvar("ABSTRACT_API_KEY"):
            out.append(item("Abstract", OK, "Key set (100 free checks/month)", "Email checking"))
        if envvar("MAILBOXLAYER_API_KEY"):
            out.append(item("Mailboxlayer", OK, "Key set (100 free checks/month)", "Email checking"))
        lo, pw = envvar("DATAFORSEO_LOGIN"), envvar("DATAFORSEO_PASSWORD")
        if lo and pw:
            try:
                d = (await c.get("https://api.dataforseo.com/v3/appendix/user_data", auth=(lo, pw))).json()
                bal = ((d.get("tasks") or [{}])[0].get("result") or [{}])[0].get("money", {}).get("balance")
                out.append(item("DataForSEO", OK, f"${float(bal):.2f} credit left (only used with your OK)", "Finding companies"))
            except Exception as e:
                out.append(item("DataForSEO", WARN, f"Couldn't read balance ({type(e).__name__})", "Finding companies"))
        for key, name in (("TINYFISH_API_KEY", "TinyFish"), ("SERPER_API_KEY", "Serper")):
            out.append(item(name, OK if envvar(key) else WARN,
                            "Key set (checked when Harvey searches)" if envvar(key) else "No key in .env", "Finding companies"))
    return out


def check_tasks():
    if os.name != "nt":
        return []
    out = []
    for t in ("Harvey Run", "Harvey Alerts", "Harvey Daily Report"):
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"(Get-ScheduledTask -TaskName '{t}' -ErrorAction SilentlyContinue).State"],
                           capture_output=True, text=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        out.append(item(f"Task: {t}", OK if r in ("Ready", "Running") else FAIL,
                        r or "Missing", "Computer"))
    return out


async def run_all():
    results = [check_harvey_process(), check_harvey_activity(), check_db(), check_claude(),
               check_dns(), check_disk(), *check_tasks()]
    results += await check_mailbox()
    results += await check_apis()
    return apply_verifier_pauses(results)


def apply_verifier_pauses(results):
    """Harvey skips a checker that said it's out of credits or blocked until
    midnight (data/verifier_pause.json). Show that instead of the balance,
    which can look fine while the account is restricted (Hunter)."""
    try:
        with open(HARVEY / "data" / "verifier_pause.json", encoding="utf-8") as f:
            pauses = json.load(f)
    except (OSError, ValueError):
        return results
    names = {"hunter": "Hunter", "zerobounce": "ZeroBounce", "verifalia": "Verifalia",
             "neverbounce": "NeverBounce", "abstract": "Abstract", "mailboxlayer": "Mailboxlayer",
             "myemailverifier": "MyEmailVerifier"}
    now = datetime.now()
    for key, p in (pauses or {}).items():
        try:
            if now >= datetime.fromisoformat(str(p.get("until"))):
                continue
        except ValueError:
            continue
        label = names.get(key, key)
        why = str(p.get("why") or "").lower()
        # 19 Nov (owner OK): a free checker running out for the day is normal, not a
        # problem, so it no longer counts as a warning. Reoon (the paid pack) is never
        # paused here and keeps its own low-credit warning.
        if "restricted" in why:
            detail = "Account restricted by Hunter (known since 10 Nov); skipped"
        else:
            detail = "Free checks used up; back after midnight"
        for r in results:
            if r.get("name") == label:
                r["status"], r["detail"] = OK, detail
    return results


def main():
    results = asyncio.run(run_all())
    summary = {s: sum(1 for r in results if r["status"] == s) for s in (OK, WARN, FAIL)}
    data = {"checked_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "summary": summary, "items": results}
    OUT.write_text(json.dumps(data, indent=1), encoding="utf-8")
    bad = [f"{r['name']}: {r['detail']}" for r in results if r["status"] != OK]
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{data['checked_at']} ok={summary[OK]} warn={summary[WARN]} fail={summary[FAIL]}"
                + ("".join(f"\n    {b}" for b in bad)) + "\n")
    if "--print" in sys.argv:
        for r in results:
            print(f"{r['status']:>4}  {r['name']:<26} {r['detail']}")
    return data


if __name__ == "__main__":
    main()
