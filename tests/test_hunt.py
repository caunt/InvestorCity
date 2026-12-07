"""The endless hunt's bookkeeping, with the game replaced by a script of what each building turned out to be."""

from datetime import datetime

import pytest

from investorcity import workers as wk
from investorcity.config import Settings
from investorcity.errors import Interrupted, TaskFailed
from investorcity.screen import Screen
from investorcity.store import WORKERS_REQUEST, Store


class FakeGame:
    def screen(self, thorough=False):
        return Screen([])

    def enter_screen(self, ctx, target):
        pass

    def save_evidence(self, what, why):
        pass


@pytest.fixture
def hunt(tmp_path, monkeypatch):
    store = Store(tmp_path)
    runner = wk.Workers(FakeGame(), store, Settings(state_dir=tmp_path))
    plan = []

    def fake_pass(w, min_stars, audit, report, cfg, only=0, limit=0, resume=0):
        assert (min_stars, limit, resume, w.kind_misses) == (6, resume + 1, resume, None)
        plan.pop(0)(w, report)
        return 0

    monkeypatch.setattr(wk, "workers_pass", fake_pass)
    runner.request(6, forever=True)

    def step(fn):
        plan.append(fn)
        runner.handle()
        return store.read(WORKERS_REQUEST)

    return step, store, plan


def test_round_and_round(hunt):
    step, store, plan = hunt

    def full(w, r):
        r += ["Bank #1 (retail): 3/3 - A 6*, B 6*, C 6*", "1 buildings checked."]

    def timed_out(w, r):
        w.seen.update({4: 500, 5: 40})
        r += ["Shop #2 (retail): 3/3 - X 4*", "  no applicant with 6* or more within 30 min: kept X 4*", "2 buildings checked."]

    def hired(w, r):
        w.seen.update({4: 900, 6: 1})
        r += ["Lab #3 (production): 10/10 - Q 4*", "  removed Q 4*", "  hired Zed 6*", "3 buildings checked."]

    assert step(full)["done"] == 1
    req = step(timed_out)
    assert req["done"] == 2 and req["round_work"] and req["seen"] == {"4": 500, "5": 40}
    req = step(hired)
    assert req["done"] == 3 and req["hired"] == 1 and req["seen"] == {"4": 1400, "5": 40, "6": 1}
    req = step(lambda w, r: r.append("3 buildings checked."))   # past the end of the list
    assert req["done"] == 0 and req["rounds"] == 1 and not req.get("next_try")


def test_failures_rest_and_kicks_retry(hunt):
    step, store, plan = hunt

    def kicked(w, r):
        raise Interrupted("the game is now Disconnected.")

    def broken(w, r):
        raise TaskFailed("boom")

    assert step(kicked)["done"] == 0
    step(broken)
    step(broken)
    req = step(broken)
    assert req["fails"] == 0 and datetime.fromisoformat(req["next_try"]) > datetime.fromisoformat(req["started"])
    plan.append(lambda w, r: None)
    from investorcity.workers import Workers  # noqa: F401  (resting: the pass is not even called)
    store_before = store.read(WORKERS_REQUEST)
    wk.Workers(FakeGame(), store, Settings(state_dir=store.dir)).handle()
    assert store.read(WORKERS_REQUEST) == store_before and plan   # nothing ran


def test_a_round_with_nothing_to_do_rests_six_hours(hunt):
    step, store, plan = hunt
    step(lambda w, r: r.extend(["Bank #1 (retail): 3/3 - all 6*", "1 buildings checked."]))
    req = step(lambda w, r: r.append("1 buildings checked."))
    rest = datetime.fromisoformat(req["next_try"]) - datetime.fromisoformat(req["started"])
    assert req["rounds"] == 1 and 5.9 * 3600 < rest.total_seconds() < 6.1 * 3600


def test_stop_mid_building(hunt):
    step, store, plan = hunt
    assert step(lambda w, r: (store.delete(WORKERS_REQUEST), r.append("1 buildings checked."))) is None
