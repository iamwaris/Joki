"""Email discovery — pattern-first, verify-once, honest about confidence.

Raw SMTP probing is largely dead against Google Workspace and Microsoft
365 (which host most B2B mail): they tarpit probers or accept every
recipient and bounce later. So instead of brute-forcing every name
permutation, this pipeline:

1. Classifies the domain by its MX host (google / microsoft / gateway / other).
2. Derives the domain's email PATTERN once — from cache, then Hunter's
   free domain-search, then known addresses scraped off the site, else a
   sensible default — collapsing N guesses to one candidate.
3. Verifies that single candidate through the best available channel for
   the domain type: a real-verdict API (Reoon, ZeroBounce for the big
   providers), Hunter, or SMTP for small self-hosted servers.
4. Detects catch-all domains and buckets them as ``risky`` instead of
   pretending they're verified.

Every result carries an honest status: verified / risky / guess / invalid.
Only ``verified`` (and optionally ``risky``) should ever be emailed.
"""

import asyncio
import logging
import os
import random
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import dns.resolver
import aiosmtplib
import httpx

logger = logging.getLogger("harvey.email_finder")

# Cache MX host + type per domain to avoid repeated lookups.
_mx_cache: dict[str, Optional[str]] = {}

API_TIMEOUT = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)

# Named email-format patterns → builder. {f}=first, {l}=last, {fi}=first initial,
# {li}=last initial. Ordered by real-world prevalence for the default fallback.
PATTERN_BUILDERS = {
    "{f}.{l}": lambda f, l: f"{f}.{l}",
    "{f}{l}": lambda f, l: f"{f}{l}",
    "{fi}{l}": lambda f, l: f"{f[0]}{l}",
    "{f}": lambda f, l: f"{f}",
    "{fi}.{l}": lambda f, l: f"{f[0]}.{l}",
    "{f}_{l}": lambda f, l: f"{f}_{l}",
    "{l}": lambda f, l: f"{l}",
    "{l}.{f}": lambda f, l: f"{l}.{f}",
    "{f}-{l}": lambda f, l: f"{f}-{l}",
    "{l}{fi}": lambda f, l: f"{l}{f[0]}",
}
DEFAULT_PATTERN = "{f}.{l}"
# A business with a handful of people and no evidence of its format: the
# owner of a five-person roofing company is lou@, far more often than
# lou.smith@. Still only a guess — never sent until a verifier confirms it.
SMALL_BUSINESS_PATTERN = "{f}"
# Pattern-cache sources that are only a fallback, not evidence. A cached
# default never blocks a known address or a Hunter lookup, and neither does
# a low-confidence guess from the site's untied addresses: Hunter still gets
# one look. "_after_hunter" marks a domain Hunter has already answered for.
DEFAULT_SOURCES = ("default", "default_after_hunter",
                   # local: a default a verifier rejected for someone at the domain
                   "default_rejected", "default_after_hunter_rejected")
WEAK_SOURCES = DEFAULT_SOURCES + ("site_address_guess", "site_address_guess_after_hunter")
# local: a candidate built from a default pattern, with nothing from the
# site or Hunter to back the format, is not sent to a paid verifier: it
# stays an honest 'guess' and the credit is kept for an evidence-backed
# address (live numbers: default candidates 4 verified / 19 invalid / 8
# guess; evidence-backed 7 / 3 / 1). True restores the old behaviour, with
# a rejected default remembered per domain and the scarcest verifier last.
VERIFY_DEFAULT_GUESSES = False  # local: off from 2026-11-12, owner: only check real found emails (was True from 2026-11-09)


class HunterUnavailable(Exception):
    """Hunter couldn't answer right now (timeout, 429, 5xx). Transient: the
    domain is asked again later, never remembered as having no pattern."""


class DNSUnavailable(Exception):
    """local: the resolver couldn't answer (timeout, SERVFAIL, no nameservers).
    Not a verdict on the domain: callers grade the address 'guess' and the
    lookup is retried later, never cached as 'no mail server'."""


@dataclass
class EmailResult:
    """Outcome of an email lookup. status is the source of truth."""
    email: str
    status: str          # verified / risky / guess / invalid
    pattern: str = ""
    mx_type: str = ""

    @property
    def verified(self) -> bool:
        return self.status == "verified"

    @property
    def sendable(self) -> bool:
        """Safe to send cold: confirmed mailbox only (risky is opt-in elsewhere)."""
        return self.status == "verified"


def _clean_domain(domain: str) -> str:
    domain = (domain or "").strip().lower()
    domain = re.sub(r"^https?://", "", domain)
    domain = domain.split("/")[0].split("?")[0]
    if domain.startswith("www."):
        domain = domain[4:]
    return domain


def _clean_name_part(value: str) -> str:
    return re.sub(r"[^a-z]", "", (value or "").lower())


def build_email(pattern: str, first: str, last: str, domain: str) -> str:
    """Render a named pattern into an address, or '' if it can't be built."""
    first = _clean_name_part(first)
    last = _clean_name_part(last)
    domain = _clean_domain(domain)
    if not first or not last or not domain:
        return ""
    builder = PATTERN_BUILDERS.get(pattern)
    if not builder:
        return ""
    try:
        local = builder(first, last)
    except IndexError:
        return ""
    return f"{local}@{domain}" if local else ""


def generate_patterns(first_name: str, last_name: str, domain: str) -> list[str]:
    """All candidate addresses for a person, most-likely first (deduped)."""
    out = []
    for pattern in PATTERN_BUILDERS:
        email = build_email(pattern, first_name, last_name, domain)
        if email:
            out.append(email)
    return list(dict.fromkeys(out))


# ── MX classification ──

def classify_mx(mx_host: str) -> str:
    """Bucket a domain by its mail host — decides the verification strategy."""
    if not mx_host:
        return "none"
    h = mx_host.lower()
    if "google" in h or "googlemail" in h or "aspmx.l" in h:
        return "google"
    if "outlook" in h or "protection.outlook" in h or "microsoft" in h:
        return "microsoft"
    if any(g in h for g in ("pphosted", "mimecast", "barracuda", "proofpoint",
                            "messagelabs", "cisco", "fortinet", "trendmicro")):
        return "gateway"
    return "other"


async def _resolve(domain: str, rdtype: str):
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, lambda: dns.resolver.resolve(domain, rdtype))


async def _implicit_mx(domain: str) -> Optional[str]:
    """local: a domain with no MX but an address record is its own mail host
    (RFC 5321 implicit MX). None when it has neither."""
    for rdtype in ("A", "AAAA"):
        try:
            answers = await _resolve(domain, rdtype)
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            continue
        except Exception as e:
            raise DNSUnavailable(f"{rdtype} lookup for {domain}: {e}") from e
        if len(list(answers)):
            return domain
    return None


async def get_mx_host(domain: str) -> Optional[str]:
    """Primary MX host for a domain (cached).

    None means the domain cannot receive mail: it doesn't exist, or has
    neither an MX nor an address record. local: only those verdicts are
    cached. A resolver failure (timeout, SERVFAIL, no nameservers) raises
    DNSUnavailable instead of being remembered as "no mail server", so the
    domain is looked up again later.
    """
    domain = _clean_domain(domain)
    if not domain:
        return None
    if domain in _mx_cache:
        return _mx_cache[domain]
    try:
        answers = await _resolve(domain, "MX")
        records = sorted(answers, key=lambda x: x.preference)
        # A null MX ("." at preference 0) means the domain takes no mail.
        mx_host = str(records[0].exchange).rstrip(".") if records else None
    except dns.resolver.NXDOMAIN:
        mx_host = None
    except dns.resolver.NoAnswer:
        mx_host = await _implicit_mx(domain)
    except Exception as e:
        logger.debug(f"MX lookup failed for {domain} (not cached): {e}")
        raise DNSUnavailable(str(e)) from e
    _mx_cache[domain] = mx_host or None
    return _mx_cache[domain]


# ── Pattern derivation ──

def infer_pattern_from_email(email: str, first: str, last: str) -> Optional[str]:
    """Given one known address, work out which named pattern produced it."""
    email = (email or "").strip().lower()
    if "@" not in email:
        return None
    local = email.split("@", 1)[0]
    first = _clean_name_part(first)
    last = _clean_name_part(last)
    if not first or not last:
        return None
    for pattern, builder in PATTERN_BUILDERS.items():
        try:
            if builder(first, last) == local:
                return pattern
        except IndexError:
            continue
    return None


# Mailboxes that are a function, not a person: they never reveal how the
# business spells its people's addresses.
ROLE_LOCALS = frozenset("""
info office contact contactus hello hi team admin administrator support help sales
service services estimates estimate quotes quote inquiries inquiry enquiries enquiry
billing accounts accounting accountspayable ap ar invoices payments orders order
careers career jobs job hr recruiting employment apply marketing media press pr news
newsletter webmaster web website postmaster hostmaster abuse noreply no-reply donotreply
reception frontdesk front appointments appointment schedule scheduling dispatch
customerservice customercare care clients client mail email general main owner
manager management operations ops legal privacy compliance security it tech
feedback reviews referrals warranty claims insurance parts shop store
""".split())

def pattern_from_local(local: str) -> Optional[tuple[str, float]]:
    """The likely pattern behind one published address when nobody on the
    site is tied to it: corwin@ -> {f}, jsmith@ -> {fi}{l}, j.smith@ ->
    {fi}.{l}, john.smith@ -> {f}.{l}. None for role mailboxes and junk.

    Dotless addresses (corwin@, jsmith@) return None: alone they are
    ambiguous. The confidence is deliberately modest; an address tied to a
    named person (infer_pattern_from_email) is the stronger evidence.
    """
    local = (local or "").strip().lower()
    if not local or local in ROLE_LOCALS or any(ch.isdigit() for ch in local):
        return None
    m = re.fullmatch(r"([a-z]+)([._-])([a-z]+)", local)
    if m:
        first, sep, last = m.groups()
        if sep == "." and len(first) == 1 and len(last) >= 2:
            return "{fi}.{l}", 0.6
        if len(first) >= 2 and len(last) >= 2 and first not in ROLE_LOCALS and last not in ROLE_LOCALS:
            return {".": "{f}.{l}", "_": "{f}_{l}", "-": "{f}-{l}"}[sep], 0.6
        return None
    # A lone dotless address is ambiguous: kmorrow@ may be a first name or
    # K. Morrow, sven@ a first name or S. Ven. Only a named person on the site
    # can tell (see site_email_evidence), so on its own it teaches nothing.
    return None


def _disambiguate(local: str, people) -> Optional[tuple[str, float]]:
    """A dotless address no named person owns, read with the names the site
    does list: jsmith@ where an Amy Smith works is an initial plus a
    surname. Anything else stays ambiguous."""
    if not re.fullmatch(r"[a-z]{3,20}", local or ""):
        return None
    lasts = {_clean_name_part(last) for _, last in people or []} - {""}
    firsts = {_clean_name_part(first) for first, _ in people or []} - {""}
    if local in firsts:
        return "{f}", 0.6
    if any(len(last) >= 3 and local[1:] == last for last in lasts):
        return "{fi}{l}", 0.6
    if local in lasts:
        return "{l}", 0.55
    return None


def site_email_evidence(
    addresses: list[str], people: list[tuple[str, str]], domain: str,
) -> tuple[list[tuple[str, str, str]], str, float]:
    """What a site's own published addresses say about its email format.

    Returns (known, pattern, confidence): ``known`` is every on-domain
    address that belongs to a named person on the site (nvale@ for Nora
    Vale), ready for find_email(known_emails=...). ``pattern`` is the
    format those addresses agree on; failing that, the majority format of
    addresses that show a format without being one person's (j.smith@,
    jsmith@ when John and Jane Smith are both named, or jsmith@ where an Amy
    Smith works); else "". An address two named people could own is never
    returned as either one's.
    """
    domain = _clean_domain(domain)
    known: list[tuple[str, str, str]] = []
    tied_votes: dict[str, int] = {}
    loose_votes: dict[str, int] = {}
    for addr in addresses or []:
        addr = (addr or "").strip().lower()
        local, _, adomain = addr.partition("@")
        if adomain != domain or local in ROLE_LOCALS:
            continue
        owners = []
        for first, last in people or []:
            pattern = infer_pattern_from_email(addr, first, last)
            if pattern:
                owners.append((first, last, pattern))
        if len(owners) == 1:
            first, last, pattern = owners[0]
            known.append((addr, first, last))
            tied_votes[pattern] = tied_votes.get(pattern, 0) + 1
            continue
        if owners:
            # jsmith@ with John and Jane Smith both named: the format is
            # clear, whose mailbox it is isn't. Format evidence only.
            patterns = {o[2] for o in owners}
            if len(patterns) == 1:
                loose_votes[owners[0][2]] = loose_votes.get(owners[0][2], 0) + 2
            continue
        guess = pattern_from_local(local) or _disambiguate(local, people)
        if guess:
            loose_votes[guess[0]] = loose_votes.get(guess[0], 0) + 1
    if tied_votes:
        pattern = max(tied_votes, key=tied_votes.get)
        return known, pattern, 0.95 if tied_votes[pattern] >= 2 else 0.9
    if loose_votes:
        pattern = max(loose_votes, key=loose_votes.get)
        n = loose_votes[pattern]
        return known, pattern, min(0.55 + 0.05 * n, 0.7)
    return known, "", 0.0


async def _hunter_domain_pattern(domain: str, api_key: str) -> Optional[tuple[str, float]]:
    """Hunter's free domain-search returns the org's dominant email pattern.

    Hunter formats it with {first}/{last}/{f} tokens; translate to ours.
    Returns (named_pattern, confidence 0-1), or None when Hunter has no
    pattern for the domain. Raises HunterUnavailable when it couldn't answer.
    """
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                "https://api.hunter.io/v2/domain-search",
                params={"domain": domain, "api_key": api_key, "limit": 1},
            )
    except httpx.HTTPError as e:
        logger.debug(f"Hunter domain-search failed for {domain}: {e}")
        raise HunterUnavailable(str(e)) from e
    if resp.status_code == 429 or resp.status_code >= 500:
        raise HunterUnavailable(f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        return None
    try:
        data = (resp.json() or {}).get("data") or {}
    except ValueError:
        raise HunterUnavailable("bad JSON")

    hunter_pattern = data.get("pattern") or ""
    translated = _translate_hunter_pattern(hunter_pattern)
    if translated:
        # Hunter's presence of a pattern is a strong signal; scale by how
        # many known emails back it (capped).
        n = len(data.get("emails") or [])
        confidence = min(0.7 + 0.05 * n, 0.95)
        return translated, confidence
    return None


def _translate_hunter_pattern(hunter_pattern: str) -> Optional[str]:
    """Map Hunter's {first}.{last}-style tokens to our named patterns."""
    if not hunter_pattern:
        return None
    p = hunter_pattern.lower().strip()
    mapping = {
        "{first}.{last}": "{f}.{l}",
        "{first}{last}": "{f}{l}",
        "{f}{last}": "{fi}{l}",
        "{first}": "{f}",
        "{f}.{last}": "{fi}.{l}",
        "{first}_{last}": "{f}_{l}",
        "{last}": "{l}",
        "{last}.{first}": "{l}.{f}",
        "{first}-{last}": "{f}-{l}",
        "{last}{f}": "{l}{fi}",
    }
    return mapping.get(p)


def _hunter_api_key() -> str:
    return os.getenv("HUNTER_API_KEY", "").strip()


# Hunter's free tier is 25 domain-searches/month for the whole account, and
# every call spends one no matter how many people it returns. Paid plans set
# HUNTER_MONTHLY_SEARCHES to their own allowance. Every domain-search call in
# Harvey draws from this one counter, so the pattern lookup and Scout's
# named-contact strategy can't each assume they have the full quota.
HUNTER_FREE_MONTHLY_SEARCHES = 25


def _hunter_monthly_cap() -> int:
    raw = os.getenv("HUNTER_MONTHLY_SEARCHES", "").strip()
    if not raw:
        return HUNTER_FREE_MONTHLY_SEARCHES
    try:
        return max(int(raw), 0)
    except ValueError:
        return HUNTER_FREE_MONTHLY_SEARCHES


def _hunter_usage_key() -> str:
    return f"hunter_domain_search_count:{datetime.now(timezone.utc):%Y-%m}"


async def hunter_searches_remaining(state) -> int:
    """Domain-searches left this calendar month (UTC). Without a state
    store there is nothing to count against, so the full cap is reported."""
    cap = _hunter_monthly_cap()
    if state is None:
        return cap
    try:
        used = int(await state.get_setting(_hunter_usage_key(), "0") or "0")
    except (ValueError, TypeError):
        used = 0
    except Exception as e:
        logger.debug(f"Hunter usage read failed: {e}")
        return 0
    return max(cap - used, 0)


async def record_hunter_search(state) -> None:
    """Count one domain-search against this month's budget. Called before
    the request, so a call that fails mid-flight is still counted."""
    if state is None:
        return
    try:
        await state.increment_setting(_hunter_usage_key())
    except Exception as e:
        logger.debug(f"Hunter usage write failed: {e}")


async def hunter_domain_people(
    domain: str, api_key: str, limit: int = 10, state=None,
) -> Optional[list[dict]]:
    """Hunter's domain-search doesn't just give a pattern — it lists real
    named people it already has on file for the domain (name, title, email,
    and its own verification verdict). Returns the raw ``emails`` list, or
    None on any failure (network, non-200, bad JSON, or no data).

    Costs one domain-search credit per call regardless of ``limit``, so
    callers must check hunter_searches_remaining() and record_hunter_search()
    first rather than rely on this failing gracefully to protect the quota.

    local: with ``state``, the response's ``pattern`` is cached in
    email_patterns too, so the credit also teaches the domain's format.
    """
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                "https://api.hunter.io/v2/domain-search",
                params={"domain": domain, "api_key": api_key, "limit": limit},
            )
    except httpx.HTTPError as e:
        logger.debug(f"Hunter domain-search failed for {domain}: {e}")
        return None
    if resp.status_code != 200:
        return None
    try:
        data = (resp.json() or {}).get("data") or {}
    except ValueError:
        return None
    emails = data.get("emails")
    emails = emails if isinstance(emails, list) else None
    if state is not None:
        await _cache_hunter_pattern(domain, data, state)
    return emails


async def _cache_hunter_pattern(domain: str, data: dict, state) -> None:
    """local: save the pattern a domain-search response carries."""
    translated = _translate_hunter_pattern((data or {}).get("pattern") or "")
    if not translated:
        return
    n = len((data or {}).get("emails") or [])
    try:
        await state.save_email_pattern(
            domain, pattern=translated, source="hunter_domain_search",
            confidence=min(0.7 + 0.05 * n, 0.95),
        )
    except Exception as e:
        logger.debug(f"Pattern cache write failed for {domain}: {e}")


async def derive_pattern(
    domain: str,
    known_emails: Optional[list[tuple[str, str, str]]] = None,
    state=None,
    default_pattern: str = DEFAULT_PATTERN,
) -> tuple[str, str, float]:
    """Determine a domain's email pattern. Returns (pattern, source, confidence).

    Order: a known address for this domain (a named person's address on
    the site) → the DB cache, unless all it holds is a default → Hunter
    domain-search (once per domain) → ``default_pattern``. This is the step
    that collapses six guesses to one and is where free tiers stretch
    furthest. A cached default is a fallback, not evidence: it never blocks
    a real address or Hunter (it used to, forever).
    """
    domain = _clean_domain(domain)

    # A confirmed address for this domain reveals the pattern for free.
    for email, first, last in known_emails or []:
        if email.split("@")[-1].lower() == domain:
            inferred = infer_pattern_from_email(email, first, last)
            if inferred:
                return inferred, "known_email", 0.9

    cached = None
    if state is not None:
        try:
            cached = await state.get_email_pattern(domain)
        except Exception as e:
            logger.debug(f"Pattern cache read failed for {domain}: {e}")
    source = (cached or {}).get("source") or ""
    if cached and cached.get("pattern") and source not in WEAK_SOURCES:
        return cached["pattern"], source or "cache", cached.get("confidence", 0.6)

    # A site guess is better than nothing, but Hunter gets one look first.
    site_guess = cached if cached and cached.get("pattern") and source.startswith("site_address_guess") else None
    hunter_tried = "_after_hunter" in source  # local: also the rejected variant
    key = _hunter_api_key()
    if key and not hunter_tried and await hunter_searches_remaining(state) > 0:
        await record_hunter_search(state)
        try:
            result = await _hunter_domain_pattern(domain, key)
            answered = True
        except HunterUnavailable as e:
            # Transient: not remembered, so it's asked again next time.
            logger.debug(f"Hunter unavailable for {domain}: {e}")
            result, answered = None, False
        if result:
            return result[0], "hunter_domain_search", result[1]
        if answered:
            # Remembered, so the monthly budget isn't spent on this domain again.
            if site_guess:
                return site_guess["pattern"], "site_address_guess_after_hunter", site_guess.get("confidence", 0.6)
            return default_pattern, "default_after_hunter", 0.3

    if site_guess:
        return site_guess["pattern"], source, site_guess.get("confidence", 0.6)
    return default_pattern, source if hunter_tried else "default", 0.3


# local: a verifier that says it is out of credits, blocked or restricted is
# skipped until the next local midnight instead of being asked again for every
# address (Hunter refused ~2,000 calls in one night while restricted). State
# lives in data/verifier_pause.json so a restart keeps it.
VERIFIER_PAUSE_FILE = os.path.join("data", "verifier_pause.json")


def _load_pauses() -> dict:
    import json as _json
    try:
        with open(VERIFIER_PAUSE_FILE, encoding="utf-8") as f:
            d = _json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def verifier_paused(name: str) -> bool:
    entry = _load_pauses().get(name)
    if not isinstance(entry, dict):
        return False
    try:
        return datetime.now() < datetime.fromisoformat(str(entry.get("until")))
    except ValueError:
        return False


def _pause_verifier(name: str, why: str) -> None:
    """Skip ``name`` until the next local midnight."""
    import json as _json
    from datetime import timedelta
    if verifier_paused(name):
        return
    until = (datetime.now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    d = _load_pauses()
    d[name] = {"until": until.isoformat(timespec="seconds"), "why": why}
    try:
        os.makedirs(os.path.dirname(VERIFIER_PAUSE_FILE) or ".", exist_ok=True)
        with open(VERIFIER_PAUSE_FILE, "w", encoding="utf-8") as f:
            _json.dump(d, f, indent=1)
    except OSError:
        return
    logger.warning(f"Verifier {name} paused until midnight: {why}")


def _error_text(resp) -> str:
    try:
        return str(resp.json())[:200]
    except ValueError:
        return (resp.text or "")[:200]


# ── Verification channels ──

async def verify_reoon(email: str, api_key: str) -> Optional[dict]:
    """Reoon email-verifier — generous free tier, good catch-all flagging.

    Returns {'status': ..., 'catch_all': bool} or None if unavailable.
    Reoon power-mode 'status' values: safe / invalid / disabled / disposable /
    inbox_full / catch_all / role_account / spamtrap / unknown. 'safe' is its
    deliverable verdict; a 'role_account' (info@, office@) counts as valid
    only when Reoon also reports it deliverable.
    """
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                "https://emailverifier.reoon.com/api/v1/verify",
                params={"email": email, "key": api_key, "mode": "power"},
            )
    except httpx.HTTPError as e:
        logger.debug(f"Reoon request failed for {email}: {e}")
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    status = str(data.get("status") or "").lower()
    if status == "role_account":
        status = "valid" if data.get("is_deliverable") is True else "unknown"
    is_catch_all = bool(data.get("is_catch_all") or status == "catch_all")
    return {"status": status, "catch_all": is_catch_all}


async def verify_zerobounce(email: str, api_key: str) -> Optional[dict]:
    """ZeroBounce — its 2026 engine is the reliable one for M365/Workspace catch-alls."""
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                "https://api.zerobounce.net/v2/validate",
                params={"email": email, "api_key": api_key},
            )
    except httpx.HTTPError as e:
        logger.debug(f"ZeroBounce request failed for {email}: {e}")
        return None
    if resp.status_code in (401, 403):
        _pause_verifier("zerobounce", f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("error"):
        # "Invalid API key or your account ran out of credits"
        _pause_verifier("zerobounce", str(data.get("error"))[:200])
        return None
    status = str(data.get("status") or "").lower()
    sub = str(data.get("sub_status") or "").lower()
    return {"status": status, "catch_all": sub == "catch-all" or status == "catch-all"}


async def verify_hunter(email: str, api_key: str) -> Optional[dict]:
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                "https://api.hunter.io/v2/email-verifier",
                params={"email": email, "api_key": api_key},
            )
    except httpx.HTTPError as e:
        logger.debug(f"Hunter verify failed for {email}: {e}")
        return None
    if resp.status_code in (401, 403, 429):
        _pause_verifier("hunter", f"HTTP {resp.status_code}: {_error_text(resp)}")
    if resp.status_code != 200:
        return None
    try:
        data = (resp.json() or {}).get("data") or {}
    except ValueError:
        return None
    status = str(data.get("status") or data.get("result") or "").lower()
    return {"status": status, "catch_all": bool(data.get("accept_all"))}


# local: three more free-tier verifiers. Each returns the same vocabulary
# Reoon / ZeroBounce already use ({'status': valid|invalid|catch_all|
# disposable|unknown, 'catch_all': bool}) so _status_from_verdict needs no new
# words, and None for any HTTP error, non-200, bad body or exhausted quota so
# _verify_candidate moves on to the next channel.

def _norm_verdict_word(value) -> str:
    """'Catch-All' / 'catch all' / 'CATCHALL' → 'catch_all'; 'Valid' → 'valid'."""
    word = re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())
    return "catch_all" if word in ("catchall", "catch_all", "accept_all", "acceptall") else word


def _truthy(value) -> bool:
    """MyEmailVerifier returns booleans as the strings "true" / "false"."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "1", "yes")


MYEMAILVERIFIER_API = "https://client.myemailverifier.com/verifier"


async def verify_myemailverifier(email: str, api_key: str) -> Optional[dict]:
    """MyEmailVerifier — 100 free checks a day.

    Docs (https://myemailverifier.com/api): GET
    ``{MYEMAILVERIFIER_API}/validate_single/<email>/<api_key>`` → JSON with
    ``Address``, ``Status`` (Valid / Invalid / Catch-All / Unknown /
    Grey-Listed), ``catch_all``, ``Disposable_Domain``, ``Role_Based``,
    ``Free_Domain``, ``Greylisted``, ``Diagnosis`` (booleans as strings).
    """
    from urllib.parse import quote
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                f"{MYEMAILVERIFIER_API}/validate_single/{quote(email, safe='')}/{quote(api_key, safe='')}",
            )
    except httpx.HTTPError as e:
        logger.debug(f"MyEmailVerifier request failed for {email}: {e}")
        return None
    if resp.status_code in (401, 402, 403):
        _pause_verifier("myemailverifier", f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    # The key is case-insensitive in practice ("Status" documented, "status" seen).
    low = {str(k).lower(): v for k, v in data.items()}
    status = _norm_verdict_word(low.get("status"))
    if not status:
        return None  # an error body ({"error": ...}) rather than a verdict
    if _truthy(low.get("disposable_domain")) and status == "valid":
        status = "disposable"
    if status not in ("valid", "invalid", "catch_all", "disposable"):
        status = "unknown"  # Unknown / Grey-Listed: inconclusive
    is_catch_all = _truthy(low.get("catch_all")) or status == "catch_all"
    return {"status": status, "catch_all": is_catch_all}


VERIFALIA_API = "https://api.verifalia.com/v2.7"
VERIFALIA_WAIT_MS = 20000   # waitTime on the submit; the API caps it at 30000
VERIFALIA_POLL_MS = 5000    # waitTime on each follow-up poll
VERIFALIA_POLLS = 2         # follow-up polls before the job is given up as None


def _verifalia_verdict(snapshot: dict) -> Optional[dict]:
    """A finished job snapshot → verdict dict; None while in progress / unusable."""
    overview = snapshot.get("overview") or {}
    if str(overview.get("status") or "") != "Completed":
        return None
    entries = ((snapshot.get("entries") or {}).get("data")) or []
    if not entries or not isinstance(entries[0], dict):
        return None
    entry = entries[0]
    classification = str(entry.get("classification") or "")
    code = str(entry.get("status") or "")
    is_catch_all = code == "ServerIsCatchAll"
    if classification == "Deliverable":
        status = "valid"
    elif classification == "Undeliverable":
        status = "disposable" if entry.get("isDisposableEmailAddress") is True else "invalid"
    elif is_catch_all:
        status = "catch_all"
    else:
        status = "unknown"  # Risky (not catch-all), Unknown, or a custom classification
    return {"status": status, "catch_all": is_catch_all}


async def verify_verifalia(email: str, username: str, password: str) -> Optional[dict]:
    """Verifalia — 25 free checks a day; job-based (submit, then poll).

    Docs: https://verifalia.com/developers/email-verifications/creating-jobs
    and .../retrieving-jobs. ``POST {VERIFALIA_API}/email-validations?waitTime=ms``
    with ``{"entries": [{"inputData": email}]}`` and HTTP Basic auth (a user
    bound to the account, https://verifalia.com/developers/authentication).
    200 → finished; 202 → still running, ``GET /email-validations/{id}?waitTime=ms``
    until ``overview.status`` is ``Completed``. The entry's ``classification``
    is Deliverable / Undeliverable / Risky / Unknown and its ``status`` code
    says why (``ServerIsCatchAll`` is the catch-all verdict). Anything still
    unfinished after the bounded polls is None.
    """
    wait_s = (VERIFALIA_WAIT_MS + VERIFALIA_POLLS * VERIFALIA_POLL_MS) / 1000 + 10
    timeout = httpx.Timeout(connect=10.0, read=wait_s, write=10.0, pool=10.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, auth=(username, password)) as client:
            resp = await client.post(
                f"{VERIFALIA_API}/email-validations",
                params={"waitTime": VERIFALIA_WAIT_MS},
                json={"entries": [{"inputData": email}]},
            )
            if resp.status_code in (401, 402, 403):
                _pause_verifier("verifalia", f"HTTP {resp.status_code}")
            if resp.status_code not in (200, 202):
                return None  # 401/402 (no credits)/403/429...: next verifier
            try:
                snapshot = resp.json()
            except ValueError:
                return None
            if not isinstance(snapshot, dict):
                return None
            verdict = _verifalia_verdict(snapshot)
            polls = 0
            while verdict is None and polls < VERIFALIA_POLLS:
                if str((snapshot.get("overview") or {}).get("status") or "InProgress") != "InProgress":
                    return None  # Completed without entries, Deleted, Expired: nothing to wait for
                job_id = (snapshot.get("overview") or {}).get("id")
                if not job_id:  # 202 also carries the poll URL in Location
                    job_id = str(resp.headers.get("Location") or "").rstrip("/").rsplit("/", 1)[-1]
                if not job_id:
                    return None
                polls += 1
                resp = await client.get(
                    f"{VERIFALIA_API}/email-validations/{job_id}",
                    params={"waitTime": VERIFALIA_POLL_MS},
                )
                if resp.status_code not in (200, 202):
                    return None
                try:
                    snapshot = resp.json()
                except ValueError:
                    return None
                if not isinstance(snapshot, dict):
                    return None
                verdict = _verifalia_verdict(snapshot)
    except httpx.HTTPError as e:
        logger.debug(f"Verifalia request failed for {email}: {e}")
        return None
    if verdict is None:
        logger.debug(f"Verifalia job for {email} not finished within the wait budget")
    return verdict


NEVERBOUNCE_API = "https://api.neverbounce.com/v4.2"


async def verify_neverbounce(email: str, api_key: str) -> Optional[dict]:
    """NeverBounce — ~1,000 free one-time credits.

    Docs: https://developers.neverbounce.com/reference/single-check. ``GET
    {NEVERBOUNCE_API}/single/check?key=&email=`` → ``status`` (success /
    general_failure / auth_failure / temp_unavail / throttle_triggered /
    bad_referrer, errors arrive with HTTP 200), ``result`` (valid / invalid /
    disposable / catchall / unknown) and ``flags`` (``accepts_all``,
    ``role_account``...).
    """
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                f"{NEVERBOUNCE_API}/single/check",
                params={"key": api_key, "email": email},
            )
    except httpx.HTTPError as e:
        logger.debug(f"NeverBounce request failed for {email}: {e}")
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    nb_status = str(data.get("status") or "").lower()
    if nb_status != "success":
        message = str(data.get("message") or "")
        if nb_status == "auth_failure" or "credit" in message.lower():
            _pause_verifier("neverbounce", f"{nb_status}: {message[:150]}")
        return None
    result = _norm_verdict_word(data.get("result"))
    flags = [str(f).lower() for f in (data.get("flags") or []) if isinstance(f, str)]
    is_catch_all = result == "catch_all" or "accepts_all" in flags
    if result not in ("valid", "invalid", "catch_all", "disposable"):
        result = "unknown"
    return {"status": result, "catch_all": is_catch_all}


ABSTRACT_API = "https://emailreputation.abstractapi.com/v1/"
ABSTRACT_MIN_GAP = 1.2  # local: the free plan allows one request per second
_abstract_lock = asyncio.Lock()
_abstract_last = 0.0


async def verify_abstract(email: str, api_key: str) -> Optional[dict]:
    """local: Abstract Email Reputation — 100 free checks a month.

    ``GET {ABSTRACT_API}?api_key=&email=`` → ``email_deliverability.status``
    (deliverable / undeliverable / unknown / risky) and
    ``email_quality.is_catchall``. The free plan allows one request a
    second, so calls are spaced and one 429 is retried; any other error
    (quota used up, bad key) returns None so the next verifier runs.
    """
    global _abstract_last
    loop = asyncio.get_running_loop()
    resp = None
    async with _abstract_lock:
        for attempt in range(2):
            wait = ABSTRACT_MIN_GAP - (loop.time() - _abstract_last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
                    resp = await client.get(ABSTRACT_API, params={"api_key": api_key, "email": email})
            except httpx.HTTPError as e:
                logger.debug(f"Abstract request failed for {email}: {e}")
                return None
            finally:
                _abstract_last = loop.time()
            if resp.status_code != 429:
                break
    if resp is not None and resp.status_code in (401, 402, 403, 422):
        _pause_verifier("abstract", f"HTTP {resp.status_code}: {_error_text(resp)}")
    if resp is None or resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    deliv = data.get("email_deliverability") or {}
    quality = data.get("email_quality") or {}
    if not isinstance(deliv, dict) or not isinstance(quality, dict):
        return None
    status = str(deliv.get("status") or "").lower()
    is_catch_all = quality.get("is_catchall") is True
    if is_catch_all and status in ("deliverable", "risky", "unknown"):
        return {"status": "catch_all", "catch_all": True}
    if status == "deliverable":
        return {"status": "valid", "catch_all": False}
    if status == "undeliverable":
        return {"status": "invalid", "catch_all": False}
    return {"status": "unknown", "catch_all": False}


MAILBOXLAYER_API = "https://apilayer.net/api/check"


async def verify_mailboxlayer(email: str, api_key: str) -> Optional[dict]:
    """local: Mailboxlayer — 100 free checks a month.

    ``GET {MAILBOXLAYER_API}?access_key=&email=&smtp=1`` → ``smtp_check``,
    ``catch_all`` (null on the free plan), ``format_valid``, ``mx_found``;
    errors arrive with HTTP 200 as ``{"success": false, "error": {...}}``.

    Only a positive answer is trusted: its SMTP probe reports
    ``smtp_check: false`` for real Microsoft 365 mailboxes, so a "no" is
    returned as unknown and the next verifier decides. A missing MX or a
    malformed address is a real invalid.
    """
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                MAILBOXLAYER_API,
                params={"access_key": api_key, "email": email, "smtp": 1},
            )
    except httpx.HTTPError as e:
        logger.debug(f"Mailboxlayer request failed for {email}: {e}")
        return None
    if resp.status_code in (401, 403, 429):
        _pause_verifier("mailboxlayer", f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("success") is False or "error" in data:
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        # 101 bad key, 102 inactive, 103 bad function, 104 monthly limit reached
        if err.get("code") in (101, 102, 104):
            _pause_verifier("mailboxlayer", f"error {err.get('code')}: {err.get('type', '')}")
        return None
    if data.get("format_valid") is False or data.get("mx_found") is False:
        return {"status": "invalid", "catch_all": False}
    if data.get("catch_all") is True:
        return {"status": "catch_all", "catch_all": True}
    if data.get("smtp_check") is True:
        return {"status": "valid", "catch_all": False}
    return {"status": "unknown", "catch_all": False}


def has_verifier_key(env) -> bool:
    """local: True when any verifier (API or Hunter) is configured."""
    if env is None:
        return bool(_hunter_api_key())
    keys = ("reoon_api_key", "zerobounce_api_key", "myemailverifier_api_key",
            "neverbounce_api_key", "abstract_api_key", "mailboxlayer_api_key")
    if any(getattr(env, k, "") for k in keys):
        return True
    if getattr(env, "verifalia_username", "") and getattr(env, "verifalia_password", ""):
        return True
    return bool(_hunter_api_key())


async def verify_email_smtp(email: str) -> Optional[bool]:
    """SMTP RCPT check — only trustworthy for small, self-hosted mail servers.

    Returns True (accepted), False (rejected), or None (couldn't tell).
    Port 25 is blocked on most cloud hosts, so this frequently returns None.
    """
    if "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1]
    try:
        mx_host = await get_mx_host(domain)
    except DNSUnavailable:  # local: couldn't tell
        return None
    if not mx_host:
        return None
    smtp = aiosmtplib.SMTP(hostname=mx_host, port=25, timeout=10)
    try:
        await smtp.connect()
        await smtp.ehlo()
        await smtp.mail("verify@example.com")
        code, _ = await smtp.rcpt(email)
        if code == 250:
            return True
        if code in (550, 551, 553):
            return False
        return None
    except Exception as e:
        logger.debug(f"SMTP verification failed for {email}: {e}")
        return None
    finally:
        try:
            await smtp.quit()
        except Exception:
            pass


async def detect_catch_all(domain: str) -> Optional[bool]:
    """Probe a definitely-fake address; if accepted, the domain is catch-all.

    Only works where SMTP probing works at all (small hosts). Returns None
    when we can't tell.
    """
    fake = f"zz-no-such-user-{random.randint(10000, 99999)}@{_clean_domain(domain)}"
    result = await verify_email_smtp(fake)
    if result is True:
        return True   # accepted a fake address → catch-all
    if result is False:
        return False  # rejected a fake address → not catch-all
    return None


def _status_from_verdict(verdict: dict) -> Optional[str]:
    """Map a provider verdict dict to our status, or None if inconclusive."""
    if verdict.get("catch_all"):
        return "risky"
    status = verdict.get("status", "")
    if status in ("valid", "deliverable", "safe"):
        return "verified"
    if status in ("invalid", "undeliverable", "disabled", "disposable", "spamtrap"):
        return "invalid"
    if status in ("catch_all", "catch-all", "accept_all"):
        return "risky"
    return None  # unknown / risky-unknown — inconclusive


# local: Reoon's daily allowance renews every day, so it is spent first; once
# it is gone Reoon silently draws on one-time credits, which never renew, so
# Hunter's monthly verifications go before those. ZeroBounce (smallest free
# tier) is the last paid-ish resort, and an SMTP probe (port 25 is blocked on
# most home connections) comes after every API.
_REOON_BALANCE_TTL = 600  # seconds
_reoon_balance_cache: dict = {}


async def _reoon_daily_left(api_key: str) -> Optional[int]:
    """Reoon's remaining daily credits (cached ~10 min), or None if unknown."""
    import time as _time
    hit = _reoon_balance_cache.get(api_key)
    if hit and _time.monotonic() - hit[0] < _REOON_BALANCE_TTL:
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=API_TIMEOUT) as client:
            resp = await client.get(
                "https://emailverifier.reoon.com/api/v1/check-account-balance/",
                params={"key": api_key},
            )
        left = int((resp.json() or {}).get("remaining_daily_credits"))
    except Exception:
        return None
    _reoon_balance_cache[api_key] = (_time.monotonic(), left)
    return left


def _note_reoon_spent(api_key: str) -> None:
    hit = _reoon_balance_cache.get(api_key)
    if hit and hit[1]:
        _reoon_balance_cache[api_key] = (hit[0], hit[1] - 1)


# local: the owner's cap on PAID Reoon (instant) credits per local day. The
# free daily allowance is not counted. Counter lives in data/reoon_usage.json.
# 0 = no cap. Owner set 1,000/day on 2026-11-10 (was 150, briefly uncapped).
REOON_PAID_PER_DAY = 1000
REOON_USAGE_FILE = os.path.join("data", "reoon_usage.json")


def _reoon_paid_used_today() -> int:
    import json as _json
    try:
        with open(REOON_USAGE_FILE, encoding="utf-8") as f:
            d = _json.load(f)
    except (OSError, ValueError):
        return 0
    return int(d.get("paid", 0)) if d.get("date") == datetime.now().strftime("%Y-%m-%d") else 0


def _note_reoon_paid() -> None:
    import json as _json
    n = _reoon_paid_used_today() + 1
    try:
        os.makedirs(os.path.dirname(REOON_USAGE_FILE) or ".", exist_ok=True)
        with open(REOON_USAGE_FILE, "w", encoding="utf-8") as f:
            _json.dump({"date": datetime.now().strftime("%Y-%m-%d"), "paid": n}, f)
    except OSError:
        pass
    if REOON_PAID_PER_DAY and n == REOON_PAID_PER_DAY:
        logger.info(f"Reoon: daily cap of {REOON_PAID_PER_DAY} paid credits reached; "
                    "Reoon waits until tomorrow")


def _named(name: str, fn):
    """Tag a verifier channel so _verify_candidate can skip it while paused."""
    fn._verifier = name
    return fn


async def _verify_candidate(
    email: str, mx_type: str, env, scarce_ok: bool = True,
) -> tuple[Optional[str], bool]:
    """Run the available verifiers, cheapest-to-lose first.

    Returns (status_or_None, catch_all_seen). local: order is Reoon (daily
    allowance) → MyEmailVerifier (daily) → Verifalia (daily) → Hunter (monthly)
    → ZeroBounce (monthly) → NeverBounce (one-time free credits) → Reoon (paid
    credits, capped per day) → SMTP (self-hosted MX only). Each channel only
    when its key is set. ``scarce_ok`` is kept for callers; the order is fixed.
    """
    reoon_key = getattr(env, "reoon_api_key", "") if env else ""
    zerobounce_key = getattr(env, "zerobounce_api_key", "") if env else ""
    mev_key = getattr(env, "myemailverifier_api_key", "") if env else ""
    verifalia_user = getattr(env, "verifalia_username", "") if env else ""
    verifalia_pass = getattr(env, "verifalia_password", "") if env else ""
    neverbounce_key = getattr(env, "neverbounce_api_key", "") if env else ""
    abstract_key = getattr(env, "abstract_api_key", "") if env else ""
    mailboxlayer_key = getattr(env, "mailboxlayer_api_key", "") if env else ""
    hunter_key = _hunter_api_key()

    catch_all_seen = False
    reoon_daily = None
    paid = False  # local: True only when Reoon confirms its free allowance is gone
    if reoon_key:
        left = await _reoon_daily_left(reoon_key)
        reoon_daily = left is None or left > 0
        paid = left is not None and left <= 0
        if paid and REOON_PAID_PER_DAY and _reoon_paid_used_today() >= REOON_PAID_PER_DAY:
            reoon_key = ""  # local: today's paid cap is used up

    async def reoon():
        verdict = await verify_reoon(email, reoon_key)
        if verdict is not None:
            _note_reoon_spent(reoon_key)
            if paid:
                _note_reoon_paid()
        return verdict

    channels = []
    if reoon_key and reoon_daily:
        channels.append(reoon)
    # local: daily-renewing allowances next (MyEmailVerifier 100/day, Verifalia 25/day)
    if mev_key:
        channels.append(_named("myemailverifier", lambda: verify_myemailverifier(email, mev_key)))
    if verifalia_user and verifalia_pass:
        channels.append(_named("verifalia", lambda: verify_verifalia(email, verifalia_user, verifalia_pass)))
    # local: Abstract's 100 free a month, before the other monthly tiers
    if abstract_key:
        channels.append(_named("abstract", lambda: verify_abstract(email, abstract_key)))
    # local: Mailboxlayer's 100 free a month (only its "yes" is trusted)
    if mailboxlayer_key:
        channels.append(_named("mailboxlayer", lambda: verify_mailboxlayer(email, mailboxlayer_key)))
    if hunter_key:
        channels.append(_named("hunter", lambda: verify_hunter(email, hunter_key)))
    # local: every free allowance before the paid Reoon pack (owner's rule)
    if zerobounce_key:
        channels.append(_named("zerobounce", lambda: verify_zerobounce(email, zerobounce_key)))
    # local: NeverBounce's free credits never renew, so after the monthly ones
    if neverbounce_key:
        channels.append(_named("neverbounce", lambda: verify_neverbounce(email, neverbounce_key)))
    if reoon_key and not reoon_daily:
        channels.append(reoon)

    for channel in channels:
        if getattr(channel, "_verifier", None) and verifier_paused(channel._verifier):
            continue
        verdict = await channel()
        if verdict is None:
            continue
        if verdict.get("catch_all"):
            catch_all_seen = True
        status = _status_from_verdict(verdict)
        if status is not None:
            return status, catch_all_seen

    # Big providers accept everything over SMTP from an unknown IP: no probe.
    if mx_type in ("google", "microsoft", "gateway"):
        return None, catch_all_seen

    smtp = await verify_email_smtp(email)
    if smtp is True:
        # Confirm it's not just a catch-all before trusting "verified".
        if await detect_catch_all(email.split("@")[1]) is True:
            return "risky", True
        return "verified", catch_all_seen
    if smtp is False:
        return "invalid", catch_all_seen
    return None, catch_all_seen


async def verify_published_address(email: str, env=None) -> str:
    """Grade an address the company publishes on its own website.

    Graded like any other address: a catch-all verdict stays "risky", so
    ``send_to_risky`` still decides whether it is sent (a published address
    can be stale). A verifier's invalid verdict wins, and an inconclusive
    check stays an honest guess that is never sent.
    """
    email = (email or "").strip().lower()
    domain = email.partition("@")[2]
    if not domain:
        return "invalid"
    try:
        mx_host = await get_mx_host(domain)
    except DNSUnavailable as e:
        # local: the resolver didn't answer; not a verdict on the domain.
        logger.info(f"DNS for {domain} unavailable ({e}); {email} stays a guess")
        return "guess"
    if not mx_host:
        return "invalid"
    status, _ = await _verify_candidate(email, classify_mx(mx_host), env)
    return status or "guess"


def _belongs_to_someone_else(candidate, pattern, person, domain, other_people, known_emails) -> bool:
    me = (_clean_name_part(person[0]), _clean_name_part(person[1]))
    for email, first, last in known_emails or []:
        if email.strip().lower() == candidate and (_clean_name_part(first), _clean_name_part(last)) != me:
            return True
    for first, last in other_people or []:
        if (_clean_name_part(first), _clean_name_part(last)) == me:
            continue
        if build_email(pattern, first, last, domain) == candidate:
            return True
    return False


# ── Top-level entry point ──

async def find_email(
    first_name: str,
    last_name: str,
    domain: str,
    verify: bool = True,
    env=None,
    state=None,
    known_emails: Optional[list[tuple[str, str, str]]] = None,
    default_pattern: str = DEFAULT_PATTERN,
    other_people: Optional[list[tuple[str, str]]] = None,
) -> EmailResult:
    """Find and honestly grade one email for a person at a company.

    Returns an EmailResult whose ``status`` is verified / risky / guess /
    invalid. When ``verify`` is False (or no verifier is configured), the
    best pattern guess is returned as ``guess`` — never as verified. A
    person's own published address (in ``known_emails``) is used as is,
    and is still graded like any other.

    ``other_people`` are the other people named at the company. A candidate
    one of them could own (jsmith@ for Jane when John Smith works there too,
    or an address published as theirs) is never guessed or verified for
    this person: a verifier would confirm the other person's mailbox.
    """
    domain = _clean_domain(domain)
    if not (first_name and last_name and domain):
        return EmailResult(email="", status="invalid")

    try:
        mx_host = await get_mx_host(domain)
    except DNSUnavailable as e:
        # local: the resolver didn't answer. Not a verdict on the domain, so
        # the address stays a guess (never sent) and is looked up again later.
        guess = build_email(default_pattern, first_name, last_name, domain)
        logger.info(f"Email for {first_name} {last_name}@{domain}: DNS unavailable ({e}); "
                    f"{guess} [guess]")
        return EmailResult(email=guess, status="guess", pattern=default_pattern)
    if not mx_host:
        # No MX → cannot receive mail at all.
        guess = build_email(DEFAULT_PATTERN, first_name, last_name, domain)
        return EmailResult(email=guess, status="invalid", mx_type="none")

    mx_type = classify_mx(mx_host)

    pattern, source, confidence = await derive_pattern(
        domain, known_emails=known_emails, state=state, default_pattern=default_pattern,
    )
    candidate = build_email(pattern, first_name, last_name, domain)
    own = _clean_name_part(first_name), _clean_name_part(last_name)
    own_published = False
    for email, first, last in known_emails or []:
        if (_clean_name_part(first), _clean_name_part(last)) == own \
                and email.split("@")[-1].lower() == domain:
            candidate = email.strip().lower()
            pattern = infer_pattern_from_email(candidate, first, last) or pattern
            own_published = True
            break
    if _belongs_to_someone_else(candidate, pattern, (first_name, last_name), domain,
                                other_people, known_emails):
        logger.info(f"Email for {first_name} {last_name}@{domain}: {candidate} could be "
                    "another named person's mailbox; not guessed")
        return EmailResult(email="", status="guess", pattern=pattern, mx_type=mx_type)
    if not candidate:
        candidate = build_email(DEFAULT_PATTERN, first_name, last_name, domain)
        pattern = DEFAULT_PATTERN

    if state is not None:
        try:
            await state.save_email_pattern(
                domain, pattern=pattern, source=source,
                confidence=confidence, mx_type=mx_type,
            )
        except Exception as e:
            logger.debug(f"Pattern cache write failed for {domain}: {e}")

    if not verify:
        return EmailResult(email=candidate, status="guess", pattern=pattern, mx_type=mx_type)

    # local: a domain already known to be catch-all accepts every address; a
    # verifier would only say "risky" again, so no credit is spent on it.
    cached = None
    if state is not None:
        try:
            cached = await state.get_email_pattern(domain)
        except Exception as e:
            logger.debug(f"Pattern cache read failed for {domain}: {e}")
    if cached and cached.get("is_catch_all") == 1:
        logger.info(f"Email for {first_name} {last_name}@{domain}: {candidate} [risky] "
                    "(domain is catch-all; not re-verified)")
        return EmailResult(email=candidate, status="risky", pattern=pattern, mx_type=mx_type)

    # local: a default-pattern candidate with no evidence of the domain's
    # format is not worth a verifier credit (see VERIFY_DEFAULT_GUESSES).
    weak = source in DEFAULT_SOURCES and not own_published
    if weak and not VERIFY_DEFAULT_GUESSES:
        logger.info(f"Email for {first_name} {last_name}@{domain}: {candidate} [guess] "
                    "(default pattern, no evidence of the domain's format; not verified)")
        return EmailResult(email=candidate, status="guess", pattern=pattern, mx_type=mx_type)

    status, catch_all = await _verify_candidate(candidate, mx_type, env, scarce_ok=not weak)

    if catch_all and state is not None:
        try:
            await state.save_email_pattern(domain, mx_type=mx_type, is_catch_all=1)
        except Exception:
            pass

    if weak and status == "invalid" and state is not None:
        # local: remember the default was wrong here, so the next person at
        # the domain isn't tried with it (derive_pattern keeps it a default).
        rejected = source if source.endswith("_rejected") else f"{source}_rejected"
        try:
            await state.save_email_pattern(
                domain, pattern=pattern, source=rejected, confidence=confidence, mx_type=mx_type,
            )
        except Exception:
            pass

    if status is None:
        # Verification couldn't decide — an honest guess, never "verified".
        status = "guess"

    logger.info(f"Email for {first_name} {last_name}@{domain}: {candidate} [{status}]")
    return EmailResult(email=candidate, status=status, pattern=pattern, mx_type=mx_type)
