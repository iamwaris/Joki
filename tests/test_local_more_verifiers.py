"""local: three more free-tier verifiers (MyEmailVerifier, Verifalia, NeverBounce).

Every HTTP exchange here is a fake ``httpx.AsyncClient``; nothing touches the
network. Covers each service's status mapping, the None-on-trouble rule, the
Verifalia submit-then-poll flow with its bounded wait, the new channel order in
``_verify_candidate``, env loading, and the "a verifier is configured" gate.
"""

import httpx
import pytest

import harvey.integrations.email_finder as ef
from harvey import config as config_mod


# ── a fake httpx client ──

class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, raw=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self._raw = raw

    def json(self):
        if self._raw is not None:
            raise ValueError("not json")
        return self._body


class FakeClient:
    """Replays queued responses; records every request."""
    calls: list = []
    queue: list = []
    init_kwargs: list = []

    def __init__(self, **kw):
        type(self).init_kwargs.append(kw)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def _next(self, method, url, **kw):
        type(self).calls.append((method, url, kw))
        nxt = type(self).queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def get(self, url, **kw):
        return await self._next("GET", url, **kw)

    async def post(self, url, **kw):
        return await self._next("POST", url, **kw)


@pytest.fixture
def fake_http(monkeypatch):
    FakeClient.calls, FakeClient.queue, FakeClient.init_kwargs = [], [], []
    monkeypatch.setattr(ef.httpx, "AsyncClient", FakeClient)
    return FakeClient


# ── MyEmailVerifier ──

MEV_URL = "https://client.myemailverifier.com/verifier/validate_single/jane.doe%40example.com/k1"


def _mev(status, **extra):
    body = {"Address": "jane.doe@example.com", "catch_all": "false", "Status": status,
            "Disposable_Domain": "false", "Role_Based": "false", "Free_Domain": "false",
            "Greylisted": "false", "Diagnosis": "x"}
    body.update(extra)
    return FakeResponse(200, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("status, extra, expected", [
    ("Valid", {}, {"status": "valid", "catch_all": False}),
    ("Invalid", {}, {"status": "invalid", "catch_all": False}),
    ("Catch-All", {"catch_all": "true"}, {"status": "catch_all", "catch_all": True}),
    ("Valid", {"catch_all": "true"}, {"status": "valid", "catch_all": True}),
    ("Unknown", {}, {"status": "unknown", "catch_all": False}),
    ("Grey-Listed", {}, {"status": "unknown", "catch_all": False}),
    ("Valid", {"Disposable_Domain": "true"}, {"status": "disposable", "catch_all": False}),
])
async def test_myemailverifier_maps_statuses(fake_http, status, extra, expected):
    fake_http.queue.append(_mev(status, **extra))
    verdict = await ef.verify_myemailverifier("jane.doe@example.com", "k1")
    assert verdict == expected
    method, url, _ = fake_http.calls[0]
    assert (method, url) == ("GET", MEV_URL)  # email and key in the path, as documented


@pytest.mark.asyncio
async def test_myemailverifier_verdicts_feed_harveys_statuses(fake_http):
    for status, want in (("Valid", "verified"), ("Invalid", "invalid"), ("Catch-All", "risky"),
                         ("Unknown", None)):
        fake_http.queue.append(_mev(status))
        assert ef._status_from_verdict(await ef.verify_myemailverifier("a@example.com", "k")) == want


@pytest.mark.asyncio
async def test_myemailverifier_trouble_is_none(fake_http):
    fake_http.queue += [
        FakeResponse(402, {"error": "no credits"}),
        FakeResponse(200, {"error": "Invalid API key"}),   # 200 with no Status
        FakeResponse(200, raw="<html>"),
        httpx.ConnectError("down"),
    ]
    for _ in range(4):
        assert await ef.verify_myemailverifier("a@example.com", "k") is None


# ── Verifalia ──

def _verifalia(status, classification=None, code=None, job_id="job-1", http=200, **extra):
    body = {"overview": {"id": job_id, "status": status}}
    if classification:
        entry = {"inputData": "jane.doe@example.com", "classification": classification, "status": code}
        entry.update(extra)
        body["entries"] = {"data": [entry]}
    return FakeResponse(http, body)


@pytest.mark.asyncio
@pytest.mark.parametrize("classification, code, extra, expected", [
    ("Deliverable", "Success", {}, {"status": "valid", "catch_all": False}),
    ("Undeliverable", "MailboxDoesNotExist", {}, {"status": "invalid", "catch_all": False}),
    ("Undeliverable", "DomainIsWellKnownDea", {"isDisposableEmailAddress": True},
     {"status": "disposable", "catch_all": False}),
    ("Risky", "ServerIsCatchAll", {}, {"status": "catch_all", "catch_all": True}),
    ("Risky", "MailboxHasInsufficientStorage", {}, {"status": "unknown", "catch_all": False}),
    ("Unknown", "CatchAllValidationTimeout", {}, {"status": "unknown", "catch_all": False}),
    ("Unknown", "SmtpConnectionTimeout", {}, {"status": "unknown", "catch_all": False}),
])
async def test_verifalia_maps_classifications(fake_http, classification, code, extra, expected):
    fake_http.queue.append(_verifalia("Completed", classification, code, **extra))
    verdict = await ef.verify_verifalia("jane.doe@example.com", "user", "pw")
    assert verdict == expected
    method, url, kw = fake_http.calls[0]
    assert (method, url) == ("POST", "https://api.verifalia.com/v2.7/email-validations")
    assert kw["json"] == {"entries": [{"inputData": "jane.doe@example.com"}]}
    assert kw["params"] == {"waitTime": ef.VERIFALIA_WAIT_MS}
    assert fake_http.init_kwargs[0]["auth"] == ("user", "pw")  # HTTP Basic, a dedicated user


@pytest.mark.asyncio
async def test_verifalia_polls_an_accepted_job_until_it_completes(fake_http):
    fake_http.queue += [
        _verifalia("InProgress", http=202),
        _verifalia("InProgress"),
        _verifalia("Completed", "Deliverable", "Success"),
    ]
    verdict = await ef.verify_verifalia("jane.doe@example.com", "user", "pw")
    assert verdict == {"status": "valid", "catch_all": False}
    assert [(m, u) for m, u, _ in fake_http.calls] == [
        ("POST", "https://api.verifalia.com/v2.7/email-validations"),
        ("GET", "https://api.verifalia.com/v2.7/email-validations/job-1"),
        ("GET", "https://api.verifalia.com/v2.7/email-validations/job-1"),
    ]
    assert fake_http.calls[1][2]["params"] == {"waitTime": ef.VERIFALIA_POLL_MS}


@pytest.mark.asyncio
async def test_verifalia_gives_up_after_the_bounded_polls(fake_http):
    fake_http.queue += [_verifalia("InProgress", http=202)] + [_verifalia("InProgress")] * 5
    assert await ef.verify_verifalia("jane.doe@example.com", "user", "pw") is None
    assert len(fake_http.calls) == 1 + ef.VERIFALIA_POLLS
    assert fake_http.queue  # never drained the queue: it really stopped


@pytest.mark.asyncio
async def test_verifalia_takes_the_job_id_from_location_when_the_body_lacks_it(fake_http):
    fake_http.queue += [
        FakeResponse(202, {"overview": {"status": "InProgress"}},
                     headers={"Location": "https://api.verifalia.com/v2.7/email-validations/abc"}),
        _verifalia("Completed", "Undeliverable", "MailboxDoesNotExist", job_id="abc"),
    ]
    assert (await ef.verify_verifalia("a@example.com", "u", "p"))["status"] == "invalid"
    assert fake_http.calls[1][1].endswith("/email-validations/abc")


@pytest.mark.asyncio
async def test_verifalia_trouble_is_none(fake_http):
    fake_http.queue += [
        FakeResponse(401, {}),                       # bad login
        FakeResponse(402, {}),                       # no credits left today
        FakeResponse(200, raw="<html>"),
        httpx.ReadTimeout("slow"),
        _verifalia("Completed"),                     # completed but no entries
        _verifalia("Expired", "Deliverable", "Success"),
    ]
    for _ in range(6):
        assert await ef.verify_verifalia("a@example.com", "u", "p") is None
    assert not fake_http.queue  # one request each: a finished job is never re-polled


# ── NeverBounce ──

def _nb(result, flags=(), status="success"):
    return FakeResponse(200, {"status": status, "result": result, "flags": list(flags),
                              "suggested_correction": "", "execution_time": 300})


@pytest.mark.asyncio
@pytest.mark.parametrize("result, flags, expected", [
    ("valid", ["has_dns", "smtp_connectable"], {"status": "valid", "catch_all": False}),
    ("invalid", [], {"status": "invalid", "catch_all": False}),
    ("disposable", ["disposable_email"], {"status": "disposable", "catch_all": False}),
    ("catchall", ["accepts_all"], {"status": "catch_all", "catch_all": True}),
    ("unknown", ["accepts_all"], {"status": "unknown", "catch_all": True}),
    ("unknown", [], {"status": "unknown", "catch_all": False}),
    ("valid", ["role_account"], {"status": "valid", "catch_all": False}),
])
async def test_neverbounce_maps_results(fake_http, result, flags, expected):
    fake_http.queue.append(_nb(result, flags))
    verdict = await ef.verify_neverbounce("jane.doe@example.com", "nb1")
    assert verdict == expected
    method, url, kw = fake_http.calls[0]
    assert (method, url) == ("GET", "https://api.neverbounce.com/v4.2/single/check")
    assert kw["params"] == {"key": "nb1", "email": "jane.doe@example.com"}


@pytest.mark.asyncio
async def test_neverbounce_errors_arrive_with_http_200_and_are_none(fake_http):
    for status in ("auth_failure", "throttle_triggered", "temp_unavail", "general_failure", "bad_referrer"):
        fake_http.queue.append(FakeResponse(200, {"status": status, "message": "x"}))
        assert await ef.verify_neverbounce("a@example.com", "k") is None
    fake_http.queue += [FakeResponse(500, {}), FakeResponse(200, raw="x"), httpx.ConnectError("down")]
    for _ in range(3):
        assert await ef.verify_neverbounce("a@example.com", "k") is None


# ── the order in _verify_candidate ──

class Env:
    def __init__(self, **kw):
        self.reoon_api_key = kw.get("reoon", "")
        self.zerobounce_api_key = kw.get("zerobounce", "")
        self.myemailverifier_api_key = kw.get("mev", "")
        self.verifalia_username = kw.get("vuser", "")
        self.verifalia_password = kw.get("vpass", "")
        self.neverbounce_api_key = kw.get("neverbounce", "")


ALL = dict(reoon="r", mev="m", vuser="vu", vpass="vp", zerobounce="z", neverbounce="n")


def record_all(monkeypatch, order, answer_from=None):
    """Every verifier records its name and returns None, except ``answer_from``."""
    def rec(name):
        async def f(email, *keys):
            order.append(name)
            if name == answer_from:
                return {"status": "valid", "catch_all": False}
            return None
        return f
    for name in ("reoon", "myemailverifier", "verifalia", "hunter", "zerobounce", "neverbounce"):
        monkeypatch.setattr(ef, f"verify_{name}", rec(name))

    async def smtp(email):
        order.append("smtp")
        return None
    monkeypatch.setattr(ef, "verify_email_smtp", smtp)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "h")


@pytest.mark.asyncio
async def test_free_first_order_with_reoon_daily_allowance_left(monkeypatch, tmp_path):
    order = []
    record_all(monkeypatch, order)

    async def daily(key):
        return 5
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(tmp_path / "u.json"))
    status, _ = await ef._verify_candidate("a@example.com", "other", Env(**ALL))
    assert status is None
    # Reoon's daily allowance first; paid Reoon is not retried once it answered None
    assert order == ["reoon", "myemailverifier", "verifalia", "hunter", "zerobounce",
                     "neverbounce", "smtp"]


@pytest.mark.asyncio
async def test_free_first_order_with_reoon_daily_allowance_gone(monkeypatch, tmp_path):
    order = []
    record_all(monkeypatch, order)

    async def daily(key):
        return 0
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(tmp_path / "u.json"))
    status, _ = await ef._verify_candidate("a@example.com", "google", Env(**ALL))
    assert status is None
    assert order == ["myemailverifier", "verifalia", "hunter", "zerobounce", "neverbounce", "reoon"]


@pytest.mark.asyncio
async def test_the_first_answer_stops_the_chain(monkeypatch, tmp_path):
    order = []
    record_all(monkeypatch, order, answer_from="verifalia")

    async def daily(key):
        return 0
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(tmp_path / "u.json"))
    status, _ = await ef._verify_candidate("a@example.com", "google", Env(**ALL))
    assert status == "verified"
    assert order == ["myemailverifier", "verifalia"]


@pytest.mark.asyncio
async def test_channels_without_keys_are_skipped_and_verifalia_needs_both_halves(monkeypatch, tmp_path):
    order = []
    record_all(monkeypatch, order)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(tmp_path / "u.json"))
    await ef._verify_candidate("a@example.com", "google", Env(mev="m", vuser="vu", neverbounce="n"))
    assert order == ["myemailverifier", "neverbounce"]


@pytest.mark.asyncio
async def test_paid_reoon_cap_still_holds_with_the_new_channels(monkeypatch, tmp_path):
    order = []
    record_all(monkeypatch, order)

    async def daily(key):
        return 0
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(tmp_path / "u.json"))
    monkeypatch.setattr(ef, "REOON_PAID_PER_DAY", 1)

    async def reoon(email, key):
        order.append("reoon")
        return {"status": "valid", "catch_all": False}
    monkeypatch.setattr(ef, "verify_reoon", reoon)
    env = Env(reoon="r", mev="m")
    first, _ = await ef._verify_candidate("a@example.com", "google", env)
    second, _ = await ef._verify_candidate("b@example.com", "google", env)
    assert (first, second) == ("verified", None)
    assert order == ["myemailverifier", "reoon", "myemailverifier"]  # cap reached: no 2nd Reoon


# ── env loading and the "verifier configured" gate ──

def test_load_env_reads_the_new_keys(monkeypatch):
    monkeypatch.setattr(config_mod, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("MYEMAILVERIFIER_API_KEY", " mev ")
    monkeypatch.setenv("VERIFALIA_USERNAME", "vu")
    monkeypatch.setenv("VERIFALIA_PASSWORD", "vp ")
    monkeypatch.setenv("NEVERBOUNCE_API_KEY", "nb")
    env = config_mod.load_env()
    assert (env.myemailverifier_api_key, env.verifalia_username,
            env.verifalia_password, env.neverbounce_api_key) == ("mev", "vu", "vp", "nb")


def test_has_verifier_key_counts_the_new_services(monkeypatch):
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    assert ef.has_verifier_key(Env()) is False
    assert ef.has_verifier_key(Env(mev="m")) is True
    assert ef.has_verifier_key(Env(neverbounce="n")) is True
    assert ef.has_verifier_key(Env(vuser="u")) is False      # password missing
    assert ef.has_verifier_key(Env(vuser="u", vpass="p")) is True
    assert ef.has_verifier_key(Env(zerobounce="z")) is True
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "h")
    assert ef.has_verifier_key(Env()) is True
