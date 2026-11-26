"""local: stretch the free verifier tiers while sending is paused.

Every behaviour here is a local change (grep "local:" in the code): a
default-pattern guess spends no verifier credit, a company's published inbox
is always collected (and the Writer keeps a company to one thread), the
backfill pool is ordered by likelihood and revisits guess-only companies, a
day with deliverable addresses never pauses prospecting, Scout runs instead
of the Writer while sending is paused, DNS trouble is not "no mail server",
guesses are re-verified once a day with leftover credits, discovery waits
while the backfill pool is deep, and committee headings are not people.
"""

import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import dns.resolver
import pytest
import pytest_asyncio

import harvey.agents.scout as scout_mod
import harvey.integrations.email_finder as ef
from harvey.agents.scout import Scout
from harvey.agents.writer import Writer
from harvey.collectors import people
from harvey.integrations.email_finder import find_email
from harvey.main import decide_next_action, unusable_backlog_notice, PROSPECT_BACKLOG
from harvey.models.company import Company
from harvey.models.prospect import COMPANY_INBOX_SOURCE, Prospect
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "local.db"))
        await sm.init_db()
        yield sm


class Env:
    def __init__(self, **kw):
        self.reoon_api_key = kw.get("reoon", "")
        self.zerobounce_api_key = kw.get("zerobounce", "")


@pytest.fixture
def google_mx(monkeypatch):
    async def mx(domain):
        return "aspmx.l.google.com"
    monkeypatch.setattr(ef, "get_mx_host", mx)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")


def no_verifier_calls(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("a verifier was called for a default-pattern guess")
    for name in ("verify_reoon", "verify_zerobounce", "verify_hunter", "verify_email_smtp"):
        monkeypatch.setattr(ef, name, boom)


# ── 1. default-pattern guesses spend no verifier credit ──

@pytest.mark.asyncio
async def test_a_default_pattern_guess_is_not_verified(state, google_mx, monkeypatch):
    monkeypatch.setattr(ef, "VERIFY_DEFAULT_GUESSES", False)  # the free-tier setting
    no_verifier_calls(monkeypatch)
    result = await find_email("Jane", "Doe", "acme.com", env=Env(reoon="k"), state=state)
    assert result.status == "guess" and result.email == "jane.doe@acme.com"
    assert (await state.get_email_pattern("acme.com"))["source"] == "default"


@pytest.mark.asyncio
async def test_an_evidence_backed_pattern_is_still_verified(state, google_mx, monkeypatch):
    await state.save_email_pattern("acme.com", pattern="{fi}{l}", source="site_address", confidence=0.9)
    calls = []

    async def reoon(email, key):
        calls.append(email)
        return {"status": "valid", "catch_all": False}
    monkeypatch.setattr(ef, "verify_reoon", reoon)
    result = await find_email("Jane", "Doe", "acme.com", env=Env(reoon="k"), state=state)
    assert result.status == "verified" and calls == ["jdoe@acme.com"]


@pytest.mark.asyncio
async def test_a_persons_own_published_address_is_verified_even_with_a_default_pattern(
        state, google_mx, monkeypatch):
    calls = []

    async def reoon(email, key):
        calls.append(email)
        return {"status": "valid", "catch_all": False}
    monkeypatch.setattr(ef, "verify_reoon", reoon)
    # "lou2@" matches no named pattern, so derive_pattern falls back to the
    # default; the address itself is evidence and is checked.
    result = await find_email("Lou", "Smith", "acme.com", env=Env(reoon="k"), state=state,
                              known_emails=[("lou2@acme.com", "Lou", "Smith")])
    assert result.status == "verified" and calls == ["lou2@acme.com"]


@pytest.mark.asyncio
async def test_a_known_catch_all_domain_is_risky_without_a_call(state, google_mx, monkeypatch):
    no_verifier_calls(monkeypatch)
    await state.save_email_pattern("acme.com", pattern="{f}.{l}", source="site_address",
                                   confidence=0.9, is_catch_all=1)
    result = await find_email("Jane", "Doe", "acme.com", env=Env(reoon="k"), state=state)
    assert result.status == "risky"


@pytest.mark.asyncio
async def test_with_the_flag_on_a_rejected_default_is_remembered_and_zerobounce_goes_last(
        state, google_mx, monkeypatch):
    monkeypatch.setattr(ef, "VERIFY_DEFAULT_GUESSES", True)
    order = []

    async def zb(email, key):
        order.append("zerobounce")
        return {"status": "invalid", "catch_all": False}

    async def reoon(email, key):
        order.append("reoon")
        return {"status": "unknown", "catch_all": False}
    monkeypatch.setattr(ef, "verify_zerobounce", zb)
    monkeypatch.setattr(ef, "verify_reoon", reoon)
    result = await find_email("Jane", "Doe", "acme.com", env=Env(reoon="k", zerobounce="z"), state=state)
    assert result.status == "invalid"
    assert order == ["reoon", "zerobounce"]       # the scarcest tier asked last
    cached = await state.get_email_pattern("acme.com")
    assert cached["source"] == "default_rejected"
    # Still a default to derive_pattern: never treated as evidence.
    _, source, _ = await ef.derive_pattern("acme.com", state=state)
    assert source in ef.DEFAULT_SOURCES


@pytest.mark.asyncio
async def test_an_evidence_backed_candidate_asks_reoon_daily_first(state, google_mx, monkeypatch):
    # local: Reoon's renewing daily allowance first, ZeroBounce never while it answers
    await state.save_email_pattern("acme.com", pattern="{f}.{l}", source="hunter_domain_search", confidence=0.8)
    order = []

    async def zb(email, key):
        order.append("zerobounce")
        return {"status": "valid", "catch_all": False}

    async def reoon(email, key):
        order.append("reoon")
        return {"status": "valid", "catch_all": False}

    async def daily(key):
        return 5
    monkeypatch.setattr(ef, "verify_zerobounce", zb)
    monkeypatch.setattr(ef, "verify_reoon", reoon)
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    await find_email("Jane", "Doe", "acme.com", env=Env(reoon="k", zerobounce="z"), state=state)
    assert order == ["reoon"]


@pytest.mark.asyncio
async def test_hunter_goes_before_reoon_one_time_credits_and_zerobounce(state, google_mx, monkeypatch):
    # local: daily Reoon used up → Hunter's monthly pool, then one-time Reoon, then ZeroBounce
    await state.save_email_pattern("acme.com", pattern="{f}.{l}", source="hunter_domain_search", confidence=0.8)
    order = []

    def rec(name, verdict):
        async def f(email, key):
            order.append(name)
            return verdict
        return f

    async def daily(key):
        return 0
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "h")
    monkeypatch.setattr(ef, "verify_hunter", rec("hunter", None))
    monkeypatch.setattr(ef, "verify_reoon", rec("reoon", None))
    monkeypatch.setattr(ef, "verify_zerobounce", rec("zerobounce", {"status": "valid", "catch_all": False}))
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    await find_email("Jane", "Doe", "acme.com", env=Env(reoon="k", zerobounce="z"), state=state)
    assert order == ["hunter", "zerobounce"]  # free ZeroBounce before paid Reoon


# ── 6. Hunter: strategy off by default, domain-search pattern cached ──

@pytest.mark.asyncio
async def test_hunter_named_contacts_strategy_is_off_by_default():
    brain = SimpleNamespace(load_skills_for_agent=lambda name: "")
    st = SimpleNamespace(log_action=AsyncMock())
    config = SimpleNamespace(channels=SimpleNamespace(linkedin=SimpleNamespace(enabled=False)))
    scout = Scout(brain, st, config, SimpleNamespace(linkedin_email=""))
    for name in ("hunter", "known_companies", "hiring_boards", "company_discovery"):
        setattr(scout, f"_prospect_via_{name}", AsyncMock(return_value=0))
    scout._reverify_guesses = AsyncMock(return_value=0)
    assert scout_mod.HUNTER_NAMED_CONTACTS_ENABLED is False
    await scout.run()
    scout._prospect_via_hunter.assert_not_awaited()
    scout._prospect_via_known_companies.assert_awaited_once()
    scout._reverify_guesses.assert_awaited_once()


@pytest.mark.asyncio
async def test_hunter_domain_search_caches_the_pattern(state, monkeypatch):
    class Resp:
        status_code = 200

        def json(self):
            return {"data": {"pattern": "{f}{last}", "emails": [
                {"value": "jdoe@acme.com", "first_name": "Jane", "last_name": "Doe"}]}}

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            return Resp()

    monkeypatch.setattr(ef.httpx, "AsyncClient", Client)
    people_found = await ef.hunter_domain_people("acme.com", "key", state=state)
    assert len(people_found) == 1
    cached = await state.get_email_pattern("acme.com")
    assert cached["pattern"] == "{fi}{l}" and cached["source"] == "hunter_domain_search"


# ── 7. DNS: only "no such domain / no mail host" is invalid ──

@pytest.fixture
def fresh_mx_cache(monkeypatch):
    monkeypatch.setattr(ef, "_mx_cache", {})


def resolver(behaviour: dict):
    """A stand-in for ef._resolve: {rdtype: answers list | exception}."""
    async def _resolve(domain, rdtype):
        out = behaviour.get(rdtype)
        if isinstance(out, Exception):
            raise out
        return out or []
    return _resolve


@pytest.mark.asyncio
async def test_nxdomain_means_no_mail_and_is_cached(fresh_mx_cache, monkeypatch):
    monkeypatch.setattr(ef, "_resolve", resolver({"MX": dns.resolver.NXDOMAIN()}))
    assert await ef.get_mx_host("gone.example") is None
    assert ef._mx_cache["gone.example"] is None


@pytest.mark.asyncio
async def test_no_mx_but_an_a_record_is_an_implicit_mail_host(fresh_mx_cache, monkeypatch):
    monkeypatch.setattr(ef, "_resolve", resolver({"MX": dns.resolver.NoAnswer(), "A": ["203.0.113.10"]}))
    assert await ef.get_mx_host("small.example") == "small.example"
    assert ef.classify_mx("small.example") == "other"


@pytest.mark.asyncio
async def test_no_mx_and_no_address_record_is_invalid(fresh_mx_cache, monkeypatch):
    monkeypatch.setattr(ef, "_resolve", resolver({
        "MX": dns.resolver.NoAnswer(), "A": dns.resolver.NoAnswer(), "AAAA": dns.resolver.NoAnswer()}))
    assert await ef.get_mx_host("parked.example") is None


@pytest.mark.parametrize("error", [
    dns.resolver.LifetimeTimeout(), dns.resolver.NoNameservers(), dns.resolver.Timeout(),
    OSError("resolver down"),
])
@pytest.mark.asyncio
async def test_a_resolver_failure_is_not_cached_and_grades_the_address_a_guess(
        fresh_mx_cache, monkeypatch, error):
    monkeypatch.setattr(ef, "_resolve", resolver({"MX": error}))
    with pytest.raises(ef.DNSUnavailable):
        await ef.get_mx_host("flaky.example")
    assert "flaky.example" not in ef._mx_cache
    assert await ef.verify_published_address("info@flaky.example") == "guess"
    result = await find_email("Jane", "Doe", "flaky.example", env=Env(reoon="k"))
    assert result.status == "guess" and result.email == "jane.doe@flaky.example"
    assert await ef.verify_email_smtp("jane.doe@flaky.example") is None


# ── 4. the backlog pause needs a day with NO deliverable prospect ──

async def add(state, n, email, email_status, status="new", **kw):
    return await state.add_prospect(Prospect(
        first_name=f"P{n}", last_name="Doe", title="Owner", company=f"Co{n}",
        email=email, email_status=email_status, status=status, **kw))


CONFIG = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(
    provider="gmail", require_approval=True, enabled=True)))


@pytest.mark.asyncio
async def test_a_day_with_one_deliverable_prospect_keeps_prospecting(state):
    for n in range(PROSPECT_BACKLOG):
        await add(state, n, f"p{n}@co{n}.test", "guess")
    # The one verified prospect was already taken by the Writer.
    await add(state, 999, "v@verified.test", "verified", status="queued")
    summary = await state.get_state_summary()
    assert summary["recent_unusable_prospects"] >= PROSPECT_BACKLOG
    assert summary["recent_deliverable_prospects"] == 1
    assert unusable_backlog_notice(summary) == ""
    assert await decide_next_action(None, state, CONFIG, summary=summary) == "prospect"


@pytest.mark.asyncio
async def test_a_day_with_no_deliverable_prospect_still_pauses(state):
    for n in range(PROSPECT_BACKLOG):
        await add(state, n, f"p{n}@co{n}.test", "guess")
    summary = await state.get_state_summary()
    assert summary["recent_deliverable_prospects"] == 0
    notice = unusable_backlog_notice(summary)
    assert "none of them has a verified or catch-all email" in notice
    assert await decide_next_action(None, state, CONFIG, summary=summary) == "idle"


# ── 3 & 8. the backfill pool: likeliest first, guess-only companies revisited ──

async def company(state, domain, profiled=False):
    cid = await state.add_company(Company(name=domain, domain=domain, website=f"https://{domain}"))
    if profiled:
        await state.mark_company_profiled(cid)
    return cid


async def observe(state, cid, code):
    from harvey.signals import seed_signal_catalog
    await seed_signal_catalog(state)   # the vocabulary trigger rejects unknown codes
    await state.add_observations([{"signal_code": code, "company_id": cid, "collector": "profile",
                                   "value_num": 1, "value_text": "x", "confidence": 1.0}])


@pytest.mark.asyncio
async def test_backfill_pool_is_ordered_by_likelihood(state):
    unseen = await company(state, "unseen.example")
    unreachable = await company(state, "unreachable.example", profiled=True)
    form = await company(state, "form.example", profiled=True)
    await observe(state, form, "CONTACT_FORM_URL")
    owner = await company(state, "owner.example", profiled=True)
    await observe(state, owner, "LIKELY_OWNER")
    await observe(state, owner, "TECH_STACK")
    reached = await company(state, "reached.example", profiled=True)
    await observe(state, reached, "TECH_STACK")

    order = [c["domain"] for c in await state.companies_needing_prospects(limit=10)]
    # unseen and reached tie (no evidence, never visited): either order is fine
    assert order[:2] == ["owner.example", "form.example"]
    assert set(order[2:4]) == {"unseen.example", "reached.example"}
    assert order[4] == "unreachable.example"
    assert await state.count_companies_needing_prospects() == 5


@pytest.mark.asyncio
async def test_backfill_rotation_is_kept_within_a_tier(state):
    import aiosqlite
    first = await company(state, "first.example")
    second = await company(state, "second.example")
    never = await company(state, "never.example")
    async with aiosqlite.connect(state.db_path) as db:
        await db.execute("UPDATE companies SET prospects_checked_at = datetime('now', '-40 days') WHERE id = ?", (first,))
        await db.execute("UPDATE companies SET prospects_checked_at = datetime('now', '-20 days') WHERE id = ?", (second,))
        await db.commit()
    order = [c["domain"] for c in await state.companies_needing_prospects(limit=10)]
    assert order == ["never.example", "first.example", "second.example"]


@pytest.mark.asyncio
async def test_a_company_with_only_guessed_or_bounced_prospects_is_revisited_once_stale(state):
    guessed = await company(state, "guessed.example")
    await add(state, 1, "p1@guessed.example", "guess", company_id=guessed)
    await add(state, 2, "p2@guessed.example", "invalid", company_id=guessed)
    covered = await company(state, "covered.example")
    await add(state, 3, "p3@covered.example", "verified", company_id=covered)
    taken = await company(state, "taken.example")
    await add(state, 4, "p4@taken.example", "guess", status="contacted", company_id=taken)

    pool = [c["domain"] for c in await state.companies_needing_prospects(limit=10)]
    assert pool == ["guessed.example"]
    # A visit marks it checked: it leaves the pool until the stale period passes.
    await state.mark_prospects_checked(guessed)
    assert await state.companies_needing_prospects(limit=10) == []
    assert await state.count_companies_needing_prospects() == 0


# ── 8. once a day, guesses that gained evidence are re-verified ──

@pytest.mark.asyncio
async def test_only_guesses_with_evidence_or_a_published_inbox_are_reverified(state):
    import aiosqlite
    backed = await company(state, "backed.example")
    await state.save_email_pattern("backed.example", pattern="{f}.{l}", source="site_address", confidence=0.9)
    bare = await company(state, "bare.example")
    await state.save_email_pattern("bare.example", pattern="{f}.{l}", source="default", confidence=0.3)
    inboxed = await company(state, "inboxed.example")
    p_backed = await add(state, 1, "p1@backed.example", "guess", company_id=backed)
    await add(state, 2, "p2@bare.example", "guess", company_id=bare)
    p_inbox = await state.add_prospect(Prospect(email="info@inboxed.example", email_status="guess",
                                                title="General inbox", source=COMPANY_INBOX_SOURCE,
                                                company_id=inboxed, company="Inboxed"))
    p_queued = await add(state, 3, "p3@backed.example", "guess", company_id=backed)
    await state.add_outbox_item(prospect_id=p_queued, to_email="p3@backed.example", subject="s",
                                body="b", send_at="2026-01-01T00:00:00")
    p_fresh = await add(state, 4, "p4@backed.example", "guess", company_id=backed)
    async with aiosqlite.connect(state.db_path) as db:   # everything but p4 is older than the cooldown
        await db.execute("UPDATE prospects SET updated_at = datetime('now', '-3 days') WHERE id != ?", (p_fresh,))
        await db.commit()

    due = await state.guess_prospects_to_reverify(limit=10, weak_sources=ef.WEAK_SOURCES)
    assert sorted(p.id for p in due) == sorted([p_backed, p_inbox])


def reverify_scout(state, env):
    scout = Scout.__new__(Scout)
    scout.state, scout.env = state, env
    return scout


@pytest.mark.asyncio
async def test_reverification_runs_once_a_day_and_updates_statuses(state, monkeypatch):
    import aiosqlite
    cid = await company(state, "backed.example")
    await state.save_email_pattern("backed.example", pattern="{f}.{l}", source="site_address", confidence=0.9)
    p1 = await add(state, 1, "p1@backed.example", "guess", company_id=cid)
    p2 = await add(state, 2, "p2@backed.example", "guess", company_id=cid)
    async with aiosqlite.connect(state.db_path) as db:
        await db.execute("UPDATE prospects SET updated_at = datetime('now', '-3 days')")
        await db.commit()
    verdicts = {"p1@backed.example": "verified", "p2@backed.example": "guess"}
    calls = []

    async def graded(email, env=None):
        calls.append(email)
        return verdicts[email]
    monkeypatch.setattr(scout_mod, "verify_published_address", graded)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    monkeypatch.setattr(scout_mod, "REVERIFY_GUESSES_PER_DAY", 10)  # local: paused (0) in production

    scout = reverify_scout(state, Env(reoon="k"))
    assert await scout._reverify_guesses() == 1
    assert sorted(calls) == ["p1@backed.example", "p2@backed.example"]
    assert (await state.get_prospect(p1)).email_status == "verified"
    assert (await state.get_prospect(p2)).email_status == "guess"
    # The same day: nothing more, however many guesses remain.
    assert await scout._reverify_guesses() == 0
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_reverification_needs_a_verifier_key(state, monkeypatch):
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    cid = await company(state, "backed.example")
    await state.save_email_pattern("backed.example", pattern="{f}.{l}", source="site_address", confidence=0.9)
    await add(state, 1, "p1@backed.example", "guess", company_id=cid)
    scout = reverify_scout(state, Env())
    assert await scout._reverify_guesses() == 0
    assert await state.get_setting(scout_mod.REVERIFY_GUESSES_DAY_KEY, "") == ""


# ── 9. a deep backfill pool skips company discovery ──

@pytest.mark.asyncio
async def test_discovery_is_skipped_while_the_backfill_pool_is_deep():
    scout = Scout.__new__(Scout)
    scout.state = SimpleNamespace(count_companies_needing_prospects=AsyncMock(
        return_value=scout_mod.BACKFILL_POOL_SKIP_DISCOVERY + 1))
    scout._find_companies_via_search = AsyncMock(side_effect=AssertionError("searched anyway"))
    scout._find_companies_via_directories = AsyncMock(side_effect=AssertionError("searched anyway"))
    assert await scout._prospect_via_company_discovery() == 0


@pytest.mark.asyncio
async def test_discovery_runs_when_the_pool_is_shallow():
    scout = Scout.__new__(Scout)
    scout.state = SimpleNamespace(count_companies_needing_prospects=AsyncMock(
        return_value=scout_mod.BACKFILL_POOL_SKIP_DISCOVERY))
    scout._find_companies_via_search = AsyncMock(return_value=[])
    scout._find_companies_via_directories = AsyncMock(return_value=[])
    assert await scout._prospect_via_company_discovery() == 0
    scout._find_companies_via_search.assert_awaited_once()


# ── 2. the Writer keeps a company to one cold thread ──

def inbox(**kw):
    base = dict(email="info@acme.example", company="Acme", title="General inbox",
                source=COMPANY_INBOX_SOURCE, email_status="verified")
    return Prospect(**{**base, **kw})


@pytest.mark.asyncio
async def test_the_inbox_waits_while_a_named_contact_is_deliverable(state):
    cid = await company(state, "acme.example")
    owner = Prospect(first_name="Jo", last_name="Li", title="Owner", email="jo@acme.example",
                     email_status="verified", company_id=cid, status="queued")
    await state.add_prospect(owner)
    box = inbox(company_id=cid)
    await state.add_prospect(box)
    writer = Writer.__new__(Writer)
    writer.state = state
    assert await writer._drop_inboxes_with_a_named_contact([owner, box]) == [owner]


@pytest.mark.asyncio
async def test_the_inbox_is_written_to_when_nobody_named_is_deliverable(state):
    cid = await company(state, "acme.example")
    owner = Prospect(first_name="Jo", last_name="Li", title="Owner", email="jo@acme.example",
                     email_status="invalid", company_id=cid)
    await state.add_prospect(owner)
    box = inbox(company_id=cid)
    await state.add_prospect(box)
    writer = Writer.__new__(Writer)
    writer.state = state
    assert await writer._drop_inboxes_with_a_named_contact([box]) == [box]
    # Another company's owner is no reason to hold this inbox.
    other = await company(state, "other.example")
    await state.add_prospect(Prospect(first_name="Al", last_name="Bo", title="Owner",
                                      email="al@other.example", email_status="verified", company_id=other))
    assert await writer._drop_inboxes_with_a_named_contact([box]) == [box]


# ── 10. committee headings and quoted customers are not people ──

@pytest.mark.parametrize("text", [
    "Vice Chair (Finance)", "Jane Doe (Chair)", "Jane Doe – John Smith", "Jane Doe — John Smith",
    "Owner - Mary Lee", "Board Committee", "Vice Chair", "Trustee Smith",
])
def test_headings_and_paired_names_are_not_a_person(text):
    assert people.split_person_name(text) is None


@pytest.mark.parametrize("text, expected", [
    ("Mary-Jane O'Neil", ("Mary-Jane", "O'Neil")),
    ("Jean-Luc Dubois", ("Jean-Luc", "Dubois")),
    ("Anne O’Brien", ("Anne", "O’Brien")),
])
def test_hyphens_and_apostrophes_inside_a_name_are_fine(text, expected):
    assert people.split_person_name(text) == expected


def test_card_titles_with_a_qualifier_or_second_name_are_dropped():
    scout = Scout.__new__(Scout)
    html = """
    <div class="team-member"><h3>Pat Kim</h3><p>Owner (Retired)</p><p>Owner</p></div>
    <div class="team-member"><h3>Sam Roe</h3><p>Vice Chair – Lee Park</p></div>
    <div class="testimonials"><div class="team-member"><h3>Ava Quinn</h3><p>CEO</p></div></div>
    """
    found = scout._people_from_cards([("https://acme.example/team", html)])
    assert [(p["first_name"], p["title"]) for p in found] == [("Pat", "Owner"), ("Sam", "")]


def test_a_name_and_a_junk_title_on_consecutive_lines_is_not_a_contact():
    html = "<p>Pat Kim</p><p>Vice Chair (Finance)</p><p>Sam Roe</p><p>Owner</p>"
    found = people.people_from_lines(html, domain="acme.example")
    assert [(p["first_name"], p["title"]) for p in found] == [("Sam", "Owner")]


# ── local: daily cap on paid Reoon credits ──

@pytest.mark.asyncio
async def test_paid_reoon_stops_at_the_daily_cap(google_mx, monkeypatch, tmp_path):
    calls = []

    async def reoon(email, key):
        calls.append(email)
        return {"status": "valid", "catch_all": False}

    async def none_left(key):
        return 0
    monkeypatch.setattr(ef, "verify_reoon", reoon)
    monkeypatch.setattr(ef, "_reoon_daily_left", none_left)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(tmp_path / "reoon_usage.json"))
    monkeypatch.setattr(ef, "REOON_PAID_PER_DAY", 2)
    env = Env(reoon="k")
    results = [await ef._verify_candidate(f"p{i}@example.com", "google", env) for i in range(3)]
    assert len(calls) == 2
    assert results[0][0] == "verified" and results[2][0] is None


@pytest.mark.asyncio
async def test_paused_guesses_still_recheck_published_inboxes(state, monkeypatch):
    """local (2026-11-12): with person guesses paused (0), only addresses the
    company published on its own site are re-checked; the rest wait for the
    owner's manual MyEmailVerifier upload."""
    import aiosqlite
    cid = await company(state, "backed.example")
    await state.save_email_pattern("backed.example", pattern="{f}.{l}", source="site_address", confidence=0.9)
    await add(state, 1, "p1@backed.example", "guess", company_id=cid)
    await add(state, 2, "info@backed.example", "guess", company_id=cid, source="company_inbox")
    async with aiosqlite.connect(state.db_path) as db:
        await db.execute("UPDATE prospects SET updated_at = datetime('now', '-3 days')")
        await db.commit()
    calls = []

    async def graded(email, env=None):
        calls.append(email)
        return "verified"
    monkeypatch.setattr(scout_mod, "verify_published_address", graded)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    monkeypatch.setattr(scout_mod, "REVERIFY_GUESSES_PER_DAY", 0)
    scout = reverify_scout(state, Env(reoon="k"))
    assert await scout._reverify_guesses() == 1
    assert calls == ["info@backed.example"]
