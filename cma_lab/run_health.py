"""Durable health state and failure alerts for scheduled desk runs."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from notifications import send_ntfy_text

CMA_DIR = Path(__file__).resolve().parent
DEFAULT_STATE_PATH = CMA_DIR / "run_health.json"
DEFAULT_STATUS_PATH = CMA_DIR / "run_status.txt"
DEFAULT_DECISION_PATH = CMA_DIR.parent / "spy_decision_engine" / "reports" / "final_decision.json"

_ERROR_PATTERNS = (
    ("credit", re.compile(r"credit balance is too low", re.IGNORECASE)),
    ("billing", re.compile(r"billing|payment required|insufficient (?:credits|quota)", re.IGNORECASE)),
    ("api_error", re.compile(r"(?:anthropic|openai|api)[^\n]{0,80}error", re.IGNORECASE)),
    ("traceback", re.compile(r"\bTraceback \(most recent call last\):")),
    ("step_failure", re.compile(r"finished: FAILED|exited: \d+", re.IGNORECASE)),
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_state(
    state: dict[str, Any],
    *,
    state_path: Path = DEFAULT_STATE_PATH,
    status_path: Path = DEFAULT_STATUS_PATH,
) -> None:
    status = str(state.get("status") or "unknown")
    observed_at = str(state.get("finished_at") or state.get("health_checked_at") or state.get("started_at") or "")
    reason = str(state.get("reason") or "").replace("\n", " ").strip()
    _atomic_write(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")
    _atomic_write(status_path, f"{status} | {observed_at} | {reason or 'no reason'}\n")


def start_run(
    *,
    log_path: Path | None = None,
    state_path: Path = DEFAULT_STATE_PATH,
    status_path: Path = DEFAULT_STATUS_PATH,
    now: datetime | None = None,
) -> dict[str, Any]:
    previous = _read_state(state_path)
    current = _now() if now is None else now
    state = {
        "status": "running",
        "started_at": current.isoformat(),
        "finished_at": None,
        "reason": "scheduled run in progress",
        "last_ok_at": previous.get("last_ok_at"),
        "last_stale_alert_at": previous.get("last_stale_alert_at"),
        "log_offset": log_path.stat().st_size if log_path and log_path.exists() else 0,
    }
    _write_state(state, state_path=state_path, status_path=status_path)
    return state


def _log_failures(path: Path | None, offset: int = 0) -> list[str]:
    if path is None or not path.exists():
        return ["run log is missing"]
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, offset))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError as exc:
        return [f"run log could not be read: {exc}"]
    failures = [name for name, pattern in _ERROR_PATTERNS if pattern.search(text)]
    return sorted(set(failures))


def finish_run(
    *,
    expected_tickers: int,
    engine_successes: int,
    committee_successes: int,
    sweep_success: bool,
    failures: int,
    log_path: Path | None,
    state_path: Path = DEFAULT_STATE_PATH,
    status_path: Path = DEFAULT_STATUS_PATH,
    decision_path: Path = DEFAULT_DECISION_PATH,
    now: datetime | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    state = _read_state(state_path)
    current = _now() if now is None else now
    started_at = _parse_timestamp(str(state.get("started_at") or ""))
    reasons: list[str] = []
    if expected_tickers <= 0:
        reasons.append("no tickers configured")
    if engine_successes != expected_tickers:
        reasons.append(f"engines completed {engine_successes}/{expected_tickers}")
    if committee_successes != expected_tickers:
        reasons.append(f"committees completed {committee_successes}/{expected_tickers}")
    if not sweep_success:
        reasons.append("sweep did not complete")
    if failures:
        reasons.append(f"{failures} step failure(s)")
    if not decision_path.exists():
        reasons.append("final_decision.json is missing")
    elif started_at and decision_path.stat().st_mtime < started_at.timestamp():
        reasons.append("final_decision.json was not refreshed during this run")
    detected = _log_failures(log_path, int(state.get("log_offset", 0) or 0))
    if detected:
        reasons.append("log errors: " + ", ".join(detected))

    ok = not reasons
    state.update(
        {
            "status": "ok" if ok else "failed",
            "finished_at": current.isoformat(),
            "reason": "; ".join(reasons) if reasons else "engine, committee, and sweep completed",
            "expected_tickers": expected_tickers,
            "engine_successes": engine_successes,
            "committee_successes": committee_successes,
            "sweep_success": sweep_success,
            "failures": failures,
            "log_path": str(log_path) if log_path else None,
            "detected_log_errors": detected,
        }
    )
    if ok:
        state["last_ok_at"] = current.isoformat()
    if notify and not ok:
        delivery = send_ntfy_text(
            "SPY desk run failed",
            f"Run failed at {current.isoformat()}: {state['reason']}",
            priority="high",
        )
        state["alert_delivery"] = delivery
    _write_state(state, state_path=state_path, status_path=status_path)
    return state


# A basket run is capped at ~3 hours (BASKET_TIMEOUT_S in run_basket.sh).
# "running" for longer than this means the process was killed without
# reaching its exit handler, e.g. the Mac went back to sleep mid-run.
INTERRUPTED_AFTER = timedelta(hours=4)


def _check_interrupted(state: dict[str, Any], current: datetime, *, notify: bool) -> dict[str, Any] | None:
    if state.get("status") != "running":
        return None
    started_at = _parse_timestamp(str(state.get("started_at") or ""))
    if started_at is None or current - started_at <= INTERRUPTED_AFTER:
        return None
    state = dict(state)
    state["status"] = "interrupted"
    state["health_checked_at"] = current.isoformat()
    state["reason"] = (f"run started {started_at.isoformat()} never finished; "
                       "the process was killed (e.g. the Mac slept mid-run)")
    if notify:
        state["alert_delivery"] = send_ntfy_text(
            "SPY desk run was interrupted",
            f"The run started at {started_at.isoformat()} never finished. "
            "Likely the Mac slept mid-run; check its log and positions.",
            priority="high",
        )
    return state


def check_stale(
    *,
    max_age: timedelta,
    state_path: Path = DEFAULT_STATE_PATH,
    status_path: Path = DEFAULT_STATUS_PATH,
    now: datetime | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    state = _read_state(state_path)
    current = _now() if now is None else now
    interrupted = _check_interrupted(state, current, notify=notify)
    if interrupted is not None:
        _write_state(interrupted, state_path=state_path, status_path=status_path)
        return interrupted
    last_ok_at = _parse_timestamp(str(state.get("last_ok_at") or ""))
    stale_for = current - last_ok_at if last_ok_at else None
    stale = stale_for is None or stale_for > max_age
    state["health_checked_at"] = current.isoformat()
    if stale:
        age = "never" if stale_for is None else f"{stale_for.total_seconds() / 3600:.1f} hours"
        state["status"] = "stale"
        state["reason"] = f"last successful desk run: {age}"
        last_alert = _parse_timestamp(str(state.get("last_stale_alert_at") or ""))
        if notify and (last_alert is None or current - last_alert > max_age):
            state["alert_delivery"] = send_ntfy_text(
                "SPY desk run is stale",
                f"No successful desk run in {age}. Check launchd, credentials, and API credit.",
                priority="high",
            )
            state["last_stale_alert_at"] = current.isoformat()
    else:
        state["status"] = "ok"
        state["reason"] = f"last successful run is fresh ({stale_for.total_seconds() / 3600:.1f} hours old)"
    _write_state(state, state_path=state_path, status_path=status_path)
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--status", type=Path, default=DEFAULT_STATUS_PATH)
    subparsers = parser.add_subparsers(dest="command", required=True)
    start = subparsers.add_parser("start")
    start.add_argument("--log", type=Path)
    finish = subparsers.add_parser("finish")
    finish.add_argument("--expected-tickers", type=int, required=True)
    finish.add_argument("--engine-successes", type=int, required=True)
    finish.add_argument("--committee-successes", type=int, required=True)
    finish.add_argument("--sweep-success", action="store_true")
    finish.add_argument("--failures", type=int, required=True)
    finish.add_argument("--log", type=Path)
    finish.add_argument("--decision", type=Path, default=DEFAULT_DECISION_PATH)
    stale = subparsers.add_parser("check-stale")
    stale.add_argument("--max-age-hours", type=float, default=168)
    args = parser.parse_args(argv)

    if args.command == "start":
        state = start_run(log_path=args.log, state_path=args.state, status_path=args.status)
    elif args.command == "finish":
        state = finish_run(
            expected_tickers=args.expected_tickers,
            engine_successes=args.engine_successes,
            committee_successes=args.committee_successes,
            sweep_success=args.sweep_success,
            failures=args.failures,
            log_path=args.log,
            decision_path=args.decision,
            state_path=args.state,
            status_path=args.status,
        )
    else:
        state = check_stale(
            max_age=timedelta(hours=args.max_age_hours),
            state_path=args.state,
            status_path=args.status,
        )
    print(json.dumps(state, sort_keys=True))
    return 0 if state["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
