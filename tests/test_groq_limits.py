import pytest

from callsense import groq_limits as gl


class FakeRateLimit(Exception):
    status_code = 429


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Fake clock: sleep() records the wait and moves time forward instantly."""
    slept, clock = [], [1_000_000.0]

    def fake_sleep(s):
        slept.append(s)
        clock[0] += s

    monkeypatch.setattr(gl.time, "sleep", fake_sleep)
    monkeypatch.setattr(gl.time, "time", lambda: clock[0])
    gl._window.clear()
    gl.EVENTS.clear()
    return slept


def test_parse_duration():
    assert gl._parse_duration("41.4s") == pytest.approx(41.4)
    assert gl._parse_duration("1m23.5s") == pytest.approx(83.5)
    assert gl._parse_duration("610ms") == pytest.approx(0.61)
    assert gl._parse_duration("2h5m") == 7500


def test_waits_on_429_then_succeeds(no_sleep):
    calls = {"n": 0}
    messages = []

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise FakeRateLimit("Rate limit reached ... tokens per minute (TPM) ... Please try again in 12.5s.")
        return "ok"

    with gl.wait_notifier(messages.append):
        assert gl.call_with_limits(flaky, est_tokens=100, label="test") == "ok"
    assert calls["n"] == 2
    assert no_sleep and no_sleep[0] == pytest.approx(13.0)
    assert any("waiting 13s" in m for m in messages)
    assert [e["event"] for e in gl.EVENTS] == ["waiting", "resumed"]


def test_daily_limit_stops_instead_of_hanging(no_sleep):
    def exhausted():
        raise FakeRateLimit("Rate limit reached ... tokens per day (TPD) ... Please try again in 7m30s.")

    with pytest.raises(gl.GroqDailyLimit):
        gl.call_with_limits(exhausted, est_tokens=100, label="test")
    assert not no_sleep


def test_proactive_budget_pauses_before_calling(no_sleep, monkeypatch):
    monkeypatch.setattr(gl, "TPM_LIMIT", 1000)
    gl.call_with_limits(lambda: "a", est_tokens=800, label="first")
    gl.call_with_limits(lambda: "b", est_tokens=800, label="second")  # would exceed 1000 -> waits
    assert len(no_sleep) == 1 and no_sleep[0] > 50
