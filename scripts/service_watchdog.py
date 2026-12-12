#!/usr/bin/env python3
"""Host-side service-down watchdog (critical failures only).

Runs OUTSIDE the worker container, because a dead container cannot report its own
death. Intended cron (every 5 minutes, on the Production host):

    */5 * * * * root python3 /opt/titan/scripts/service_watchdog.py >> /var/log/titan-watchdog.log 2>&1

Behaviour (silence while healthy is the normal state):
- The worker must be ``running`` AND Docker health ``healthy``. Anything else is a failed check.
- ALERT_DOWN is sent to the admin chat(s) after ``FAIL_THRESHOLD`` consecutive failed checks.
- REMINDER_DOWN is repeated at most once per ``REMINDER_SECONDS`` while still down.
- RECOVERED is sent once when the service returns to healthy after an alert.

Secrets are read from the env file at runtime and never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_ENV_FILE = "/opt/titan/.env"
DEFAULT_CONTAINER = "titan-worker-1"
DEFAULT_STATE_FILE = "/var/lib/titan-watchdog/state.json"
FAIL_THRESHOLD = 2
REMINDER_SECONDS = 3600


def parse_env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def parse_chat_ids(raw: str) -> list[str]:
    """Accepts ``[123, 456]``, ``123,456`` or ``123``; returns string ids."""
    return re.findall(r"-?\d+", raw or "")


def decide(
    state: dict[str, Any],
    *,
    healthy: bool,
    now: float,
    fail_threshold: int = FAIL_THRESHOLD,
    reminder_seconds: float = REMINDER_SECONDS,
) -> tuple[dict[str, Any], str | None]:
    """Pure transition function. Returns (new_state, action or None)."""
    alerted_at = state.get("alerted_at")
    if healthy:
        action = "RECOVERED" if alerted_at is not None else None
        return {"failures": 0, "alerted_at": None}, action

    failures = int(state.get("failures", 0)) + 1
    if failures < fail_threshold:
        return {"failures": failures, "alerted_at": alerted_at}, None
    if alerted_at is None:
        return {"failures": failures, "alerted_at": now}, "ALERT_DOWN"
    if now - float(alerted_at) >= reminder_seconds:
        return {"failures": failures, "alerted_at": now}, "REMINDER_DOWN"
    return {"failures": failures, "alerted_at": alerted_at}, None


def message_for(action: str, *, container: str, detail: str, failures: int) -> str:
    if action == "ALERT_DOWN":
        return (
            "🚨 سرویس تایتان از دسترس خارج است\n"
            f"کانتینر: {container}\n"
            f"وضعیت: {detail}\n"
            f"بررسی‌های ناسالم پیاپی: {failures}\n"
            "اقدام: docker ps و docker logs titan-worker-1 را بررسی کنید."
        )
    if action == "REMINDER_DOWN":
        return f"⏳ هنوز از دسترس خارج است ({container}، وضعیت: {detail}، بررسی ناسالم: {failures})"
    if action == "RECOVERED":
        return f"✅ سرویس تایتان برگشت و سالم است ({container})."
    raise ValueError(f"unknown action: {action}")


def container_detail(container: str) -> tuple[bool, str]:
    """(healthy, human-readable state). Missing container or daemon error => unhealthy."""
    try:
        completed = subprocess.run(
            [
                "docker",
                "inspect",
                "-f",
                "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                container,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"docker error: {type(exc).__name__}"
    if completed.returncode != 0:
        return False, "container not found"
    status, _, health = completed.stdout.strip().partition(" ")
    return (status == "running" and health == "healthy"), f"{status}/{health or 'none'}"


def send_telegram(token: str, chat_id: str, text: str) -> bool:
    data = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 - fixed host
            return 200 <= response.status < 300
    except OSError:
        return False


def load_state(path: str) -> dict[str, Any]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(path: str, state: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, target)


def run(
    *,
    env_file: str,
    container: str,
    state_file: str,
    dry_run: bool,
    now: float | None = None,
) -> dict[str, Any]:
    now = time.time() if now is None else now
    healthy, detail = container_detail(container)
    state = load_state(state_file)
    new_state, action = decide(state, healthy=healthy, now=now)
    result: dict[str, Any] = {"healthy": healthy, "detail": detail, "action": action, "sent": []}
    if action is None:
        save_state(state_file, new_state)
        return result

    text = message_for(action, container=container, detail=detail, failures=new_state["failures"])
    result["message"] = text
    if dry_run:
        save_state(state_file, state)  # dry runs never mutate the alert state
        return result

    env = parse_env_file(env_file)
    token = env.get("TITAN_TELEGRAM_BOT_TOKEN", "")
    chat_ids = parse_chat_ids(env.get("TITAN_TELEGRAM_ADMIN_CHAT_IDS", ""))
    if not token or not chat_ids:
        result["error"] = "telegram token or admin chat ids missing in env file"
        save_state(state_file, state)  # retry the alert on the next run
        return result
    for chat_id in chat_ids:
        result["sent"].append(send_telegram(token, chat_id, text))
    if all(result["sent"]):
        save_state(state_file, new_state)
    else:
        save_state(state_file, state)  # delivery failed: keep state so the alert is retried
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE)
    parser.add_argument("--container", default=DEFAULT_CONTAINER)
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    parser.add_argument("--dry-run", action="store_true", help="evaluate and print; send nothing")
    args = parser.parse_args(argv)
    result = run(
        env_file=args.env_file,
        container=args.container,
        state_file=args.state_file,
        dry_run=args.dry_run,
    )
    if result["action"] or args.dry_run:
        print(json.dumps({k: v for k, v in result.items() if k != "message"}, ensure_ascii=False))
    if result.get("error") or (result["action"] and not all(result.get("sent", [True]))):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
