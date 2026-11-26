"""local: with sending paused and nothing to reply to, the mailbox is left alone.

Owner's request (2026-11-11): while the kill switch is set and nothing has
gone out, reading the inbox every cycle only risks a sign-in hiccup. Any
recent send or open conversation keeps it read, so stop-on-reply still runs.
"""

import pytest
import pytest_asyncio

from harvey.main import inbox_idle_while_paused
from harvey.state import StateManager


@pytest_asyncio.fixture
async def state(tmp_path):
    s = StateManager(str(tmp_path / "h.db"))
    await s.init_db()
    return s


async def _sent(state, when_sql: str):
    async with state._connect() as db:
        await db.execute(
            "INSERT INTO outbox (id, prospect_id, to_email, subject, body, status, "
            f"send_at, sent_at) VALUES ('o1', 'p1', 'a@example.com', 's', 'b', 'sent', "
            f"datetime('now'), {when_sql})"
        )
        await db.commit()


@pytest.mark.asyncio
async def test_paused_with_nothing_sent_skips_the_inbox(state):
    await state.set_setting("sending_paused", "paused manually")
    assert await inbox_idle_while_paused(state, {}) is True


@pytest.mark.asyncio
async def test_not_paused_reads_the_inbox(state):
    assert await inbox_idle_while_paused(state, {}) is False


@pytest.mark.asyncio
async def test_an_open_conversation_keeps_the_inbox_read(state):
    await state.set_setting("sending_paused", "paused manually")
    summary = await state.get_state_summary()
    summary["open_conversations"] = 1
    assert await inbox_idle_while_paused(state, summary) is False


@pytest.mark.asyncio
async def test_a_recent_send_keeps_the_inbox_read(state):
    await state.set_setting("sending_paused", "paused manually")
    await _sent(state, "datetime('now', '-3 days')")
    assert await inbox_idle_while_paused(state, {}) is False


@pytest.mark.asyncio
async def test_an_old_send_no_longer_does(state):
    await state.set_setting("sending_paused", "paused manually")
    await _sent(state, "datetime('now', '-45 days')")
    assert await inbox_idle_while_paused(state, {}) is True


@pytest.mark.asyncio
async def test_a_failure_errs_toward_reading(state):
    class Broken:
        async def get_state_summary(self):
            raise RuntimeError("db locked")
    assert await inbox_idle_while_paused(Broken(), {}) is False
