# Lessons from running Harvey for real

Notes from a few weeks of running Harvey every day for a small B2B service
business: one person, one sending mailbox, a niche market. No data from that
install is in this repo, just what we learned.

## Sending mailbox and deliverability

- **A brand-new Microsoft 365 tenant can be blocked from sending at all.**
  New tenants are put in a "high-risk delivery pool". Every outgoing email,
  including warmup and your own alerts, bounced with `550 5.7.708` for about
  six days. SPF, DKIM and DMARC were all correct; DNS was not the cause. It
  took a support ticket, an escalation and a phone call to get it lifted.
  Microsoft also asked us not to send bulk email from that tenant. **For cold
  email, a Google Workspace mailbox on a separate domain is the safer choice.**
- **Look for bounces, not just errors.** Graph accepted every send, so nothing
  looked broken. The block only showed up as "Undeliverable" emails in the
  inbox. `addons/health_check.py` checks for them every hour and flags
  `5.7.708` by name.
- **Warmup tools sign in over SMTP, and M365 turns that off by default.**
  The warmup service showed `535 5.7.139 SmtpClientAuthentication is disabled
  for the Tenant`, with zero emails reaching the inbox. Fix: admin center →
  the user → Mail → Manage email apps → tick *Authenticated SMTP*. If it still
  fails after about an hour, turn off "Turn off SMTP AUTH" under Exchange
  admin → Settings → Mail flow.
- **Check that warmup is really sending.** Count the warmup service's tagged
  emails in Sent Items and the inbox. We lost a week to warmup that "was
  running" but never sent anything.
- **Readiness checklist before the first cold email:** domain at least 30
  days old, at least 14 days of *working* warmup, inbox rate about 95%+ for a
  week on the warmup dashboard, 9/10+ on mail-tester.com, a test email reaching
  the Inbox (not Junk) of a personal Outlook and a Gmail address, and no
  blocklist hits (check Spamhaus by hand: it refuses queries from public DNS).
  `harvey warmup <domain>` covers the DNS part.
- **Start small, approve by hand:** 5 a day, +2 a day, 30 a day at most per
  mailbox. Stop at the first bounce spike, complaint or provider warning.

## Finding emails without paying much

- **Don't spend verifier credits on pure guesses.** If the address is just a
  default pattern (`first@domain`) with no evidence from the site, keep it as
  `guess` without calling a verifier (`VERIFY_DEFAULT_GUESSES = False` in
  `harvey/integrations/email_finder.py`). Spend credits on addresses the
  company actually published, or on a pattern learned from one.
- **Use the free tiers first.** Several verifiers have daily or monthly free
  checks (Reoon, MyEmailVerifier, Verifalia, ZeroBounce, Abstract,
  Mailboxlayer, NeverBounce). This fork tries them free-first and uses paid
  credits last, with a daily cap (`REOON_PAID_PER_DAY`).
- **Pause a verifier that's out of credits or blocked** until midnight,
  instead of hammering it all day (`data/verifier_pause.json`).
- **Mailboxlayer's SMTP check fails real Microsoft 365 mailboxes.** Treat a
  negative result from it as "unknown", never "invalid".
- **Some verifier APIs are blocked in some countries.** When an API won't
  work from where you are, a daily CSV export, uploaded by hand to the web
  app and imported back, still uses the free allowance.
- **Always collect the company's published inbox** (info@, office@) beside
  named people. For small businesses it's often the only deliverable address.
  A company never gets two cold threads at once: the inbox is only written to
  when there's no deliverable named contact.

## Finding companies

- **The same few searches run out fast.** When new companies dry up, add
  cities and search phrases, not more cycles. A free web-search source over
  50+ cities gave us more than 10,000 companies.
- **Filter junk before it costs anything.** Job boards, staffing firms,
  training and template sites, and your own competitors show up in every niche
  search. `addons/junk_filter.example.py` hooks into discovery and also cleans
  up what's already in the database.
- **"Unreachable" spikes are usually DNS, not the websites.** An ISP's DNS
  failed for many live sites and Harvey marked about 1,300 companies
  unreachable. Switching the PC to 1.1.1.1 / 8.8.8.8 and resetting
  `profile_checked_at` for those companies fixed it.

## Keeping it running on a home PC (Windows)

- **Don't start Harvey in a visible terminal.** Someone will close it.
  `addons/run_harvey_hidden.py` starts it with `pythonw.exe` from Task Scheduler
  (at logon) and never starts a second copy.
- **Auto-restart:** `addons/notify_pending.py` (every 30 min) restarts the
  "Harvey Run" task if the loop isn't running. Create `KEEP_HARVEY_STOPPED`
  next to it to stop Harvey on purpose.
- **Power cuts:** set the BIOS to "Restore after AC power loss = Power On" and
  set up Windows auto sign-in, or Harvey waits at the lock screen.
- **Run Harvey on ONE computer only.** Two copies on one mailbox send twice
  and reply twice. When moving machines, remove the background jobs on the old
  one first (`addons/mac/install_mac_services.sh --remove` on a Mac).
- **Get told when something needs you:** `notify_pending.py` emails hot leads,
  escalated replies, held emails and drafts waiting for approval (batched),
  plus anything the hourly health check finds broken. `daily_report.py` sends
  a one-page HTML summary each evening.

## Process

- **Write down the plan and the decisions.** A short roadmap file (phases,
  dates, what was decided and why) saved more time than any code change.
- **Judge cold email on calls booked, not emails sent.** We set a review
  point after 4-6 weeks of sending: one or two good calls a month means scale
  up (more domains and mailboxes); near zero means change the angle or put the
  effort into inbound.
