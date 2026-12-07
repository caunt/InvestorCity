from datetime import timedelta

from investorcity.events import GameState, apply_events, now


def line(text: str, ago_sec: float = 0) -> str:
    t = now() - timedelta(seconds=ago_sec)
    return f"{t:%Y-%m-%dT%H:%M:%S}.123Z,0.5,1234,6 [FLog::Network] {text}"


def apply(st, *lines):
    apply_events(st, list(lines), retry_min=1, recheck_sec=60, pause_min=60)


def test_join_then_in_game():
    st = GameState()
    apply(st, line("! Joining game '123' place 70476134485723"), line("Connection accepted from 1.2.3.4|5678"))
    assert st.state == "InGame" and st.attempt == 0 and len(st.collect_due) == 3


def test_disconnect():
    st = GameState(state="InGame")
    apply(st, line("Client has been disconnected with reason: Server shut down"))
    assert st.state == "Disconnected" and st.reason == "Server shut down"


def test_another_device_short_retry_then_long_pause():
    st = GameState(state="InGame")
    apply(st, line("Client has been disconnected with reason: Same account launched experience from different device.", 200))
    assert st.state == "Paused" and "retrying in 1 min" in st.reason
    st.state = "InGame"   # the retry reconnected...
    apply(st, line("Connection accepted from 1.2.3.4", 100), line("Client has been disconnected with reason: different device", 70))
    assert st.state == "Paused" and "waiting 60 min" in st.reason   # ...and was kicked again within a minute


def test_other_lines_are_ignored():
    st = GameState(state="InGame")
    apply(st, "no timestamp here", line("something else"))
    assert st.state == "InGame"
