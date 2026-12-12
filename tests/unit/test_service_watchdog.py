from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "service_watchdog.py"
_spec = importlib.util.spec_from_file_location("service_watchdog", _PATH)
assert _spec and _spec.loader
wd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wd)


def test_silent_while_healthy() -> None:
    state, action = wd.decide({}, healthy=True, now=1000.0)
    assert action is None
    assert state == {"failures": 0, "alerted_at": None}


def test_single_failure_below_threshold_does_not_alert() -> None:
    state, action = wd.decide({}, healthy=False, now=1000.0)
    assert action is None
    assert state["failures"] == 1


def test_alert_after_threshold_then_reminder_hourly_then_recovery() -> None:
    state, action = wd.decide({}, healthy=False, now=0.0)
    state, action = wd.decide(state, healthy=False, now=300.0)
    assert action == "ALERT_DOWN"
    assert state["alerted_at"] == 300.0

    # still down, inside the reminder window -> silence
    state, action = wd.decide(state, healthy=False, now=600.0)
    assert action is None

    # after an hour -> one reminder, window restarts
    state, action = wd.decide(state, healthy=False, now=300.0 + 3600.0)
    assert action == "REMINDER_DOWN"
    assert state["alerted_at"] == 300.0 + 3600.0

    # back to healthy after an alert -> one recovery notice, then silence again
    state, action = wd.decide(state, healthy=True, now=5000.0)
    assert action == "RECOVERED"
    state, action = wd.decide(state, healthy=True, now=5300.0)
    assert action is None


def test_flapping_below_threshold_never_alerts() -> None:
    state: dict = {}
    for healthy in (False, True, False, True, False, True):
        state, action = wd.decide(state, healthy=healthy, now=0.0)
        assert action is None


def test_parse_chat_ids_accepts_common_formats() -> None:
    assert wd.parse_chat_ids("[1060834956]") == ["1060834956"]
    assert wd.parse_chat_ids("123,-456") == ["123", "-456"]
    assert wd.parse_chat_ids("") == []


def test_parse_env_file_ignores_comments_and_strips_quotes(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text('# c\nA=1\nB="two"\n\nTITAN_TELEGRAM_ADMIN_CHAT_IDS=[7]\n', encoding="utf-8")
    values = wd.parse_env_file(str(env))
    assert values == {"A": "1", "B": "two", "TITAN_TELEGRAM_ADMIN_CHAT_IDS": "[7]"}


def test_messages_are_persian_and_never_contain_secrets() -> None:
    text = wd.message_for("ALERT_DOWN", container="titan-worker-1", detail="exited/none", failures=2)
    assert "از دسترس خارج" in text
    assert "titan-worker-1" in text
    assert "TOKEN" not in text.upper()
    assert "سالم" in wd.message_for("RECOVERED", container="c", detail="x", failures=0)


def test_run_dry_run_sends_nothing_and_keeps_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(wd, "container_detail", lambda c: (False, "exited/none"))
    sent: list = []
    monkeypatch.setattr(wd, "send_telegram", lambda *a: sent.append(a) or True)
    state_file = tmp_path / "state.json"
    state_file.write_text('{"failures": 1, "alerted_at": null}', encoding="utf-8")
    result = wd.run(
        env_file=str(tmp_path / "missing.env"),
        container="titan-worker-1",
        state_file=str(state_file),
        dry_run=True,
        now=100.0,
    )
    assert result["action"] == "ALERT_DOWN"
    assert sent == []
    assert wd.load_state(str(state_file)) == {"failures": 1, "alerted_at": None}


def test_run_alerts_admins_and_persists_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(wd, "container_detail", lambda c: (False, "exited/none"))
    env = tmp_path / ".env"
    env.write_text("TITAN_TELEGRAM_BOT_TOKEN=abc\nTITAN_TELEGRAM_ADMIN_CHAT_IDS=[11,22]\n", encoding="utf-8")
    calls: list[tuple[str, str]] = []

    def fake_send(token: str, chat_id: str, text: str) -> bool:
        calls.append((token, chat_id))
        return True

    monkeypatch.setattr(wd, "send_telegram", fake_send)
    state_file = tmp_path / "state.json"
    state_file.write_text('{"failures": 1, "alerted_at": null}', encoding="utf-8")
    result = wd.run(env_file=str(env), container="c", state_file=str(state_file), dry_run=False, now=100.0)
    assert result["action"] == "ALERT_DOWN"
    assert calls == [("abc", "11"), ("abc", "22")]
    assert wd.load_state(str(state_file))["alerted_at"] == 100.0


def test_run_keeps_alert_pending_when_delivery_fails(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(wd, "container_detail", lambda c: (False, "exited/none"))
    env = tmp_path / ".env"
    env.write_text("TITAN_TELEGRAM_BOT_TOKEN=abc\nTITAN_TELEGRAM_ADMIN_CHAT_IDS=[11]\n", encoding="utf-8")
    monkeypatch.setattr(wd, "send_telegram", lambda *a: False)
    state_file = tmp_path / "state.json"
    state_file.write_text('{"failures": 1, "alerted_at": null}', encoding="utf-8")
    result = wd.run(env_file=str(env), container="c", state_file=str(state_file), dry_run=False, now=100.0)
    assert result["sent"] == [False]
    # state unchanged -> the same ALERT_DOWN is retried on the next run
    assert wd.load_state(str(state_file))["alerted_at"] is None


@pytest.mark.parametrize("raw", ["", "[]"])
def test_missing_admin_ids_is_reported_not_silent(tmp_path: Path, monkeypatch, raw: str) -> None:
    monkeypatch.setattr(wd, "container_detail", lambda c: (False, "exited/none"))
    env = tmp_path / ".env"
    env.write_text(f"TITAN_TELEGRAM_BOT_TOKEN=abc\nTITAN_TELEGRAM_ADMIN_CHAT_IDS={raw}\n", encoding="utf-8")
    state_file = tmp_path / "state.json"
    state_file.write_text('{"failures": 1, "alerted_at": null}', encoding="utf-8")
    result = wd.run(env_file=str(env), container="c", state_file=str(state_file), dry_run=False, now=100.0)
    assert "error" in result
