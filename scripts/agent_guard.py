#!/usr/bin/env python3
"""
Guard for agent-authored pull requests. Standard library only, and it never
imports or executes anything from the change it is judging.

The desk's agents may propose two kinds of change, and may merge them without a
human only if this guard passes:

  1. a VALUE in spy_decision_engine/tunables.json, inside the bounds already on
     the base branch, by at most max_step, one parameter, at most once a week;
  2. a NEW or edited strategy module in cma_lab/agent_strategies/ that passes the
     static checks below. These modules only ever run in shadow (simulated)
     mode: nothing here can place an order.

Everything else (risk_gate, execution, caps, kill switch, the routine prompt,
this file, the CI workflows, secrets handling) is not on the allowlist, so a
change touching it needs a human. The allowlist is path-based and lives on the
base branch, so an agent cannot widen it in the same PR that relies on it.

Usage (CI):  agent_guard.py --base <sha> --head <sha> [--branch agent/...]
Exit 0 = allowed to auto-merge, 1 = needs a human (reasons printed).
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

TUNABLES_PATH = "spy_decision_engine/tunables.json"
STRATEGY_DIR = "cma_lab/agent_strategies/"
STRATEGY_FILE_RE = re.compile(r"^cma_lab/agent_strategies/([a-z][a-z0-9_]{2,40})\.py$")
MAX_FILES = 3
MAX_STRATEGY_BYTES = 12_000
MIN_DAYS_BETWEEN_CHANGES = 7
LOCKED_PARAM_FIELDS = ("min", "max", "max_step", "type", "description")

ALLOWED_PLAIN_IMPORTS = {"math", "statistics", "typing", "dataclasses"}
ALLOWED_FROM_IMPORTS = {
    "__future__": {"annotations"},
    "math": None, "statistics": None, "typing": None,        # None = any name
    "strategies": {"Bar", "Signal", "StrategyContext"},
    "utils.indicators": {"calculate_ema", "calculate_rsi"},
}
FORBIDDEN_NAMES = {
    "open", "exec", "eval", "compile", "__import__", "globals", "locals", "vars",
    "getattr", "setattr", "delattr", "input", "breakpoint", "memoryview", "help",
    "exit", "quit", "dir", "type", "super", "classmethod", "staticmethod", "property",
}
FORBIDDEN_NODES = (ast.While, ast.Global, ast.Nonlocal, ast.AsyncFunctionDef, ast.Await,
                   ast.AsyncFor, ast.AsyncWith, ast.Yield, ast.YieldFrom, ast.ClassDef,
                   ast.Delete, ast.With)


@dataclass
class Change:
    path: str
    status: str                  # A, M or D
    old: Optional[str] = None    # content on the base branch
    new: Optional[str] = None    # content on the head


# ----------------------------------------------------------------- tunables
def _loads(text: Optional[str], label: str, problems: list[str]) -> Optional[dict]:
    try:
        doc = json.loads(text or "")
        if not isinstance(doc, dict) or not isinstance(doc.get("params"), dict):
            raise ValueError("missing 'params' object")
        return doc
    except (ValueError, TypeError) as exc:
        problems.append(f"{TUNABLES_PATH} ({label}) is not valid: {exc}")
        return None


def check_tunables(old_text: Optional[str], new_text: Optional[str], today: date) -> list[str]:
    problems: list[str] = []
    base, new = _loads(old_text, "base", problems), _loads(new_text, "head", problems)
    if base is None or new is None:
        return problems
    if base.get("version") != new.get("version"):
        problems.append("version must not change")
    if set(base["params"]) != set(new["params"]):
        problems.append("parameters may not be added or removed")
        return problems
    changed = []
    for name, old_spec in base["params"].items():
        spec = new["params"][name]
        for field in LOCKED_PARAM_FIELDS:
            if spec.get(field) != old_spec.get(field):
                problems.append(f"{name}: '{field}' is locked (only 'value' may change)")
        value, old_value = spec.get("value"), old_spec.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            problems.append(f"{name}: value must be a number")
            continue
        if old_spec.get("type") == "int" and value != int(value):
            problems.append(f"{name}: value must be an integer")
        if not old_spec["min"] <= value <= old_spec["max"]:
            problems.append(f"{name}: {value} is outside the bounds [{old_spec['min']}, {old_spec['max']}]")
        if value != old_value:
            changed.append(name)
            if abs(value - old_value) > old_spec["max_step"]:
                problems.append(f"{name}: moved {abs(value - old_value)}, more than the allowed "
                                f"{old_spec['max_step']} per change")
            last = old_spec.get("last_changed")
            if last and today - date.fromisoformat(last) < timedelta(days=MIN_DAYS_BETWEEN_CHANGES):
                problems.append(f"{name}: last changed {last}; at most one change per "
                                f"{MIN_DAYS_BETWEEN_CHANGES} days")
            if spec.get("last_changed") != today.isoformat():
                problems.append(f"{name}: last_changed must be set to {today.isoformat()}")
        elif spec.get("last_changed") != old_spec.get("last_changed"):
            problems.append(f"{name}: last_changed changed without a value change")
    if len(changed) > 1:
        problems.append(f"only one parameter may change per PR (changed: {', '.join(changed)})")
    if not changed and not problems:
        problems.append("no parameter value changed")
    v = {n: new["params"][n].get("value") for n in new["params"]}
    try:
        if v["ema_fast_period"] >= v["ema_slow_period"] - 3:
            problems.append("ema_fast_period must be at least 4 below ema_slow_period")
        if v["rsi_bullish_min"] >= v["rsi_bullish_max"] - 10:
            problems.append("rsi_bullish_min must be at least 11 below rsi_bullish_max")
    except (KeyError, TypeError):
        pass
    return problems


# --------------------------------------------------------------- strategies
def _literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        return _literal(node.operand)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_literal(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(k is not None and _literal(k) and _literal(v) for k, v in zip(node.keys, node.values))
    return False


def check_strategy_source(path: str, source: str) -> list[str]:
    """Static rules for a shadow-only strategy module: pure functions of the bars
    it is handed, no I/O, no dynamic code, no unbounded loops, no module-level
    side effects."""
    problems: list[str] = []
    match = STRATEGY_FILE_RE.match(path)
    if not match:
        return [f"{path}: not an allowed strategy path ({STRATEGY_DIR}<name>.py, lowercase)"]
    if len(source.encode()) > MAX_STRATEGY_BYTES:
        problems.append(f"{path}: larger than {MAX_STRATEGY_BYTES} bytes")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return problems + [f"{path}: syntax error: {exc}"]

    has_strategy, name_value = False, None
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_PLAIN_IMPORTS:
                    problems.append(f"{path}: import of '{alias.name}' is not allowed")
        elif isinstance(node, ast.ImportFrom):
            allowed = ALLOWED_FROM_IMPORTS.get(node.module or "", False)
            if allowed is False or node.level:
                problems.append(f"{path}: 'from {'.' * node.level}{node.module} import ...' is not allowed")
            elif allowed is not None:
                for alias in node.names:
                    if alias.name not in allowed:
                        problems.append(f"{path}: importing '{alias.name}' from {node.module} is not allowed")
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            pass  # docstring
        elif isinstance(node, ast.Assign):
            if not _literal(node.value):
                problems.append(f"{path}:{node.lineno}: module-level assignments must be literals")
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if targets == ["NAME"] and isinstance(node.value, ast.Constant):
                name_value = node.value.value
        elif isinstance(node, ast.FunctionDef):
            if node.name == "strategy":
                has_strategy = True
        else:
            problems.append(f"{path}:{node.lineno}: only imports, literal constants and functions are "
                            f"allowed at module level (found {type(node).__name__})")

    stem = match.group(1)
    if name_value != stem:
        problems.append(f"{path}: NAME must be the string '{stem}' (the file name)")
    if not has_strategy:
        problems.append(f"{path}: must define 'def strategy(ctx)'")

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and node not in tree.body:
            problems.append(f"{path}:{node.lineno}: imports are only allowed at module level")
        elif isinstance(node, FORBIDDEN_NODES):
            problems.append(f"{path}:{getattr(node, 'lineno', '?')}: {type(node).__name__} is not allowed")
        elif isinstance(node, ast.Name) and (node.id in FORBIDDEN_NAMES or node.id.startswith("__")):
            problems.append(f"{path}:{node.lineno}: use of '{node.id}' is not allowed")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            problems.append(f"{path}:{node.lineno}: access to '{node.attr}' is not allowed")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "strategy":
            problems.append(f"{path}:{node.lineno}: strategy() may not call itself")
    return problems


# -------------------------------------------------------------------- check
def check(changes: list[Change], today: date, branch: Optional[str] = None) -> list[str]:
    problems: list[str] = []
    if branch is not None and not branch.startswith("agent/"):
        problems.append(f"branch '{branch}' is not an agent/ branch")
    if not changes:
        return problems + ["no changes"]
    if len(changes) > MAX_FILES:
        problems.append(f"{len(changes)} files changed; at most {MAX_FILES} per agent PR")
    kinds = set()
    for c in changes:
        if c.path == TUNABLES_PATH:
            kinds.add("tunables")
            if c.status != "M":
                problems.append(f"{c.path}: must be modified in place, not {c.status}")
            else:
                problems += check_tunables(c.old, c.new, today)
        elif STRATEGY_FILE_RE.match(c.path):
            kinds.add("strategy")
            if c.status in ("A", "M"):
                problems += check_strategy_source(c.path, c.new or "")
        else:
            problems.append(f"{c.path}: protected. Agent PRs may only change {TUNABLES_PATH} "
                            f"or {STRATEGY_DIR}*.py; this needs a human merge")
    if len(kinds) > 1:
        problems.append("a PR may change either the tunables or strategies, not both")
    return problems


# ---------------------------------------------------------------------- git
def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _blob(ref: str, path: str) -> Optional[str]:
    try:
        return _git("show", f"{ref}:{path}")
    except subprocess.CalledProcessError:
        return None


def changes_between(base: str, head: str) -> list[Change]:
    out = []
    for line in _git("diff", "--name-status", "--no-renames", base, head).splitlines():
        status, path = line.split("\t", 1)
        out.append(Change(path=path, status=status[0],
                          old=None if status[0] == "A" else _blob(base, path),
                          new=None if status[0] == "D" else _blob(head, path)))
    return out


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", required=True)
    ap.add_argument("--head", required=True)
    ap.add_argument("--branch")
    ap.add_argument("--today", help="override today's date (tests)")
    args = ap.parse_args(argv)
    today = date.fromisoformat(args.today) if args.today else date.today()
    # Judge only what the PR itself changes: compare against the merge-base, so a
    # main that moved on since the branch was cut doesn't show up as "changes".
    base = _git("merge-base", args.base, args.head).strip()
    problems = check(changes_between(base, args.head), today, args.branch)
    if problems:
        print("agent_guard: NEEDS A HUMAN")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("agent_guard: ok, within the agent allowlist")
    return 0


if __name__ == "__main__":
    sys.exit(main())
