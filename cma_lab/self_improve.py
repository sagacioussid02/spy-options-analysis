"""
Self-improvement orchestrator: turns an agent's proposal into a guarded pull
request. Two kinds of proposal exist (tiers 1 and 2 of the plan):

  propose_param(name, value, rationale)   a new value for one tunable
  submit_strategy(name, source, rationale) a new shadow-only strategy module

Each proposal is checked here with the same rules CI re-checks (scripts/
agent_guard.py), evaluated (held-out backtest for parameters; static + smoke
test for strategies), and only then pushed as an `agent/...` branch with a PR.
Nothing is merged here. CI decides, and only when the repo variable
AGENT_AUTOMERGE is 'true'. Without SPY_SELF_IMPROVE=1 every call is a dry run
that reports what it WOULD do.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "spy_decision_engine"))

import agent_guard as guard  # noqa: E402

TUNABLES_REL = guard.TUNABLES_PATH
SMOKE_TIMEOUT_S = 20


def live() -> bool:
    return os.environ.get("SPY_SELF_IMPROVE") == "1"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30] or "change"


# ------------------------------------------------------------------ proposals
def build_param_change(name: str, raw_value, today: date, tunables_text: str) -> tuple[Optional[str], list[str]]:
    """Return (new tunables.json text, problems) for changing one value."""
    try:
        doc = json.loads(tunables_text)
        spec = doc["params"][name]
    except (ValueError, KeyError):
        return None, [f"unknown parameter '{name}'"]
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        return None, [f"value '{raw_value}' is not a number"]
    if spec.get("type") == "int":
        if value != int(value):
            return None, [f"{name} must be an integer"]
        value = int(value)
    spec["value"] = value
    spec["last_changed"] = today.isoformat()
    new_text = json.dumps(doc, indent=2) + "\n"
    return new_text, guard.check_tunables(tunables_text, new_text, today)


def evaluate_param(name: str, value, bars_by_ticker, tunables_text: str) -> dict:
    import tunable_eval  # noqa: PLC0415
    cur = {k: v["value"] for k, v in json.loads(tunables_text)["params"].items()}
    cand = dict(cur, **{name: value})
    return tunable_eval.evaluate(cur, cand, bars_by_ticker)


def smoke_test_strategy(path: Path) -> list[str]:
    """Run the strategy on synthetic bars in a separate, isolated interpreter with a timeout."""
    code = (
        "import sys, random\n"
        f"sys.path[:0] = [{str(HERE)!r}, {str(HERE / 'backtest')!r}, {str(REPO / 'spy_decision_engine')!r}]\n"
        "from datetime import date, timedelta\n"
        "import strategy_lab\n"
        "from strategies import Bar, StrategyContext\n"
        "random.seed(1)\n"
        "px, bars = 100.0, []\n"
        "for i in range(160):\n"
        "    px *= 1 + random.uniform(-0.02, 0.021)\n"
        "    bars.append(Bar(date(2025,1,1)+timedelta(days=i), px, px*1.01, px*0.99, px, 1e6))\n"
        f"fn = strategy_lab.load_strategy(__import__('pathlib').Path({str(path)!r}))\n"
        "signals = 0\n"
        "for i in range(40, len(bars)):\n"
        "    s = fn(StrategyContext(bars=bars[:i+1]))\n"
        "    if s is not None:\n"
        "        assert s.side == 'buy' and s.stop < bars[i].close < s.target, 'bad signal geometry'\n"
        "        signals += 1\n"
        "print('SMOKE_OK', signals)\n")
    try:
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                             timeout=SMOKE_TIMEOUT_S, env={"PATH": os.environ.get("PATH", "")})
    except subprocess.TimeoutExpired:
        return [f"smoke test exceeded {SMOKE_TIMEOUT_S}s"]
    if "SMOKE_OK" not in out.stdout:
        return [f"smoke test failed: {(out.stderr or out.stdout).strip().splitlines()[-1:]}"]
    return []


# ------------------------------------------------------------------------- git
def _run(cmd: list[str], cwd: Path) -> str:
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


def open_pull_request(branch: str, files: dict[str, str], title: str, body: str,
                      runner: Callable = _run) -> str:
    """Create `branch` from origin/main in a throwaway worktree, commit only `files`, push, open a PR."""
    runner(["git", "fetch", "-q", "origin", "main"], REPO)
    with tempfile.TemporaryDirectory(prefix="agent-pr-") as tmp:
        wt = Path(tmp) / "wt"
        runner(["git", "worktree", "add", "-q", "-b", branch, str(wt), "origin/main"], REPO)
        try:
            for rel, text in files.items():
                target = wt / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
            runner(["git", "add", "--"] + list(files), wt)
            runner(["git", "-c", "user.name=spy-desk-agent", "-c", "user.email=agent@users.noreply.github.com",
                    "commit", "-q", "-m", f"{title}\n\n{body}"], wt)
            runner(["git", "push", "-q", "origin", branch], wt)
            return runner(["gh", "pr", "create", "--base", "main", "--head", branch,
                           "--title", title, "--body", body], wt).strip()
        finally:
            runner(["git", "worktree", "remove", "--force", str(wt)], REPO)


def _log(kind: str, payload: dict) -> None:
    try:
        import events  # noqa: PLC0415
        events.log_event(f"self_improve_{kind}", payload)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------- entrypoints
def propose_param(name: str, value, rationale: str, *, today: Optional[date] = None,
                  bars_fn: Optional[Callable] = None, tunables_text: Optional[str] = None,
                  pr_opener: Callable = open_pull_request) -> dict:
    today = today or date.today()
    if tunables_text is None:
        try:
            tunables_text = _run(["git", "show", f"origin/main:{TUNABLES_REL}"], REPO)
        except subprocess.CalledProcessError:
            tunables_text = (REPO / TUNABLES_REL).read_text()
    new_text, problems = build_param_change(name, value, today, tunables_text)
    if problems:
        return {"ok": False, "stage": "guard", "problems": problems}
    if bars_fn is None:
        from strategy_lab import frame_to_bars  # noqa: PLC0415
        from store import store  # noqa: PLC0415
        from utils.market_history import get_daily_history  # noqa: PLC0415
        symbols = [s for s in (store().load("basket", None) or []) if isinstance(s, str)]
        bars_fn = lambda: {s: frame_to_bars(get_daily_history(s, days=400)) for s in symbols}  # noqa: E731
    try:
        verdict = evaluate_param(name, json.loads(new_text)["params"][name]["value"], bars_fn(), tunables_text)
    except Exception as exc:  # noqa: BLE001 — no data means no evidence means no change
        return {"ok": False, "stage": "evaluation", "problems": [f"could not evaluate: {exc}"]}
    if not verdict["accept"]:
        return {"ok": False, "stage": "evaluation", "problems": [verdict["reason"]], "evidence": verdict}
    title = f"agent: tune {name} -> {json.loads(new_text)['params'][name]['value']}"
    body = f"{rationale}\n\nHeld-out evidence:\n```\n{json.dumps(verdict, indent=2)}\n```"
    if not live():
        return {"ok": True, "dry_run": True, "would_open": title, "evidence": verdict}
    url = pr_opener(f"agent/tune-{_slug(name)}-{today:%Y%m%d}", {TUNABLES_REL: new_text}, title, body)
    _log("param_pr", {"name": name, "value": value, "pr": url})
    return {"ok": True, "pr": url, "evidence": verdict}


def submit_strategy(name: str, source: str, rationale: str, *, today: Optional[date] = None,
                    pr_opener: Callable = open_pull_request) -> dict:
    today = today or date.today()
    rel = f"cma_lab/agent_strategies/{name}.py"
    problems = guard.check_strategy_source(rel, source)
    if problems:
        return {"ok": False, "stage": "guard", "problems": problems}
    with tempfile.TemporaryDirectory(prefix="agent-strategy-") as tmp:
        path = Path(tmp) / f"{name}.py"
        path.write_text(source)
        problems = smoke_test_strategy(path)
    if problems:
        return {"ok": False, "stage": "smoke", "problems": problems}
    title = f"agent: add shadow strategy {name}"
    body = (f"{rationale}\n\nShadow only: runs in simulation, cannot place orders, and is promoted to "
            f"committee input only after {20} graded shadow trades beat the live gate.")
    if not live():
        return {"ok": True, "dry_run": True, "would_open": title}
    url = pr_opener(f"agent/strategy-{_slug(name)}-{today:%Y%m%d}", {rel: source}, title, body)
    _log("strategy_pr", {"name": name, "pr": url})
    return {"ok": True, "pr": url}
