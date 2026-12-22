"""
Reflection (step 3) — the system learns from its trades and adjusts, slowly.

A reflection agent reads your journal's track record (edge by strategy / regime /
conviction, with sample counts), your recent reflections, and current lessons,
then:
  1. rewrites lessons.md — distilled, honest insight the advisor reads next time;
  2. ONLY IF there's enough evidence, suggests ONE small bounded risk change
     (via propose_risk_change), which you apply yourself via the copilot.

Guardrails (host-side, not the model's discretion):
  - won't suggest changes until there are >= MIN_SAMPLE closed trades;
  - risk_appetite may move at most ONE notch (no jumps);
  - everything still clamps to the hard caps; the shares-only policy / kill switch are off-limits;
  - suggestions are recorded for human approval, never auto-applied.

Run on demand (or schedule weekly later):
    .venv/bin/python cma_lab/reflect.py
    .venv/bin/python cma_lab/reflect.py deploy
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import lessons as lessons_store
from journal import TradeJournal
from lab import (
    client,
    console_url,
    get_or_create_environment,
    load_state,
    report_cost,
    save_state,
)
from risk_gate import APPETITE_PRESETS, load_overrides, load_risk_config
from committee import load_debates, save_debate
from store import store

MODEL = "claude-sonnet-4-6"
AGENT_ID_KEY = "reflect_agent_id"
AGENT_SPEC_KEY = "reflect_agent_spec"
SPEC_VERSION = 5  # +guarded self-improvement tools (param tuning, shadow strategies)

MIN_SAMPLE = 8           # don't adjust risk on fewer closed trades than this
APPETITE_ORDER = ["conservative", "moderate", "aggressive"]

_THESIS_GRADES = {"right_win", "right_loss", "wrong_win", "wrong_loss"}
_DEBATE_GRADES = {"bull_right", "bear_right", "both_wrong", "unclear"}

J = TradeJournal()

CUSTOM_TOOLS = [
    {"type": "custom", "name": "get_journal_summary",
     "description": "Track record: win-rate + P&L by strategy/regime/conviction with sample counts.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_recent_trades",
     "description": "Recent journal entries with theses, outcomes, and reflections.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_risk_settings",
     "description": "Current effective risk settings + hard caps.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_lessons",
     "description": "The current lessons.md (prior distilled insights).",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "set_lessons",
     "description": "Replace lessons.md with updated, distilled, dated insight. Keep "
                    "it concise and honest about small samples.",
     "input_schema": {"type": "object", "properties": {"text": {"type": "string"}},
                      "required": ["text"], "additionalProperties": False}},
    {"type": "custom", "name": "propose_risk_change",
     "description": "Suggest ONE small risk change for the human to apply. "
                    "parameter ∈ {risk_appetite, max_shares, exploration_epsilon}. "
                    "Suggestions are "
                    "sample-gated and bounded; out-of-policy ones are rejected.",
     "input_schema": {"type": "object",
                      "properties": {"parameter": {"type": "string"},
                                     "value": {"type": "string"},
                                     "rationale": {"type": "string"}},
                      "required": ["parameter", "value", "rationale"],
                      "additionalProperties": False}},
    {"type": "custom", "name": "get_ungraded_trades",
     "description": "Closed journal entries that haven't been graded yet. For "
                    "each, judge whether the ORIGINAL THESIS played out (using "
                    "its thesis, kill_criteria, exit_plan, and outcome) "
                    "independent of whether it made money, then call grade_trade.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "grade_trade",
     "description": "Grade a closed trade on the thesis x outcome 2x2: "
                    "right_win (thesis played out, profitable), right_loss "
                    "(thesis played out, still lost — a sizing/execution lesson, "
                    "not a thesis failure), wrong_win (thesis was wrong but it "
                    "made money — LUCK, don't treat as edge), wrong_loss (thesis "
                    "wrong, lost — as expected).",
     "input_schema": {"type": "object",
                      "properties": {"entry_id": {"type": "string"},
                                     "thesis_grade": {"type": "string",
                                                      "description": "right_win | right_loss | wrong_win | wrong_loss"},
                                     "rationale": {"type": "string"}},
                      "required": ["entry_id", "thesis_grade", "rationale"],
                      "additionalProperties": False}},
        {"type": "custom", "name": "grade_trades_batch",
         "description": "Persist 1-15 closed-trade thesis grades in one journal write. Use this instead of many grade_trade calls.",
         "input_schema": {"type": "object", "properties": {
             "grades": {"type": "array", "maxItems": 15, "items": {"type": "object",
                 "properties": {"entry_id": {"type": "string"},
                                "thesis_grade": {"type": "string", "description": "right_win | right_loss | wrong_win | wrong_loss"},
                                "rationale": {"type": "string"}},
                 "required": ["entry_id", "thesis_grade", "rationale"],
                 "additionalProperties": False}}},
             "required": ["grades"], "additionalProperties": False}},
    {"type": "custom", "name": "get_ungraded_debates",
     "description": "Committee debates whose outcome has RESOLVED (the linked "
                    "trade closed, or the linked shadow-pass matured) but haven't "
                    "been graded yet. For each, judge whether the bull's case or "
                    "the bear's case better matched what actually happened, then "
                    "call grade_debate.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "grade_debate",
     "description": "Grade a resolved committee debate: bull_right (the bull's "
                    "read matched what happened), bear_right, both_wrong, or "
                    "unclear. This feeds the PM's calibration context in future "
                    "debates.",
     "input_schema": {"type": "object",
                      "properties": {"debate_id": {"type": "string"},
                                     "grade": {"type": "string",
                                               "description": "bull_right | bear_right | both_wrong | unclear"},
                                     "rationale": {"type": "string"}},
                      "required": ["debate_id", "grade", "rationale"],
                      "additionalProperties": False}},
        {"type": "custom", "name": "grade_debates_batch",
         "description": "Persist 1-15 resolved committee-debate grades in one store write. Use this instead of many grade_debate calls.",
         "input_schema": {"type": "object", "properties": {
             "grades": {"type": "array", "maxItems": 15, "items": {"type": "object",
                 "properties": {"debate_id": {"type": "string"},
                                "grade": {"type": "string", "description": "bull_right | bear_right | both_wrong | unclear"},
                                "rationale": {"type": "string"}},
                 "required": ["debate_id", "grade", "rationale"],
                 "additionalProperties": False}}},
             "required": ["grades"], "additionalProperties": False}},
    {"type": "custom", "name": "get_shadow_stats",
     "description": "Hit-rate of past committee PASSes — of the trades not "
                    "taken, how many would have profited. Use this to comment on "
                    "whether the desk is too timid.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "propose_param_change",
     "description": "Propose a new value for ONE tunable momentum-gate parameter "
                    "(rsi_bullish_min, rsi_bullish_max, ema_fast_period, ema_slow_period). "
                    "It is checked against fixed bounds, a per-change step limit and a "
                    "7-day cooldown, then backtested on held-out basket history; only a "
                    "candidate that is not worse becomes a pull request. Use only when "
                    "graded outcomes point at a specific threshold. Cannot touch risk limits.",
     "input_schema": {"type": "object",
                      "properties": {"name": {"type": "string"}, "value": {"type": "number"},
                                     "rationale": {"type": "string"}},
                      "required": ["name", "value", "rationale"], "additionalProperties": False}},
    {"type": "custom", "name": "submit_strategy",
     "description": "Submit a NEW shadow-only strategy: Python source defining NAME (= the "
                    "file name, lowercase_with_underscores) and strategy(ctx) -> Signal | None, "
                    "a pure function of ctx.bars (Bar: date/open/high/low/close/volume). Allowed "
                    "imports: math, statistics, and from strategies import Bar, Signal, "
                    "StrategyContext; from utils.indicators import calculate_ema, calculate_rsi. "
                    "No I/O, classes, while loops or dynamic code. It runs in simulation only "
                    "and informs the committee after it proves itself on graded shadow trades.",
     "input_schema": {"type": "object",
                      "properties": {"name": {"type": "string"}, "source": {"type": "string"},
                                     "rationale": {"type": "string"}},
                      "required": ["name", "source", "rationale"], "additionalProperties": False}},
    {"type": "custom", "name": "update_beliefs",
     "description": "Append a dated note to a persona's beliefs file (bull, bear, "
                    "or pm) — based on GRADED evidence (debate grades, thesis "
                    "grades over several instances), never a single anecdote or "
                    "a vibe. Keep it short and specific; it's read verbatim next "
                    "session.",
     "input_schema": {"type": "object",
                      "properties": {"persona": {"type": "string", "description": "bull | bear | pm"},
                                     "note": {"type": "string"}},
                      "required": ["persona", "note"], "additionalProperties": False}},
    {"type": "custom", "name": "get_pending_predictions",
     "description": "Non-price predictions (macro/industry/stock) that have "
                    "matured (past their horizon_date) and still need resolving. "
                        "Returns at most 5 per reflection pass. Research each, then resolve in one batch.",
     "input_schema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 5}}, "additionalProperties": False}},
        {"type": "custom", "name": "resolve_predictions_batch",
         "description": "Resolve 1-5 researched, matured non-price predictions in one store write; every item needs evidence-based justification.",
         "input_schema": {"type": "object", "properties": {
             "resolutions": {"type": "array", "maxItems": 5, "items": {"type": "object",
                 "properties": {"prediction_id": {"type": "string"},
                                "outcome": {"type": "boolean"},
                                "justification": {"type": "string"}},
                 "required": ["prediction_id", "outcome", "justification"],
                 "additionalProperties": False}}},
             "required": ["resolutions"], "additionalProperties": False}},
    {"type": "custom", "name": "resolve_prediction",
     "description": "Resolve a matured non-price prediction to true or false, "
                    "with a one-line justification citing what you found. Price "
                    "predictions auto-resolve from quotes in the daily sweep and "
                    "cannot be overridden here.",
     "input_schema": {"type": "object",
                      "properties": {"prediction_id": {"type": "string"},
                                     "outcome": {"type": "boolean"},
                                     "justification": {"type": "string"}},
                      "required": ["prediction_id", "outcome", "justification"],
                      "additionalProperties": False}},
]

WEB_TOOLSET = {"type": "agent_toolset_20260401", "default_config": {"enabled": False},
              "configs": [{"name": "web_search", "enabled": True},
                          {"name": "web_fetch", "enabled": True}]}
TOOLS = [WEB_TOOLSET, *CUSTOM_TOOLS]

SYSTEM = (
    "You are a disciplined trading-performance reviewer. Your job is to make "
    "the desk learn from resolved outcomes, not merely describe them. Work in "
    "this strict order so durable writes happen before optional research: "
    "(1) Read get_journal_summary, get_recent_trades, get_lessons, and "
    "get_risk_settings. (2) Read get_ungraded_trades and grade every returned "
    "closed trade using grade_trades_batch, in batches of at most 15. Grade "
    "thesis correctness separately from P&L: right_loss is a sizing/execution "
    "lesson; wrong_win is luck, not edge. (3) Read get_ungraded_debates and "
    "grade every returned resolved debate with grade_debates_batch, at most 15 "
    "per batch. (4) Immediately call set_lessons with a concise, dated evidence "
    "summary including sample counts, observed wins/losses/P&L by strategy or "
    "conviction where sample sizes support it, and shadow-pass regret rate. Say "
    "when evidence is thin; do not claim causality from small samples. (5) Only "
    "after lessons are saved, inspect up to five matured non-price predictions. "
    "Research these with web_search, then resolve only evidence-backed outcomes "
    "in one resolve_predictions_batch call; skip anything uncertain.\n\n"
    "Risk suggestions are optional, sample-gated, small, and require human "
    "approval. Never place trades. Two further, optional tools let you improve the desk itself: propose_param_change (one bounded threshold of the momentum gate, backed by graded evidence) and submit_strategy (a new shadow-only signal idea). Both are validated and backtested automatically and become reviewable pull requests; use them rarely and only with a specific, evidence-based reason. Update persona beliefs only when several "
    "graded outcomes support the same conclusion, not from one anecdote."
)


def _current_appetite() -> str:
    return load_overrides().get("risk_appetite", "moderate")


# ------------------------------ handlers -------------------------------------
def h_summary(_i): return json.dumps(J.summarize(), indent=2)
def h_recent(_i): return json.dumps(J.recent(10), indent=2)
def h_lessons(_i): return lessons_store.read_lessons()


def h_risk(_i):
    c = load_risk_config()
    return (f"appetite={_current_appetite()}, max_shares={c.max_quantity:g}, "
            f"notional_cap=${c.max_notional_per_order:g}, kill_switch={c.kill_switch}, "
            f"shares only (locked)")


def h_set_lessons(inp: dict) -> str:
    text = str(inp.get("text", "")).strip()[:6000]
    if not text:
        return "Rejected: empty lessons."
    lessons_store.set_lessons(text)
    return "Lessons updated."


def h_propose_risk_change(inp: dict) -> str:
    param = str(inp.get("parameter", "")).strip().lower()
    raw = str(inp.get("value", "")).strip()
    rationale = str(inp.get("rationale", "")).strip()

    closed = J.summarize().get("closed_trades", 0)
    if closed < MIN_SAMPLE:
        return (f"Not recorded: only {closed} closed trades (need >= {MIN_SAMPLE}). "
                f"Too small a sample to adjust risk — recommend no change.")

    if param in ("risk_appetite", "appetite"):
        v = raw.lower()
        if v not in APPETITE_PRESETS:
            return f"Rejected: appetite must be one of {list(APPETITE_PRESETS)}."
        cur = _current_appetite()
        if abs(APPETITE_ORDER.index(v) - APPETITE_ORDER.index(cur)) > 1:
            return (f"Rejected: appetite may move at most one notch (current={cur}). "
                    f"Suggest the adjacent level instead.")
        s = lessons_store.add_suggestion("risk_appetite", v, rationale)
        return f"Suggestion recorded for human approval: risk_appetite -> {v}. ({s['at']})"

    if param in ("max_shares", "max_quantity"):
        try:
            n = float(raw)
        except ValueError:
            return "Rejected: max_shares must be a number."
        s = lessons_store.add_suggestion("max_shares", str(n), rationale)
        return (f"Suggestion recorded for human approval: max_shares -> {n:g} "
                f"(will be clamped to the hard cap on apply).")

    if param in ("exploration_epsilon", "epsilon"):
        try:
            v = float(raw)
        except ValueError:
            return "Rejected: exploration_epsilon must be a number."
        v = max(0.10, min(v, 0.40))
        s = lessons_store.add_suggestion("exploration_epsilon", f"{v:.2f}", rationale)
        return (f"Suggestion recorded for human approval: exploration_epsilon -> "
                f"{v:.2f}. ({s['at']})")

    return "Rejected: only risk_appetite, max_shares, or exploration_epsilon may be suggested."


def h_ungraded_trades(_i) -> str:
    entries = [e for e in J._load() if e.get("status") == "closed" and not e.get("thesis_grade")]
    if not entries:
        return "(no ungraded closed trades)"
    view = [{"id": e["id"], "thesis": e.get("thesis"), "kill_criteria": e.get("kill_criteria"),
            "exit_plan": e.get("exit_plan"), "pnl": e.get("pnl"), "regime": e.get("regime"),
            "mode": e.get("mode"), "origin": e.get("origin"), "debate_id": e.get("debate_id")}
           for e in entries]
    return json.dumps(view[:30], indent=2)


def h_grade_trade(inp: dict) -> str:
    entry_id = str(inp.get("entry_id", "")).strip()
    grade = str(inp.get("thesis_grade", "")).strip().lower()
    rationale = str(inp.get("rationale", "")).strip()
    if grade not in _THESIS_GRADES:
        return f"Rejected: thesis_grade must be one of {sorted(_THESIS_GRADES)}."
    e = J.get(entry_id)
    if not e:
        return f"Rejected: no entry {entry_id}."
    if e.get("status") != "closed":
        return f"Rejected: entry {entry_id} is not closed yet."
    note = (e.get("reflection") or "").strip()
    if rationale:
        note = (note + " | " if note else "") + f"[grade={grade}] {rationale}"
    J._update(entry_id, thesis_grade=grade, reflection=note)
    return f"Graded {entry_id}: {grade}."


def h_grade_trades_batch(inp: dict) -> str:
    grades = inp.get("grades") or []
    if not grades or len(grades) > 15:
        return "Rejected: provide 1-15 trade grades per batch."
    entries = J._load()
    by_id = {e.get("id"): e for e in entries}
    updated, rejected = [], []
    seen = set()
    for item in grades:
        entry_id = str(item.get("entry_id", "")).strip()
        grade = str(item.get("thesis_grade", "")).strip().lower()
        rationale = str(item.get("rationale", "")).strip()
        if entry_id in seen:
            rejected.append(f"{entry_id}: duplicate in batch")
            continue
        seen.add(entry_id)
        entry = by_id.get(entry_id)
        if grade not in _THESIS_GRADES:
            rejected.append(f"{entry_id}: invalid grade")
        elif not entry or entry.get("status") != "closed":
            rejected.append(f"{entry_id}: not a closed journal entry")
        elif entry.get("thesis_grade"):
            rejected.append(f"{entry_id}: already graded")
        else:
            note = (entry.get("reflection") or "").strip()
            if rationale:
                note = (note + " | " if note else "") + f"[grade={grade}] {rationale}"
            entry.update(thesis_grade=grade, reflection=note)
            updated.append(entry_id)
    if updated:
        J._save(entries)
    return json.dumps({"graded": updated, "rejected": rejected})


def _debate_resolution(d: dict) -> dict | None:
    """None if not yet resolved; otherwise a small summary dict."""
    pm = d.get("pm_decision") or {}
    decision = pm.get("decision")
    if decision == "propose":
        e = J.get(pm.get("journal_id"))
        if e and e.get("status") == "closed":
            return {"kind": "trade", "pnl": e.get("pnl"), "thesis_grade": e.get("thesis_grade")}
    elif decision == "pass":
        from shadow import ShadowStore
        se = ShadowStore().get(pm.get("shadow_id"))
        if se and se.get("status") == "resolved":
            return {"kind": "shadow", "pnl_per_share": se.get("pnl")}
    return None


def h_ungraded_debates(_i) -> str:
    out = []
    for d in load_debates():
        if d.get("grade"):
            continue
        resolution = _debate_resolution(d)
        if resolution is None:
            continue
        out.append({"debate_id": d["id"], "bull_case": d.get("bull_case"),
                    "bear_case": d.get("bear_case"), "pm_decision": d.get("pm_decision"),
                    "resolution": resolution})
    return json.dumps(out[-15:], indent=2) if out else "(no ungraded resolved debates)"


def h_grade_debate(inp: dict) -> str:
    debate_id = str(inp.get("debate_id", "")).strip()
    grade = str(inp.get("grade", "")).strip().lower()
    rationale = str(inp.get("rationale", "")).strip()
    if grade not in _DEBATE_GRADES:
        return f"Rejected: grade must be one of {sorted(_DEBATE_GRADES)}."
    d = next((x for x in load_debates() if x.get("id") == debate_id), None)
    if d is None:
        return f"Rejected: no debate record for {debate_id}."
    d["grade"] = grade
    d["grade_rationale"] = rationale
    save_debate(d)
    return f"Graded debate {debate_id}: {grade}."


def h_grade_debates_batch(inp: dict) -> str:
    grades = inp.get("grades") or []
    if not grades or len(grades) > 15:
        return "Rejected: provide 1-15 debate grades per batch."
    docs = store().load("debates", {}) or {}
    updated, rejected, seen = [], [], set()
    for item in grades:
        debate_id = str(item.get("debate_id", "")).strip()
        grade = str(item.get("grade", "")).strip().lower()
        rationale = str(item.get("rationale", "")).strip()
        if debate_id in seen:
            rejected.append(f"{debate_id}: duplicate in batch")
            continue
        seen.add(debate_id)
        debate = docs.get(debate_id)
        if grade not in _DEBATE_GRADES:
            rejected.append(f"{debate_id}: invalid grade")
        elif not debate:
            rejected.append(f"{debate_id}: not found")
        elif debate.get("grade"):
            rejected.append(f"{debate_id}: already graded")
        elif _debate_resolution(debate) is None:
            rejected.append(f"{debate_id}: outcome is not resolved")
        else:
            debate["grade"] = grade
            debate["grade_rationale"] = rationale
            updated.append(debate_id)
    if updated:
        store().save("debates", docs)
    return json.dumps({"graded": updated, "rejected": rejected})


def h_shadow_stats(_i) -> str:
    from shadow import ShadowStore
    return json.dumps(ShadowStore().summarize())


def h_propose_param_change(inp: dict) -> str:
    import self_improve  # noqa: PLC0415
    closed = J.summarize().get("closed_trades", 0)
    if closed < MIN_SAMPLE:
        return f"Not recorded: only {closed} closed trades (need >= {MIN_SAMPLE}) before tuning anything."
    res = self_improve.propose_param(str(inp.get("name", "")).strip(), inp.get("value"),
                                     str(inp.get("rationale", "")).strip())
    return json.dumps(res, default=str)[:2000]


def h_submit_strategy(inp: dict) -> str:
    import self_improve  # noqa: PLC0415
    res = self_improve.submit_strategy(str(inp.get("name", "")).strip(), str(inp.get("source", "")),
                                       str(inp.get("rationale", "")).strip())
    return json.dumps(res, default=str)[:2000]


def h_update_beliefs(inp: dict) -> str:
    persona = str(inp.get("persona", "")).strip().lower()
    note = str(inp.get("note", "")).strip()
    if persona not in ("bull", "bear", "pm"):
        return "Rejected: persona must be one of bull, bear, pm."
    if not note:
        return "Rejected: note required."
    beliefs = store().load("beliefs", {}) or {}
    existing = beliefs.get(persona) or f"# {persona} beliefs\n"
    today = datetime.now(timezone.utc).date().isoformat()
    beliefs[persona] = existing + f"\n\n## {today}\n{note}\n"
    store().save("beliefs", beliefs)
    return f"Beliefs updated for {persona}."


_AUTO_LESSONS_MARKER = "## Observed outcome digest (automatic)"


def refresh_evidence_lessons() -> str:
    """Persist descriptive, sample-counted lessons from canonical outcomes.

    This deterministic section is refreshed before the reflection LLM starts,
    so a slow or interrupted agent cannot leave the desk with no learning.
    It describes observed data and avoids claiming causation or predictive edge.
    """
    from shadow import ShadowStore

    import integrity
    integrity.audit(J)  # heal first: bad-price trades must not reach the digest
    n_excluded = sum(1 for e in J._load() if e.get("excluded"))
    summary = J.summarize()
    closed = int(summary.get("closed_trades", 0))
    shadow = ShadowStore().summarize()
    lines = [
        _AUTO_LESSONS_MARKER,
        f"Updated: {datetime.now(timezone.utc).date().isoformat()}.",
        f"Closed journal trades: n={closed} (live={summary.get('closed_live', 0)}, "
        f"sim={summary.get('closed_sim', 0)}); realized journal P&L="
        f"${summary.get('total_pnl', 0):.2f}.",
    ]

    if n_excluded:
        lines.append(f"Integrity audit: {n_excluded} trade(s) with implausible prices were "
                     f"excluded from these statistics.")

    def add_buckets(label: str, buckets: dict) -> None:
        supported = sorted(
            ((name, value) for name, value in buckets.items() if value.get("n", 0) >= 3),
            key=lambda pair: pair[1].get("n", 0), reverse=True,
        )
        if not supported:
            lines.append(f"{label}: no bucket has 3+ observations yet.")
            return
        for name, value in supported[:5]:
            lines.append(
                f"{label} {name}: n={value['n']} ({value.get('n_live', 0)} live/"
                f"{value.get('n_sim', 0)} sim), wins={value.get('wins', 0)}, "
                f"win_rate={float(value.get('win_rate', 0)):.0%}, "
                f"P&L=${float(value.get('pnl', 0)):.2f}. Descriptive sample, not proof of edge."
            )

    add_buckets("Strategy", summary.get("by_strategy", {}))
    add_buckets("Conviction", summary.get("by_conviction", {}))
    if shadow.get("resolved", 0):
        lines.append(
            f"Resolved passed-trade shadows: n={shadow['resolved']}, "
            f"would-have-profited={shadow['would_have_profited']}, "
            f"hit_rate={float(shadow['hit_rate']):.0%}; regret tracking, not a tradable win rate."
        )
    else:
        lines.append("Resolved passed-trade shadows: n=0; insufficient evidence to assess pass quality.")
    fill_rate = summary.get("fill_rate_7d") or {}
    if fill_rate.get("proposals"):
        rate = fill_rate.get("fill_rate")
        rate_text = f"{rate:.0%}" if rate is not None else "n/a"
        lines.append(
            "Seven-day proposal fill KPI: "
            f"proposals={fill_rate['proposals']}, filled={fill_rate['filled']}, "
            f"pending={fill_rate['pending']}, fill_rate={rate_text}."
        )
    else:
        lines.append("Seven-day proposal fill KPI: no proposals in the period.")
    from predictions import PredictionStore

    scorecard = PredictionStore().verdict_scorecard()
    if scorecard:
        lines.append("Committee verdict scorecard:")
        for persona in ("bull", "bear", "pm"):
            tally = scorecard.get(persona)
            if not tally:
                continue
            lines.append(
                f"  {persona}: n={tally['n']}, hit={tally['hit']}, "
                f"partial={tally['partial']}, miss={tally['miss']}, "
                f"score={tally['score']:.0%}, weight={tally['weight']:.2f}."
            )
    else:
        lines.append("Committee verdict scorecard: no resolved forecasts yet.")

    current = lessons_store.read_lessons()
    if _AUTO_LESSONS_MARKER in current:
        current = current.split(_AUTO_LESSONS_MARKER, 1)[0].rstrip()
    if current == "(no lessons recorded yet)":
        current = "# Desk lessons"
    updated = current.rstrip() + "\n\n" + "\n".join(lines) + "\n"
    lessons_store.set_lessons(updated)
    return updated


def _record_reflection_run(before: dict[str, int]) -> None:
    run = {
        "at": datetime.now(timezone.utc).isoformat(),
        "pending_before": before,
        "graded_trades": sum(bool(e.get("thesis_grade")) for e in J._load()),
        "graded_debates": sum(bool(d.get("grade")) for d in load_debates()),
        "lessons_updated": True,
    }
    history = store().load("reflection_runs", []) or []
    history.append(run)
    store().save("reflection_runs", history[-100:])
    history = store().load("reflection_runs", []) or []
    history.append(run)
    store().save("reflection_runs", history[-100:])


def h_pending_predictions(inp: dict | None = None) -> str:
    from predictions import PredictionStore
    matured_non_price = [e for e in PredictionStore().matured() if e["category"] != "price"]
    limit = max(1, min(int((inp or {}).get("limit", 5)), 5))
    return json.dumps(matured_non_price[:limit], indent=2) if matured_non_price else "(none matured)"


def pending_learning_work() -> dict[str, int]:
    """Count resolved outcomes that reflection can turn into graded evidence."""
    ungraded_trades = sum(
        1 for e in J._load()
        if e.get("status") == "closed" and not e.get("thesis_grade")
    )
    ungraded_debates = sum(
        1 for d in load_debates()
        if not d.get("grade") and _debate_resolution(d) is not None
    )
    from predictions import PredictionStore
    matured_predictions = sum(
        1 for p in PredictionStore().matured()
        if p.get("category") != "price"
    )
    return {
        "ungraded_trades": ungraded_trades,
        "ungraded_debates": ungraded_debates,
        "matured_non_price_predictions": matured_predictions,
    }


def has_pending_learning_work() -> bool:
    return any(pending_learning_work().values())


def h_resolve_prediction(inp: dict) -> str:
    from predictions import PredictionStore
    pred_id = str(inp.get("prediction_id", "")).strip()
    justification = str(inp.get("justification", "")).strip()
    if not justification:
        return "Rejected: justification required (one line, cite what you found)."
    store = PredictionStore()
    p = store.get(pred_id)
    if not p:
        return f"Rejected: no prediction {pred_id}."
    if p["category"] == "price":
        return "Rejected: price predictions auto-resolve from quotes; don't override here."
    if p["resolved"]:
        return f"Already resolved: {pred_id}."
    resolved = store.resolve(pred_id, outcome=bool(inp.get("outcome")), note=justification)
    return f"Resolved {pred_id}: outcome={resolved['outcome']} brier={resolved['brier']}. {justification}"


def h_resolve_predictions_batch(inp: dict) -> str:
    from datetime import date
    from predictions import PredictionStore

    resolutions = inp.get("resolutions") or []
    if not resolutions or len(resolutions) > 5:
        return "Rejected: provide 1-5 prediction resolutions per batch."
    predictions = PredictionStore()._load()
    by_id = {p.get("id"): p for p in predictions}
    today = date.today()
    updated, rejected, seen = [], [], set()
    for item in resolutions:
        pred_id = str(item.get("prediction_id", "")).strip()
        justification = str(item.get("justification", "")).strip()
        prediction = by_id.get(pred_id)
        if pred_id in seen:
            rejected.append(f"{pred_id}: duplicate in batch")
            continue
        seen.add(pred_id)
        if not justification:
            rejected.append(f"{pred_id}: justification required")
        elif not prediction:
            rejected.append(f"{pred_id}: not found")
        elif prediction.get("category") == "price":
            rejected.append(f"{pred_id}: price predictions resolve automatically")
        elif prediction.get("resolved"):
            rejected.append(f"{pred_id}: already resolved")
        elif str(prediction.get("horizon_date", "9999-12-31")) > today.isoformat():
            rejected.append(f"{pred_id}: prediction has not matured")
        else:
            outcome = bool(item.get("outcome"))
            prediction.update(
                resolved=True, outcome=outcome, resolution_note=justification,
                resolved_at=datetime.now(timezone.utc).isoformat(),
                brier=round((float(prediction["probability"]) - float(outcome)) ** 2, 4),
            )
            updated.append(pred_id)
    if updated:
        PredictionStore()._save(predictions)
    return json.dumps({"resolved": updated, "rejected": rejected})


HANDLERS = {
    "get_journal_summary": h_summary,
    "get_recent_trades": h_recent,
    "get_risk_settings": h_risk,
    "get_lessons": h_lessons,
    "set_lessons": h_set_lessons,
    "propose_risk_change": h_propose_risk_change,
    "get_pending_predictions": h_pending_predictions,
    "resolve_prediction": h_resolve_prediction,
    "resolve_predictions_batch": h_resolve_predictions_batch,
    "get_ungraded_trades": h_ungraded_trades,
    "grade_trade": h_grade_trade,
    "grade_trades_batch": h_grade_trades_batch,
    "get_ungraded_debates": h_ungraded_debates,
    "grade_debate": h_grade_debate,
    "grade_debates_batch": h_grade_debates_batch,
    "get_shadow_stats": h_shadow_stats,
    "update_beliefs": h_update_beliefs,
    "propose_param_change": h_propose_param_change,
    "submit_strategy": h_submit_strategy,
}


# ------------------------------ deploy + run ---------------------------------
def deploy_reflect() -> str:
    state = load_state()
    agent_id = state.get(AGENT_ID_KEY)
    if agent_id:
        if state.get(AGENT_SPEC_KEY) != SPEC_VERSION:
            cur = client().beta.agents.retrieve(agent_id)
            client().beta.agents.update(agent_id, version=cur.version, model=MODEL,
                                        system=SYSTEM, tools=TOOLS)
            state[AGENT_SPEC_KEY] = SPEC_VERSION
            save_state(state)
            print(f"[deploy] updated reflect agent {agent_id}")
        else:
            print(f"[deploy] reflect agent already hosted: {agent_id}")
        return agent_id
    agent = client().beta.agents.create(name="SPY Reflection Reviewer", model=MODEL,
                                        system=SYSTEM, tools=TOOLS)
    state[AGENT_ID_KEY] = agent.id
    state[AGENT_SPEC_KEY] = SPEC_VERSION
    save_state(state)
    print(f"[deploy] hosted new reflect agent on CMA: {agent.id} (v{agent.version})")
    return agent.id


def run_reflection(agent_id: str) -> None:
    before = pending_learning_work()
    refresh_evidence_lessons()
    print(f"[reflect] pending work: {before}; deterministic evidence lessons saved", flush=True)
    env_id = get_or_create_environment()
    session = client().beta.sessions.create(agent=agent_id, environment_id=env_id,
                                            title="reflection")
    print(f"[reflect] session {session.id}")
    print(f"[reflect] watch live: {console_url(session.id)}\n")

    c = client()
    pending: list = []
    with c.beta.sessions.events.stream(session_id=session.id) as stream:
        c.beta.sessions.events.send(session_id=session.id, events=[{
            "type": "user.message",
            "content": [{"type": "text", "text":
                "Reflect on my trading journal now. Update my lessons honestly, and "
                "only if the evidence is sufficient, propose one small bounded risk "
                "change (otherwise recommend no change and say why). Then check "
                "get_pending_predictions and resolve any matured non-price "
                "predictions with web_search + resolve_prediction."}],
        }])
        for event in stream:
            t = event.type
            if t == "agent.message":
                for b in event.content:
                    if b.type == "text":
                        print(b.text, end="", flush=True)
            elif t == "agent.custom_tool_use":
                pending.append(event)
            elif t == "session.status_terminated":
                break
            elif t == "session.status_idle":
                stop = getattr(getattr(event, "stop_reason", None), "type", None)
                if stop == "requires_action":
                    results = []
                    for ev in pending:
                        fn = HANDLERS.get(ev.name)
                        try:
                            out = fn(getattr(ev, "input", {}) or {}) if fn else f"unknown tool {ev.name}"
                        except Exception as exc:  # noqa: BLE001
                            out = f"Host tool {ev.name} failed: {type(exc).__name__}: {exc}"
                            print(f"\n[reflect] {out}", flush=True)
                        results.append({"type": "user.custom_tool_result",
                                        "custom_tool_use_id": ev.id,
                                        "content": [{"type": "text", "text": str(out)}]})
                    print(f"\n[reflect] returning {len(results)} tool result(s)", flush=True)
                    pending = []
                    if results:
                        c.beta.sessions.events.send(session_id=session.id, events=results)
                    continue
                break

    refresh_evidence_lessons()
    _record_reflection_run(before)
    print("\n\n--- updated lessons ---")
    print(lessons_store.read_lessons())
    sugg = lessons_store.list_suggestions()
    if sugg:
        print("\n--- pending risk suggestions (apply via copilot if you agree) ---")
        for s in sugg:
            if s.get("status") == "suggested":
                print(f"  {s['parameter']} -> {s['value']}  ({s['rationale']})")
    report_cost(session.id, model=MODEL, label="reflection")


def main() -> None:
    args = sys.argv[1:]
    if "--if-needed" in args:
        counts = pending_learning_work()
        total = sum(counts.values())
        print(f"[reflect] pending learning work: {counts}")
        if total == 0:
            print("[reflect] no new resolved outcomes; skipping reflection session.")
            return
    agent_id = deploy_reflect()
    if "deploy" in args:
        print("[reflect] deploy-only."); return
    # events.stream has no overall deadline; a stalled connection would hang the
    # scheduled job forever. The deterministic digest is already saved by then.
    import signal

    def _timeout(signum, frame):
        raise TimeoutError("reflection session exceeded its time limit")

    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(1200)
    try:
        run_reflection(agent_id)
    except TimeoutError as ex:
        print(f"\n[reflect] {ex}; deterministic lessons were saved, narrative update skipped.")
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    main()
