"""A held long poll costs nothing while nothing happens, and answers the
moment something does (FoodAssistant-ts2r6.14).

Each of the three long polls used to look every 50 ms for as long as it was
held. They now wait on a signal the writer sets, and look on a slow tick only
as the fallback for a gone caller or a replaced state file."""
import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "service"))

from app.config import settings  # noqa: E402
from app.services import ha_events, screens, timers  # noqa: E402
from app.services.wakeup import Wakeup  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    ha_events.reset()
    timers.clear_all()
    yield
    ha_events.reset()
    timers.clear_all()


def test_wait_returns_on_notify_from_another_thread():
    wake = Wakeup()

    async def run():
        threading.Timer(0.05, wake.notify).start()
        t0 = time.monotonic()
        await wake.wait(5.0)
        return time.monotonic() - t0

    assert asyncio.run(run()) < 1.0


def test_a_change_between_the_look_and_the_wait_is_not_slept_through():
    wake = Wakeup()

    async def run():
        seen = wake.count()
        wake.notify()
        t0 = time.monotonic()
        await wake.wait(5.0, seen)
        return time.monotonic() - t0

    assert asyncio.run(run()) < 0.5


def test_wait_times_out_and_leaves_no_waiter_behind():
    wake = Wakeup()
    asyncio.run(wake.wait(0.05))
    assert not wake._waiters
    wake.notify()  # nothing to wake, nothing raised


def _looks(monkeypatch, module, name):
    calls = {"n": 0}
    real = getattr(module, name)

    def counted(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(module, name, counted)
    return calls


def test_an_idle_event_poll_looks_a_few_times_not_twenty_a_second(monkeypatch):
    calls = _looks(monkeypatch, ha_events, "poll")
    asyncio.run(ha_events.wait_for_events(ha_events.last_id(), timeout=1.2))
    assert calls["n"] <= 5, calls


def test_an_event_ends_the_held_poll_at_once():
    async def run():
        after = ha_events.last_id()
        task = asyncio.ensure_future(ha_events.wait_for_events(after, timeout=10))
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        await asyncio.to_thread(ha_events.add_notification, "Dinner")
        out = await task
        return out, time.monotonic() - t0

    out, took = asyncio.run(run())
    assert [e["message"] for e in out["events"]] == ["Dinner"]
    assert took < 0.3, took


def test_an_idle_timer_poll_looks_a_few_times(monkeypatch):
    calls = _looks(monkeypatch, timers, "poll_events")
    since = timers.poll_events()["last_id"]
    calls["n"] = 0
    asyncio.run(timers.wait_for_events(since, timeout=1.2))
    assert calls["n"] <= 5, calls


def test_a_new_timer_ends_the_held_timer_poll_at_once():
    async def run():
        since = timers.poll_events()["last_id"]
        task = asyncio.ensure_future(timers.wait_for_events(since, timeout=10))
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        timers.create_timer("Eggs", 300)
        out = await task
        return out, time.monotonic() - t0

    out, took = asyncio.run(run())
    assert out["events"] and out["events"][0]["timer"]["label"] == "Eggs"
    assert took < 0.3, took


def test_a_timer_running_out_still_ends_the_poll_on_time():
    async def run():
        timers.create_timer("Tea", 0.4)
        since = timers.poll_events()["last_id"]
        t0 = time.monotonic()
        out = await timers.wait_for_events(since, timeout=10)
        return out, time.monotonic() - t0

    out, took = asyncio.run(run())
    assert [e["type"] for e in out["events"]] == ["finished"]
    assert 0.3 <= took < 1.0, took


def test_an_idle_screen_poll_looks_a_few_times(monkeypatch):
    screens.reset()
    screens.register("key-1", "tab", label="Tablet", kind="tablet")
    calls = _looks(monkeypatch, screens, "poll")
    asyncio.run(screens.wait_for_events("tab", 0, timeout=1.2))
    assert calls["n"] <= 5, calls
    screens.reset()


def test_the_polled_routes_are_matched_first():
    from app.main import app
    from app.routers import current_recipe, events, kiosk_status, setup
    from app.routers import status_icons as status_icons_router
    order = [getattr(r, "original_router", None) for r in app.routes]
    first_setup = order.index(setup.router)
    for polled in (kiosk_status.router, events.router, current_recipe.timers_router,
                   status_icons_router.router):
        assert order.index(polled) < first_setup
