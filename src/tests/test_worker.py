"""The worker's main loop. (Its item steps are tested in test_items.py.)"""
import pytest

import worker


class Stop(BaseException):
    """Ends the loop from inside the test, as stopping the process would."""


async def test_an_error_outside_a_run_is_logged_and_the_loop_carries_on(monkeypatch, caplog):
    calls = []

    async def flaky_recovery(db):
        calls.append("recover")
        if len(calls) == 1:
            raise ConnectionError("the database went away")

    async def no_runs(db):
        return None

    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            raise Stop

    monkeypatch.setattr(worker, "recover_stale_runs", flaky_recovery)
    monkeypatch.setattr(worker, "claim_next_run", no_runs)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        await worker.run_worker(client=None, poll_seconds=7)
    assert calls == ["recover", "recover"] and waits == [7, 7]   # the failed pass waited, then went on
    assert "the database went away" in caplog.text


async def test_with_once_an_error_is_raised(monkeypatch):
    async def broken(db):
        raise ConnectionError("the database went away")

    monkeypatch.setattr(worker, "recover_stale_runs", broken)
    with pytest.raises(ConnectionError):
        await worker.run_worker(client=None, once=True)
