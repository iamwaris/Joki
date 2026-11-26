"""local: Abstract Email Reputation as a free-tier verifier."""
import pytest

from harvey.integrations import email_finder as ef


class Resp:
    def __init__(self, code, data):
        self.status_code = code
        self._data = data

    def json(self):
        return self._data


def fake(monkeypatch, responses, calls):
    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            calls.append((url, params))
            return responses.pop(0)

    monkeypatch.setattr(ef.httpx, "AsyncClient", Client)
    monkeypatch.setattr(ef, "ABSTRACT_MIN_GAP", 0)


def body(status, catchall=None):
    return {"email_deliverability": {"status": status},
            "email_quality": {"is_catchall": catchall}}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,catchall,expected", [
    ("deliverable", None, ("valid", False)),
    ("deliverable", True, ("catch_all", True)),
    ("undeliverable", None, ("invalid", False)),
    ("risky", True, ("catch_all", True)),
    ("unknown", None, ("unknown", False)),
])
async def test_abstract_maps_results(monkeypatch, status, catchall, expected):
    calls = []
    fake(monkeypatch, [Resp(200, body(status, catchall))], calls)
    v = await ef.verify_abstract("jane.doe@example.com", "k")
    assert (v["status"], v["catch_all"]) == expected
    assert calls[0][0] == ef.ABSTRACT_API
    assert calls[0][1] == {"api_key": "k", "email": "jane.doe@example.com"}


@pytest.mark.asyncio
async def test_abstract_retries_one_rate_limit(monkeypatch):
    calls = []
    fake(monkeypatch, [Resp(429, {}), Resp(200, body("deliverable"))], calls)
    v = await ef.verify_abstract("a@example.com", "k")
    assert v["status"] == "valid" and len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 422, 500])
async def test_abstract_errors_are_none(monkeypatch, code):
    fake(monkeypatch, [Resp(code, {"error": {}})], [])
    assert await ef.verify_abstract("a@example.com", "k") is None


@pytest.mark.asyncio
async def test_abstract_sits_after_verifalia_before_hunter(monkeypatch, tmp_path):
    order = []

    def rec(name):
        async def f(email, *keys):
            order.append(name)
            return None
        return f
    for name in ("reoon", "myemailverifier", "verifalia", "abstract", "hunter",
                 "zerobounce", "neverbounce"):
        monkeypatch.setattr(ef, f"verify_{name}", rec(name))
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "h")

    async def daily(key):
        return 0
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(tmp_path / "u.json"))

    class Env:
        reoon_api_key = "r"
        zerobounce_api_key = "z"
        myemailverifier_api_key = ""
        verifalia_username = "vu"
        verifalia_password = "vp"
        neverbounce_api_key = "n"
        abstract_api_key = "a"
    await ef._verify_candidate("a@example.com", "google", Env())
    assert order == ["verifalia", "abstract", "hunter", "zerobounce", "neverbounce", "reoon"]


def test_abstract_key_counts_as_a_verifier(monkeypatch):
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")

    class Env:
        abstract_api_key = "a"
    assert ef.has_verifier_key(Env()) is True


# ── Mailboxlayer ──

@pytest.mark.asyncio
@pytest.mark.parametrize("data,expected", [
    ({"format_valid": True, "mx_found": True, "smtp_check": True, "catch_all": None}, ("valid", False)),
    # a "no" is not trusted (false on real Microsoft 365 mailboxes)
    ({"format_valid": True, "mx_found": True, "smtp_check": False, "catch_all": None}, ("unknown", False)),
    ({"format_valid": True, "mx_found": True, "smtp_check": True, "catch_all": True}, ("catch_all", True)),
    ({"format_valid": True, "mx_found": False, "smtp_check": False}, ("invalid", False)),
    ({"format_valid": False}, ("invalid", False)),
])
async def test_mailboxlayer_maps_results(monkeypatch, data, expected):
    calls = []
    fake(monkeypatch, [Resp(200, data)], calls)
    v = await ef.verify_mailboxlayer("jane.doe@example.com", "k")
    assert (v["status"], v["catch_all"]) == expected
    assert calls[0][0] == "https://apilayer.net/api/check"
    assert calls[0][1] == {"access_key": "k", "email": "jane.doe@example.com", "smtp": 1}


@pytest.mark.asyncio
async def test_mailboxlayer_errors_are_none(monkeypatch):
    fake(monkeypatch, [Resp(200, {"success": False, "error": {"code": 104}})], [])
    assert await ef.verify_mailboxlayer("a@example.com", "k") is None
    fake(monkeypatch, [Resp(500, {})], [])
    assert await ef.verify_mailboxlayer("a@example.com", "k") is None


@pytest.mark.asyncio
async def test_mailboxlayer_sits_after_abstract(monkeypatch, tmp_path):
    order = []

    def rec(name):
        async def f(email, *keys):
            order.append(name)
            return None
        return f
    for name in ("reoon", "verifalia", "abstract", "mailboxlayer", "hunter",
                 "zerobounce", "neverbounce"):
        monkeypatch.setattr(ef, f"verify_{name}", rec(name))
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "h")

    async def daily(key):
        return 0
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(tmp_path / "u.json"))

    class Env:
        reoon_api_key = "r"
        abstract_api_key = "a"
        mailboxlayer_api_key = "m"
    await ef._verify_candidate("a@example.com", "google", Env())
    assert order == ["abstract", "mailboxlayer", "hunter", "reoon"]


# ── pausing a verifier that is out of credits or blocked ──

@pytest.mark.asyncio
async def test_a_restricted_hunter_is_paused_and_skipped(monkeypatch, tmp_path):
    calls = []
    fake(monkeypatch, [Resp(429, {"errors": [{"id": "restricted_account"}]})], calls)
    monkeypatch.setattr(ef, "VERIFIER_PAUSE_FILE", str(tmp_path / "p.json"))
    assert await ef.verify_hunter("a@example.com", "k") is None
    assert ef.verifier_paused("hunter") is True
    assert ef.verifier_paused("abstract") is False

    order = []

    def rec(name):
        async def f(email, *keys):
            order.append(name)
            return None
        return f
    for name in ("abstract", "hunter"):
        monkeypatch.setattr(ef, f"verify_{name}", rec(name))
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "h")

    class Env:
        abstract_api_key = "a"
    await ef._verify_candidate("a@example.com", "google", Env())
    assert order == ["abstract"]


@pytest.mark.asyncio
async def test_abstract_quota_pauses_but_its_rate_limit_does_not(monkeypatch, tmp_path):
    monkeypatch.setattr(ef, "VERIFIER_PAUSE_FILE", str(tmp_path / "p.json"))
    fake(monkeypatch, [Resp(429, {}), Resp(429, {})], [])
    assert await ef.verify_abstract("a@example.com", "k") is None
    assert ef.verifier_paused("abstract") is False
    fake(monkeypatch, [Resp(422, {"error": {"code": "quota_reached"}})], [])
    assert await ef.verify_abstract("a@example.com", "k") is None
    assert ef.verifier_paused("abstract") is True


@pytest.mark.asyncio
async def test_zerobounce_out_of_credits_pauses(monkeypatch, tmp_path):
    monkeypatch.setattr(ef, "VERIFIER_PAUSE_FILE", str(tmp_path / "p.json"))
    fake(monkeypatch, [Resp(200, {"error": "Invalid API key or your account ran out of credits"})], [])
    assert await ef.verify_zerobounce("a@example.com", "k") is None
    assert ef.verifier_paused("zerobounce") is True


def test_a_pause_ends_at_midnight(monkeypatch, tmp_path):
    import json
    p = tmp_path / "p.json"
    monkeypatch.setattr(ef, "VERIFIER_PAUSE_FILE", str(p))
    p.write_text(json.dumps({"hunter": {"until": "2000-01-01T00:00:00", "why": "old"}}))
    assert ef.verifier_paused("hunter") is False


@pytest.mark.asyncio
async def test_no_paid_reoon_cap_when_zero(monkeypatch, tmp_path):
    import json
    from datetime import datetime
    u = tmp_path / "u.json"
    u.write_text(json.dumps({"date": datetime.now().strftime("%Y-%m-%d"), "paid": 5000}))
    monkeypatch.setattr(ef, "REOON_USAGE_FILE", str(u))
    monkeypatch.setattr(ef, "REOON_PAID_PER_DAY", 0)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")

    async def daily(key):
        return 0
    monkeypatch.setattr(ef, "_reoon_daily_left", daily)
    order = []

    async def reoon(email, key):
        order.append("reoon")
        return {"status": "valid", "catch_all": False}
    monkeypatch.setattr(ef, "verify_reoon", reoon)

    class Env:
        reoon_api_key = "r"
    status, _ = await ef._verify_candidate("a@example.com", "google", Env())
    assert status == "verified" and order == ["reoon"]
