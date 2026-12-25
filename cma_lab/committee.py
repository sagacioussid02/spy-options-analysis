"""
Investment committee — bull, bear, and PM as SEPARATE hosted CMA sessions.

The point of separate sessions (not one agent role-playing three parts): the
bear must argue against a case it didn't write, in a context that doesn't
already agree with it. That's what makes disagreement real instead of
self-confirming.

Flow: Bull gathers evidence and submits a case -> Bear receives the FULL bull
case and rebuts (or proposes an alternative) -> PM receives both cases plus
desk-activity and regret stats, and either proposes a trade (sim lane
auto-executes; live lane queues for human approval via advisor.py) or passes
(which is itself recorded and later graded, so timidity is measurable).

Every run is persisted to cma_lab/debates/<id>.json. Journal/shadow entries
carry the debate_id so reflection can later ask "did the bear call this?".

Stance carried through from openspec/changes/agentic-trader-v2/design.md: the
engine's score is EVIDENCE the personas weigh, never a checklist they must
satisfy. Uncertainty should shrink size, not force a pass.

Run:
    .venv/bin/python cma_lab/committee.py           # one debate
    .venv/bin/python cma_lab/committee.py --once    # same (explicit)
    .venv/bin/python cma_lab/committee.py deploy    # (re)deploy the 3 personas only
"""
from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from advisor import (
    STRATEGIES,
    h_engine,
    h_lessons,
    h_recent,
    h_risk,
    h_standing,
    h_summary,
)
from chunk6_read_agent import READ_TOOLS
import exploration
from execution import J, execute_autonomous, execute_sim, h_propose
from futurist import theses_index_text
from playbook import Playbook
from trade_intent import describe_decision_for_agents
from lab import (
    ROBINHOOD_MCP_URL,
    TICKER,
    client,
    console_url,
    ensure_robinhood_credential,
    get_or_create_environment,
    get_or_create_vault,
    load_state,
    report_cost,
    save_state,
)
from shadow import ShadowStore
from store import store

REPO_ROOT = Path(__file__).resolve().parent.parent
MODEL = "claude-haiku-4-5"          # personas run cheap; reflect/futurist run Sonnet later

# ------------------------------ beliefs (persistent, per-persona) ------------
SEED_BELIEFS = {
    "bull": "# Bull beliefs\n\nStart neutral: uptrends tend to persist longer than "
            "the tape 'feels' safe to buy into, and sentiment tends to lag price. "
            "No regime-specific priors yet — this file should only be updated from "
            "graded evidence (see reflect.py), not vibes.\n",
    "bear": "# Bear beliefs\n\nStart neutral: mean reversion is underrated right "
            "after a sharp rip, and conviction is often highest just before it's "
            "wrong. No regime-specific priors yet — update only from graded "
            "evidence.\n",
    "pm": "# PM beliefs\n\nStart neutral: weigh bull vs bear by track record, not "
          "by who argues more confidently. Size to conviction; uncertainty means "
          "smaller, not zero. No regime-specific priors yet.\n",
}


def _read_beliefs(persona: str) -> str:
    from predictions import PredictionStore

    beliefs = store().load("beliefs", {}) or {}
    if persona not in beliefs:
        beliefs[persona] = SEED_BELIEFS.get(persona, f"# {persona} beliefs\n\n(no notes yet)\n")
        store().save("beliefs", beliefs)
    text = beliefs[persona]
    score = PredictionStore().verdict_scorecard().get(persona, {})
    if score.get("n"):
        weight = score.get("weight", 1.0)
        text += (
            f"\n\nCalibration overlay (host-generated): n={score['n']}, "
            f"hit={score['hit']}, partial={score['partial']}, miss={score['miss']}, "
            f"weight={weight:.2f}. Treat this evidence as weight, not a veto; "
            f"weights change only after 20 resolved forecasts.\n"
        )
    words = text.split()
    return text if len(words) <= 3000 else " ".join(words[-3000:])


# ------------------------------ debates (collection "debates") ---------------
def load_debates() -> list[dict]:
    """All recorded debates, oldest first (by created_at)."""
    docs = store().load("debates", {}) or {}
    return sorted(docs.values(), key=lambda d: d.get("created_at", ""))


def save_debate(debate: dict) -> None:
    from predictions import PredictionStore

    entries = [e for e in J._load() if e.get("debate_id") == debate.get("id")]
    shadows = [e for e in ShadowStore()._load() if e.get("debate_id") == debate.get("id")]
    PredictionStore().log_committee_verdict(
        debate=debate,
        journal_entry=entries[-1] if entries else None,
        shadow_entry=shadows[-1] if shadows else None,
    )
    docs = store().load("debates", {}) or {}
    docs[debate["id"]] = debate
    store().save("debates", docs)


def _compact(text, limit: int = 220) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def _case_report(label: str, case: dict) -> list[str]:
    if not case:
        return [f"{label}: no structured case captured."]
    confidence = case.get("confidence")
    confidence_text = f", confidence {float(confidence):.0%}" if isinstance(confidence, (int, float)) else ""
    lines = [f"{label} ({case.get('stance', 'stance unavailable')}{confidence_text}): "
             f"{_compact(case.get('thesis'), 260)}"]
    evidence = case.get("key_evidence") or []
    if evidence:
        lines.append(f"  Drivers: {_compact('; '.join(map(str, evidence[:2])), 260)}")
    return lines


def _operator_report(debate: dict, journal_entry: Optional[dict],
                     shadow_entry: Optional[dict]) -> dict:
    engine = debate.get("engine_snapshot")
    if isinstance(engine, str):
        try:
            engine = json.loads(engine)
        except (json.JSONDecodeError, TypeError):
            engine = {}
    engine = engine if isinstance(engine, dict) else {}
    engine_decision = (engine.get("decision")
                       or (engine.get("recommendation") or {}).get("action")
                       or "unavailable")
    score = engine.get("final_score")
    confidence = engine.get("confidence")
    engine_line = f"Engine signal: {engine_decision}"
    if score is not None:
        engine_line += f" | score {score}"
    if confidence:
        engine_line += f" | confidence {confidence}"

    decision = debate.get("pm_decision") or {}
    ticker = str(debate.get("ticker") or "UNKNOWN").upper()
    action = str(decision.get("decision") or "no_decision").upper()
    trade = None
    lines = [f"SIGNAL REPORT — {ticker}", engine_line]
    explanations = (engine.get("recommendation") or {}).get("explanation") or []
    if explanations:
        lines.append(f"Engine drivers: {_compact('; '.join(map(str, explanations[:2])), 260)}")

    if journal_entry:
        side = str(journal_entry.get("side") or "buy").upper()
        symbol = str(journal_entry.get("symbol") or ticker).upper()
        quantity = float(journal_entry.get("quantity") or 0)
        mode = str(journal_entry.get("mode") or "unknown").upper()
        status = str(journal_entry.get("status") or "unknown")
        broker_state = journal_entry.get("broker_order_state")
        order_status = f", broker {broker_state}" if broker_state else ""
        lines.append(f"Committee signal: {side} {quantity:g} {symbol} | {mode} / {status}{order_status}")
        pm_reason = journal_entry.get("thesis") or "proposal recorded"
        action = side
        trade = {
            "side": side.lower(),
            "symbol": symbol,
            "quantity": quantity,
            "mode": mode.lower(),
            "journal_status": status,
            "broker_status": broker_state,
            "filled": status in ("executed", "open") or broker_state == "filled",
        }
        notification_body = (f"{side} {quantity:g} {symbol}; {mode.lower()} / {status}{order_status}. "
                             f"PM: {_compact(pm_reason, 150)}")
    elif decision.get("decision") == "pass":
        action = "PASS"
        lines.append("Committee signal: PASS | no order placed")
        hypothetical = (debate.get("bull_case") or {}).get("suggested_trade") or {}
        hypothetical_text = ""
        if hypothetical.get("side") and hypothetical.get("side") != "none":
            trade = {
                "side": str(hypothetical.get("side")).lower(),
                "symbol": str(hypothetical.get("symbol") or ticker).upper(),
                "quantity": float(hypothetical.get("quantity") or 0),
                "mode": None,
                "journal_status": "not_placed",
                "broker_status": None,
                "filled": False,
            }
            hypothetical_text = (f"Bull alternative: {str(hypothetical.get('side')).upper()} "
                                 f"{float(hypothetical.get('quantity') or 0):g} "
                                 f"{str(hypothetical.get('symbol') or ticker).upper()} (not placed)")
            lines.append(hypothetical_text)
        pm_reason = (decision.get("reason") or (shadow_entry or {}).get("reason")
                     or "PM passed without a recorded reason")
        notification_body = f"PASS {ticker}; no order. {hypothetical_text} PM: {_compact(pm_reason, 140)}"
    else:
        pm_reason = decision.get("note") or "; ".join(decision.get("errors") or []) or action
        lines.append(f"Committee signal: {action} | no order confirmed")
        notification_body = f"{action} {ticker}; no order confirmed. {_compact(pm_reason, 150)}"

    lines.extend(_case_report("Bull", debate.get("bull_case") or {}))
    lines.extend(_case_report("Bear", debate.get("bear_case") or {}))
    lines.append(f"PM reasoning: {_compact(pm_reason, 300)}")

    lesson_text = h_lessons({})
    lesson_lines = [
        _compact(line.lstrip("-* "), 220)
        for line in str(lesson_text or "").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
        and "no lessons recorded" not in line.lower()
    ][:2]
    if lesson_lines:
        lines.append("Existing desk learnings (not necessarily new today):")
        lines.extend(f"  - {lesson}" for lesson in lesson_lines)
    else:
        lines.append("Desk learnings: none recorded yet.")

    notification = {
        "event": "spy_desk_signal",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "ticker": ticker,
        "engine": {
            "signal": engine_decision,
            "score": score,
            "confidence": confidence,
            "drivers": explanations[:2],
        },
        "committee": {
            "decision": action,
            "reason": _compact(pm_reason, 500),
        },
        "trade": trade,
        "agents": {
            "bull": _notification_case(debate.get("bull_case") or {}),
            "bear": _notification_case(debate.get("bear_case") or {}),
        },
        "learnings": lesson_lines,
    }
    order_text = "none"
    if trade:
        order_text = (f"{trade['side'].upper()} {trade['quantity']:g} {trade['symbol']} "
                      f"{trade.get('mode') or ''} {trade['journal_status']}").strip()
    toast_body = _compact(
        f"ENGINE {engine_decision} ({score if score is not None else 'n/a'}/{confidence or 'n/a'}) | "
        f"PM {action} | ORDER {order_text} | {_compact(pm_reason, 120)}",
        240,
    )
    return {
        "text": "\n".join(lines),
        "notification": notification,
        "notification_title": f"{ticker}: {action}",
        "notification_body": toast_body,
    }


def _notification_case(case: dict) -> dict:
    if not case:
        return {"stance": None, "confidence": None, "summary": "No structured case captured."}
    confidence = case.get("confidence")
    return {
        "stance": case.get("stance"),
        "confidence": confidence,
        "summary": _compact(case.get("thesis"), 500),
        "drivers": [str(item) for item in (case.get("key_evidence") or [])[:2]],
    }


def _mobile_notification_body(notification: dict) -> str:
    engine = notification.get("engine") or {}
    committee = notification.get("committee") or {}
    trade = notification.get("trade") or {}
    agents = notification.get("agents") or {}
    ticker = notification.get("ticker", "UNKNOWN")
    order_text = "none"
    if trade:
        order_text = (f"{trade.get('side', '').upper()} {trade.get('quantity', 0):g} "
                      f"{trade.get('symbol', ticker)} {trade.get('journal_status', 'unknown')} "
                      f"filled={bool(trade.get('filled'))}")
    line_one = (f"{ticker} | Engine {engine.get('signal', 'n/a')} "
                f"{engine.get('score', 'n/a')}/{engine.get('confidence', 'n/a')} | "
                f"PM {committee.get('decision', 'n/a')} | Order {order_text}")
    bull = agents.get("bull") or {}
    bear = agents.get("bear") or {}
    why_parts = [f"PM: {_compact(committee.get('reason'), 130)}"]
    if bull.get("summary"):
        why_parts.append(f"Bull: {_compact(bull['summary'], 80)}")
    if bear.get("summary"):
        why_parts.append(f"Bear: {_compact(bear['summary'], 80)}")
    learnings = notification.get("learnings") or []
    if learnings:
        why_parts.append(f"Lesson: {_compact(learnings[0], 80)}")
    line_two = "Why: " + " | ".join(why_parts)
    return _compact(line_one, 240) + "\n" + _compact(line_two, 240)


def _send_ntfy_notification(title: str, notification: dict) -> dict:
    from notifications import send_ntfy_text

    return send_ntfy_text(title, _mobile_notification_body(notification))


def _notify_operator(title: str, body: str, notification: Optional[dict] = None) -> dict:
    import shutil
    import subprocess

    delivery = {"ntfy": _send_ntfy_notification(title, notification or {})}
    osascript = shutil.which("osascript")
    if not osascript:
        message = "osascript not found; structured notification remains in debate record"
        print(f"Notification unavailable: {message}.")
        delivery["macos"] = {"status": "unavailable", "detail": message}
        return delivery

    def quote(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'

    script = f"display notification {quote(body)} with title {quote(title)}"
    try:
        result = subprocess.run([osascript, "-e", script], capture_output=True,
                                text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        message = str(exc)
        print(f"Notification unavailable: {message}; structured record remains saved.")
        delivery["macos"] = {"status": "error", "detail": _compact(message, 300)}
    else:
        if result.returncode:
            message = _compact(result.stderr, 300)
            print(f"Notification unavailable: {message}; structured record remains saved.")
            delivery["macos"] = {"status": "error", "detail": message}
        else:
            delivery["macos"] = {
                "status": "submitted_to_notification_center",
                "detail": "osascript returned success; macOS display permissions are not verifiable by this process.",
            }
    return delivery


# ------------------------------ desk-activity nudge (task 3.5) ---------------
def _activity_status() -> str:
    recent = load_debates()[-5:]
    proposed = sum(1 for d in recent
                   if (d.get("pm_decision") or {}).get("decision") == "propose")
    if len(recent) >= 3 and proposed < 3:
        return (f"UNDER-TRADING: only {proposed} of the last {len(recent)} committee "
                f"sessions proposed a trade. A pass must be argued for like a "
                f"position — prefer a small, sized-down entry over silence when the "
                f"case is merely uncertain rather than bad.")
    return f"Desk activity: {proposed} of the last {len(recent)} sessions proposed a trade."


def _debate_track_record() -> str:
    """Per-persona grading tally from reflect.py's grade_debate — feeds the PM's
    calibration context on who to trust under disagreement."""
    tally = {"bull_right": 0, "bear_right": 0, "both_wrong": 0, "unclear": 0}
    n = 0
    for d in load_debates():
        g = d.get("grade")
        if g in tally:
            tally[g] += 1
            n += 1
    if n == 0:
        return "Debate track record: no graded debates yet."
    return (f"Debate track record (n={n} graded): bull_right={tally['bull_right']}, "
            f"bear_right={tally['bear_right']}, both_wrong={tally['both_wrong']}, "
            f"unclear={tally['unclear']}.")


# ------------------------------ shared read tools/handlers --------------------
def h_components(_i) -> str:
    """Individual engine component scores + raw market conditions — deliberately
    WITHOUT the blended final_score/decision, so personas reason over the
    components instead of anchoring on the verdict label."""
    data, problem = describe_decision_for_agents()
    if data is None:
        return problem
    view = {
        "component_scores": data.get("component_scores"),
        "market_conditions": data.get("market_conditions"),
        "entry_strategy": data.get("entry_strategy"),
    }
    return json.dumps(view, indent=2)


def h_regret(_i) -> str:
    return json.dumps(ShadowStore().summarize())


READ_CUSTOM_TOOLS = [
    {"type": "custom", "name": "get_engine_analysis",
     "description": "The decision engine's latest full analysis (final_decision.json) "
                    "for whichever ticker this session's kickoff message names.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_engine_components",
     "description": "The decision engine's INDIVIDUAL component scores and raw market "
                    "conditions for this session's ticker, without the blended verdict. "
                    "Reason from these, not from a single headline number.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_journal_summary",
     "description": "The desk's track record: win-rate and P&L by strategy, "
                    "regime, and conviction bucket, with sample counts.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_recent_trades",
     "description": "The most recent journal entries (theses, outcomes, reflections).",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_lessons",
     "description": "Distilled lessons from past trades, written by reflection.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_risk_settings",
     "description": "Current effective risk settings + hard caps.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_account_standing",
     "description": "Live buying power, cash, and account value.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"type": "custom", "name": "get_regret_stats",
     "description": "Hit-rate of past committee PASSes — of the trades we didn't "
                    "take, how many would have profited. Use this to calibrate "
                    "whether the desk is too timid.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
]

READ_HANDLERS = {
    "get_engine_analysis": h_engine,
    "get_engine_components": h_components,
    "get_journal_summary": h_summary,
    "get_recent_trades": h_recent,
    "get_lessons": h_lessons,
    "get_risk_settings": h_risk,
    "get_account_standing": h_standing,
    "get_regret_stats": h_regret,
}

_EXIT_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "target": {"type": "number", "description": "take-profit price"},
        "stop": {"type": "number", "description": "stop-loss price"},
        "time_stop": {"type": "string", "description": "ISO date to exit by regardless"},
    },
    "required": ["target", "stop", "time_stop"],
    "additionalProperties": False,
}

SUBMIT_CASE_TOOL = {
    "type": "custom", "name": "submit_case",
    "description": "Submit your structured case once you've gathered context. "
                   "Call this exactly once, as your final action.",
    "input_schema": {
        "type": "object",
        "properties": {
            "stance": {"type": "string", "description": "'bull' or 'bear'"},
            "thesis": {"type": "string", "description": "1-3 sentences, concrete "
                       "and falsifiable — not a vibe."},
            "key_evidence": {"type": "array", "items": {"type": "string"},
                             "description": "2-4 specific data points that matter most."},
            "suggested_trade": {
                "type": "object",
                "description": "The trade that fits your read — even a bear case "
                               "should specify one (it can be a stand-aside/no "
                               "position with side='none').",
                "properties": {
                    "side": {"type": "string", "description": "buy | none"},
                    "symbol": {"type": "string"},
                    "quantity": {"type": "number"},
                    "entry_style": {"type": "string", "description": "limit or market"},
                    "limit_price": {"type": "number"},
                    "horizon_sessions": {
                        "type": "integer",
                        "description": "Number of sessions to grade the PM verdict; default 5",
                    },
                    "order_tactic": {
                        "type": "string",
                        "description": "marketable (execute at/through current bid/ask) or dip_buy (wait for the stated limit)",
                    },
                    "expires_at": {
                        "type": "string",
                        "description": "ISO-8601 deadline; unfilled orders are cancelled at expiry",
                    },
                    "exit_plan": _EXIT_PLAN_SCHEMA,
                },
                "required": ["side", "symbol", "quantity", "entry_style", "exit_plan"],
                "additionalProperties": False,
            },
            "confidence": {"type": "number", "description": "0..1, calibrated — "
                          "don't inflate it to sound persuasive."},
        },
        "required": ["stance", "thesis", "key_evidence", "suggested_trade", "confidence"],
        "additionalProperties": False,
    },
}

PROPOSE_TOOL = {
    "type": "custom", "name": "propose_trade",
    "description": "Record a trade proposal. mode='live' (the default) places a "
                   "REAL order automatically when the host-side caps allow it "
                   "(small notional, risk gate, sleeve cap); mode='sim' is paper "
                   "only. Every proposal must be falsifiable: kill_criteria + a "
                   "full exit_plan.",
    "input_schema": {
        "type": "object",
        "properties": {
            "thesis": {"type": "string"},
            "conviction": {"type": "number", "description": "0..1"},
            "regime": {"type": "string"},
            "strategy": {"type": "string", "description": f"one of: {STRATEGIES}"},
            "side": {"type": "string"},
            "symbol": {"type": "string"},
            "quantity": {"type": "number"},
            "entry_style": {"type": "string"},
            "limit_price": {"type": "number"},
            "horizon_sessions": {
                "type": "integer",
                "description": "Number of sessions to grade this PM verdict; default 5",
            },
            "order_tactic": {"type": "string", "description":
                "marketable for high-conviction limits (host reprices at/through the live ask), "
                "or dip_buy to wait only until expires_at."},
            "expires_at": {"type": "string", "description":
                "ISO-8601 order deadline. Defaults to eight hours when omitted."},
            "time_in_force": {"type": "string", "description": "gfd (default) or gtc"},
            "kill_criteria": {"type": "string", "description": "What specific price "
                              "action or event would prove this thesis wrong?"},
            "exit_plan": _EXIT_PLAN_SCHEMA,
            "mode": {"type": "string", "description": "'live' (default): real order, "
                     "auto-placed within the host caps. 'sim': paper only — "
                     "use it only when you want no real money at risk."},
            "hypothesis_id": {"type": "string", "description": "If this trade comes "
                     "from a registered playbook hypothesis, its id — links the "
                     "outcome back to that hypothesis's trial stats. Trial-status "
                     "hypotheses go live at a $10 notional cap."},
            "origin_reason": {"type": "string", "description": "Why this proposal, "
                      "honestly: 'engine_aligned' (evidence lines up with the "
                      "engine's blended lean), 'against_engine' (you're going "
                      "against it), 'hunch' (a gut call not fully backed by either "
                      "case), or 'untested_playbook' (from a trial-status "
                      "hypothesis). This is how the desk learns whether off-book "
                      "instinct has edge — don't mark engine_aligned just to look "
                      "more rigorous than you are."},
        },
        "required": ["thesis", "conviction", "side", "symbol", "quantity", "entry_style",
                     "kill_criteria", "exit_plan", "order_tactic", "expires_at", "origin_reason"],
        "additionalProperties": False,
    },
}

REGISTER_HYPOTHESIS_TOOL = {
    "type": "custom", "name": "register_hypothesis",
    "description": "Register a new named strategy idea to trial in the sim lane "
                   "— \"let's try this way!\" Deduped by name: registering an "
                   "existing idea returns it unchanged instead of duplicating it. "
                   "It starts in 'trial' status (sim-only) and graduates to "
                   "'active' (live-eligible) or 'retired' automatically, by a "
                   "fixed rule, once it has enough trials — never by a model's "
                   "say-so.",
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Short name, e.g. 'fade-friday-strength'."},
            "rule": {"type": "string", "description": "Plain-English entry/exit rule."},
            "rationale": {"type": "string", "description": "Why you think this has edge."},
            "min_trials": {"type": "number", "description": "Trials needed before "
                          "graduation/retirement is evaluated (default 10)."},
        },
        "required": ["name", "rule", "rationale"],
        "additionalProperties": False,
    },
}


def make_h_register_hypothesis(persona: str):
    def _h(inp: dict) -> str:
        h = Playbook().register(
            name=str(inp.get("name", "")).strip(),
            rule=str(inp.get("rule", "")).strip(),
            rationale=str(inp.get("rationale", "")).strip(),
            proposed_by=persona,
            min_trials=int(inp.get("min_trials", 10) or 10),
        )
        return f"Hypothesis registered: {h['name']} (id={h['id']}, status={h['status']})."
    return _h


LOG_PREDICTION_TOOL = {
    "type": "custom", "name": "log_prediction",
    "description": "Log a falsifiable probabilistic forecast — cheap, and it "
                   "builds your calibration track record even in sessions with "
                   "no trade. Must be measurable and resolvable by horizon_date; "
                   "vague claims are rejected. Log at least one per session.",
    "input_schema": {
        "type": "object",
        "properties": {
            "claim": {"type": "string", "description": "A specific, falsifiable statement."},
            "probability": {"type": "number", "description": "0.05-0.95, calibrated "
                            "— don't default to 0.5 or 0.9 out of habit."},
            "category": {"type": "string", "description": "price | macro | industry | stock"},
            "horizon_date": {"type": "string", "description": "ISO date this "
                            "resolves by, e.g. 2026-07-31"},
            "basis": {"type": "string", "description": "Why you believe this."},
            "symbol": {"type": "string", "description": "REQUIRED for category="
                      "price — the ticker, so it can auto-resolve from quotes."},
            "level": {"type": "number", "description": "REQUIRED for category=price "
                     "— the price level."},
            "direction": {"type": "string", "description": "REQUIRED for category="
                         "price — 'above' or 'below' the level."},
        },
        "required": ["claim", "probability", "category", "horizon_date", "basis"],
        "additionalProperties": False,
    },
}


def make_h_log_prediction(persona: str, debate_id: Optional[str] = None):
    def _h(inp: dict) -> str:
        from predictions import PredictionStore, PredictionValidationError
        try:
            p = PredictionStore().log(persona=persona, debate_id=debate_id, **inp)
        except PredictionValidationError as ex:
            return f"Prediction rejected: {ex} Fix it and call log_prediction again."
        return (f"Prediction logged: {p['id']} ({p['category']}, "
                f"p={p['probability']:.2f}, resolves {p['horizon_date']}).")
    return _h


def _calibration_text() -> str:
    from predictions import PredictionStore
    prediction_store = PredictionStore()
    table = prediction_store.calibration_table()
    scorecard = prediction_store.verdict_scorecard()
    if not table:
        return ("Calibration table: no resolved predictions yet — not meaningful "
                "until several predictions mature and resolve.")
    lines = ["Calibration (mean Brier score per persona x category, lower is "
            "better; treat with caution until n is meaningful):"]
    for persona, cats in table.items():
        parts = ", ".join(f"{cat} {stats['mean_brier']} (n={stats['n']})"
                          for cat, stats in cats.items())
        tally = scorecard.get(persona) or {}
        weight = (
            f", committee weight={tally['weight']:.2f} "
            f"(score={tally['score']:.0%}, n={tally['n']})"
            if tally else ""
        )
        lines.append(f"  {persona}: {parts}{weight}")
    for persona, tally in scorecard.items():
        if persona not in table:
            lines.append(
                f"  {persona}: committee weight={tally['weight']:.2f} "
                f"(score={tally['score']:.0%}, n={tally['n']})"
            )
    return "\n".join(lines)


PASS_TOOL = {
    "type": "custom", "name": "pass_with_reason",
    "description": "Decide NOT to trade this session. Must be argued for like a "
                   "position: say specifically what makes THIS case neutral right "
                   "now, not just 'not sure'. This is still recorded and graded "
                   "later against what actually happened.",
    "input_schema": {
        "type": "object",
        "properties": {
            "reason": {"type": "string"},
            "conviction": {"type": "number", "description": "0.05-0.95 confidence in the pass"},
            "horizon_sessions": {"type": "integer", "description": "Default 5 sessions"},
        },
        "required": ["reason"],
        "additionalProperties": False,
    },
}

MCP_SERVERS = [{"type": "url", "name": "robinhood", "url": ROBINHOOD_MCP_URL}]


def _read_toolset():
    return {"type": "mcp_toolset", "mcp_server_name": "robinhood",
            "default_config": {"enabled": False, "permission_policy": {"type": "always_allow"}},
            "configs": [{"name": n, "enabled": True} for n in READ_TOOLS]}


def _web_toolset():
    return {"type": "agent_toolset_20260401", "default_config": {"enabled": False},
            "configs": [{"name": "web_search", "enabled": True}, {"name": "web_fetch", "enabled": True}]}


BULL_TOOLS = [_read_toolset(), _web_toolset(), *READ_CUSTOM_TOOLS,
             SUBMIT_CASE_TOOL, REGISTER_HYPOTHESIS_TOOL, LOG_PREDICTION_TOOL]
BEAR_TOOLS = [_read_toolset(), _web_toolset(), *READ_CUSTOM_TOOLS,
             SUBMIT_CASE_TOOL, REGISTER_HYPOTHESIS_TOOL, LOG_PREDICTION_TOOL]
PM_TOOLS = [_read_toolset(), _web_toolset(), *READ_CUSTOM_TOOLS,
           PROPOSE_TOOL, PASS_TOOL, REGISTER_HYPOTHESIS_TOOL, LOG_PREDICTION_TOOL]

BULL_SYSTEM = (
    "You are the Bull analyst on this trading desk's committee. The desk "
    "trades a basket of names across sectors, not one fixed ticker — the "
    "specific ticker for this session is stated in your kickoff message, "
    "not baked into these instructions; always work off that one. Build the "
    "strongest HONEST case FOR a trade. The engine's blended verdict is "
    "EVIDENCE you weigh, never a checklist you must satisfy — you may build a "
    "case even where it's neutral or bearish, as long as you say why, using "
    "get_engine_components (the individual scores, not just the headline "
    "number), get_journal_summary, get_recent_trades, get_lessons, "
    "get_account_standing, get_risk_settings, get_regret_stats, and "
    "web_search/web_fetch for current context. Be concrete, not hedgy — a "
    "trader risking real size wouldn't submit a mushy case. If you have a "
    "genuinely new angle that isn't just 'buy the dip again', consider "
    "register_hypothesis so it can be trialed and tracked over time. Log at "
    "least one falsifiable prediction with log_prediction before you finish — "
    "predictions are cheap and build your calibration record even when the "
    "trade case is thin. When you're done, call submit_case exactly once."
)

BEAR_SYSTEM = (
    "You are the Bear analyst on this trading desk's committee. The desk "
    "trades a basket of names across sectors, not one fixed ticker — the "
    "specific ticker for this session is named in the Bull's case and the "
    "kickoff message, not baked into these instructions. You will be "
    "given the Bull's full case in your first message. Attack its strongest "
    "points with evidence (engine components, journal base rates, regret "
    "stats, web_search) — cite specifics, don't just express skepticism. If "
    "you think the Bull is largely right but sized wrong, say so. If you see a "
    "genuinely better alternative trade (including a short-term stand-aside), "
    "propose it. If you see a strategy pattern worth tracking over time, "
    "consider register_hypothesis. Log at least one falsifiable prediction "
    "with log_prediction before you finish. Gather your own evidence with "
    "your tools, then call submit_case exactly once with YOUR stance."
)

PM_SYSTEM = (
    "You are the Portfolio Manager for this desk, which trades a basket of "
    "names across sectors, not one fixed ticker — the specific ticker for "
    "this session is named in the Bull/Bear cases and the kickoff message, "
    "not baked into these instructions. You will be given the Bull case, the Bear "
    "case, this session's desk-activity status, and regret stats (whether "
    "recent passes would have profited) in your first message. Decide: "
    "propose_trade OR pass_with_reason. The engine score and either persona's "
    "confidence are EVIDENCE, not permission — a good thesis with real "
    "uncertainty should be SIZED DOWN, not skipped. Passing must be argued for "
    "like a position: what SPECIFICALLY makes this neutral right now? Always "
    "check get_account_standing and get_risk_settings and size within them. "
    "Every propose_trade call requires an honest origin_reason (engine_aligned, "
    "against_engine, hunch, or untested_playbook) — that tagging is how the "
    "desk later learns whether off-book instinct has edge; don't mark "
    "engine_aligned just to look more rigorous than you are. You'll be told "
    "the current exploration-budget status — if it says the desk is "
    "underweight on exploration, that's an invitation, not a demand. If you "
    "size a proposal from a registered playbook hypothesis, pass its "
    "hypothesis_id — trial-status hypotheses trade live but capped at a tiny "
    "$10 notional, so unproven ideas still get real-fill evidence. You'll be shown a calibration table (mean Brier score per "
    "persona) AND a debate track record (how often bull_right vs bear_right "
    "graded historically) — weight bull vs bear by both under disagreement, "
    "not by who sounds more confident. You'll also see the Futurist's theses "
    "index; a strengthening long-horizon view can support a same-day case for "
    "this session's ticker. "
    "Log at least one falsifiable prediction with "
    "log_prediction before you finish, win or pass."
)


def _deploy(name: str, model: str, system: str, tools: list,
            agent_id_key: str, agent_spec_key: str, spec_version: int) -> str:
    state = load_state()
    agent_id = state.get(agent_id_key)
    if agent_id:
        if state.get(agent_spec_key) != spec_version:
            cur = client().beta.agents.retrieve(agent_id)
            client().beta.agents.update(agent_id, version=cur.version, model=model,
                                        system=system, tools=tools, mcp_servers=MCP_SERVERS)
            state[agent_spec_key] = spec_version
            save_state(state)
            print(f"[deploy] updated {name} {agent_id} -> spec v{spec_version}")
        return agent_id
    agent = client().beta.agents.create(name=name, model=model, system=system,
                                        mcp_servers=MCP_SERVERS, tools=tools)
    state[agent_id_key] = agent.id
    state[agent_spec_key] = spec_version
    save_state(state)
    print(f"[deploy] hosted new {name} on CMA: {agent.id} (v{agent.version})")
    return agent.id


def deploy_bull() -> str:
    return _deploy("Committee — Bull", MODEL, BULL_SYSTEM, BULL_TOOLS,
                   "bull_agent_id", "bull_agent_spec", 2)


def deploy_bear() -> str:
    return _deploy("Committee — Bear", MODEL, BEAR_SYSTEM, BEAR_TOOLS,
                   "bear_agent_id", "bear_agent_spec", 2)


def deploy_pm() -> str:
    return _deploy("Committee — PM", MODEL, PM_SYSTEM, PM_TOOLS,
                   "pm_agent_id", "pm_agent_spec", 2)


# ------------------------------ PM tool wrappers (inject debate_id) ----------
def make_h_pm_propose(debate_id: str):
    def _h(inp: dict) -> str:
        inp = dict(inp)
        inp["debate_id"] = debate_id
        # Default is LIVE: a sim default meant execute_autonomous (the only
        # path that places a real order) was never reached and no trade ever
        # hit the broker account. Live is still bounded by SPY_LIVE arming,
        # the $30 notional cap, the 1-share ramp cap, the sleeve exposure cap
        # and risk_gate; execution.py may still downgrade live->sim (trial
        # hypotheses, low-conviction exploration), so the ACTUAL mode is read
        # back below, never assumed from this input.
        inp.setdefault("mode", "live")
        result_msg = h_propose(inp)
        if result_msg.startswith("Proposal rejected"):
            return result_msg
        matches = [e for e in J._load()
                  if e.get("debate_id") == debate_id and e["status"] == "proposed"]
        if not matches:
            return result_msg
        entry = matches[-1]
        if entry.get("mode") == "sim":
            exec_msg = execute_sim(entry)
            return result_msg + " " + exec_msg
        # live: execute_autonomous decides for itself whether this qualifies
        # (armed + under the notional/share caps) — if not, it returns an
        # explanatory message and leaves the entry status='proposed', same
        # as the old always-queue behavior.
        exec_msg = execute_autonomous(entry)
        # Persist why it did/didn't fill — previously a skipped live order left
        # no trace beyond a stdout line nobody read.
        J._update(entry["id"], human_notes=(entry.get("human_notes", "") + " [exec] "
                                            + exec_msg).strip()[:600])
        return result_msg + " " + exec_msg
    return _h


def make_h_pass(debate_id: str, bull_case: dict, engine_snapshot: Optional[dict] = None):
    def _h(inp: dict) -> str:
        reason = str(inp.get("reason", "")).strip() or "no reason given"
        trade = (bull_case or {}).get("suggested_trade") or {}
        symbol = str(trade.get("symbol") or TICKER)
        side = str(trade.get("side") or "buy")
        exit_plan = trade.get("exit_plan") or {}
        if side == "none":
            ShadowStore()  # ensure file exists even with nothing to record
            return f"Passed. Reason: {reason} (no shadow recorded — no bull long/short to grade)."
        quote = _quote_for(symbol)
        note = ""
        if quote is None:
            # Live quote fetch commonly fails when the Robinhood MCP token
            # has lapsed — that's a broker-auth outage, not a reason to drop
            # the pass. Fall back to the engine's own snapshot price (same
            # source the desk already reasoned from this debate) so the pass
            # is still graded later instead of silently vanishing into
            # "unclear" and corrupting the desk's own regret/calibration
            # stats, which read directly off recorded shadow entries.
            # engine_snapshot is h_engine()'s return value: the raw text of
            # final_decision.json (see advisor.py's _read), not a parsed
            # dict — and it may be a plain "(not found: ...)" string or
            # truncated past 6000 chars. Parse defensively; any failure
            # just means no fallback price, not a crash.
            snap = {}
            if isinstance(engine_snapshot, dict):
                snap = engine_snapshot
            elif isinstance(engine_snapshot, str):
                try:
                    snap = json.loads(engine_snapshot)
                except (json.JSONDecodeError, ValueError):
                    snap = {}
            # spy_price is SPY's price: only valid as the entry for SPY itself.
            # (It once became a $692 "AAPL" entry and a -$348/share phantom regret.)
            quote = (snap.get("entry_strategy") or {}).get("current_entry")
            if quote is None and symbol.upper() == "SPY":
                quote = (snap.get("market_conditions") or {}).get("spy_price")
            if quote is None:
                ShadowStore()
                return (f"Passed. Reason: {reason} (no shadow recorded — no live quote "
                        f"and no engine snapshot price available for {symbol}).")
            note = " (entry price from engine snapshot — live quote unavailable)"
        entry = ShadowStore().record_pass(debate_id=debate_id, symbol=symbol, side=side,
                                          entry_price=quote, exit_plan=exit_plan, reason=reason)
        entries = ShadowStore()._load()
        entries[-1].update(
            conviction=float(inp.get("conviction") or (bull_case or {}).get("confidence") or 0.55),
            horizon_sessions=max(1, int(inp.get("horizon_sessions", 5))),
        )
        ShadowStore()._save(entries)
        return f"Passed — recorded as shadow {entry.id}{note} for later grading. Reason: {reason}"
    return _h


def _quote_for(symbol: str):
    from execution import _extract_price
    from lab import mcp_call_tool
    try:
        return _extract_price(mcp_call_tool("get_equity_quotes", {"symbols": [symbol]}))
    except Exception:  # noqa: BLE001
        return None


# ------------------------------ session driver (non-interactive) -------------
SESSION_TIMEOUT_S = 180   # hard wall-clock limit per agent session attempt
SESSION_MAX_ATTEMPTS = 2

def _run_session(*args, **kwargs) -> tuple[str, dict]:
    """Retry wrapper: the event stream gets 'Connection reset by peer' fairly
    often and used to kill the whole debate (so no PM, no trade). Retry with a
    fresh session."""
    import signal
    import time
    import httpx

    def _watchdog(signum, frame):
        raise httpx.ReadTimeout(f"no session completion within {SESSION_TIMEOUT_S}s")

    # events.stream has no overall deadline: a silently stalled connection
    # blocked a scheduled run for 7+ hours. SIGALRM turns that into a
    # TransportError, which the retry below handles with a fresh session.
    signal.signal(signal.SIGALRM, _watchdog)
    last = None
    for attempt in range(1, SESSION_MAX_ATTEMPTS + 1):
        signal.alarm(SESSION_TIMEOUT_S)
        try:
            return _run_session_once(*args, **kwargs)
        except httpx.TransportError as ex:
            last = ex
            if attempt < SESSION_MAX_ATTEMPTS:
                print(f"\n[retry] stream dropped/stalled ({ex}); attempt "
                      f"{attempt}/{SESSION_MAX_ATTEMPTS}; giving up after "
                      f"{SESSION_MAX_ATTEMPTS} attempts")
                time.sleep(3)
        finally:
            signal.alarm(0)
    raise last


def _run_session_once(agent_id: str, env_id: str, vault_id: str, *, title: str,
                  kickoff_text: str, handlers: dict, capture: set[str],
                  require_one_of: Optional[set[str]] = None,
                  max_nudges: int = 1) -> tuple[str, dict]:
    """`require_one_of`: if the session goes idle having finished on its own
    (not via requires_action) without ever calling one of these tool names,
    it gets nudged to actually decide instead of being recorded as having
    silently produced nothing (see the PM caller — a debate that ends in
    prose with no propose_trade/pass_with_reason is a decision-forcing bug,
    not a legitimate 'unclear')."""
    c = client()
    session = c.beta.sessions.create(agent=agent_id, environment_id=env_id,
                                     vault_ids=[vault_id], title=title)
    print(f"  session {session.id} — watch live: {console_url(session.id)}")
    captured: dict = {}
    pending: list = []
    called_tools: set[str] = set()
    session_errors: list[str] = []
    nudges_left = max_nudges
    with c.beta.sessions.events.stream(session_id=session.id) as stream:
        c.beta.sessions.events.send(
            session_id=session.id,
            events=[{"type": "user.message", "content": [{"type": "text", "text": kickoff_text}]}],
        )
        for event in stream:
            t = event.type
            if t == "agent.message":
                for b in event.content:
                    if b.type == "text":
                        print(b.text, end="", flush=True)
            elif t == "agent.custom_tool_use":
                pending.append(event)
                called_tools.add(event.name)
                if event.name in capture:
                    captured[event.name] = getattr(event, "input", {}) or {}
            elif t in ("agent.mcp_tool_use", "agent.tool_use"):
                print(f"\n  · {getattr(event, 'name', '?')}…", flush=True)
            elif t == "session.error":
                print(f"\n[session error] {getattr(event, 'error', event)}")
                session_errors.append(str(getattr(event, "error", event)))
            elif t == "session.status_terminated":
                break
            elif t == "session.status_idle":
                stop = getattr(getattr(event, "stop_reason", None), "type", None)
                if stop == "requires_action":
                    results = []
                    for ev in pending:
                        fn = handlers.get(ev.name)
                        out = fn(getattr(ev, "input", {}) or {}) if fn else f"unknown tool {ev.name}"
                        results.append({"type": "user.custom_tool_result",
                                        "custom_tool_use_id": ev.id,
                                        "content": [{"type": "text", "text": str(out)}]})
                    pending = []
                    if results:
                        c.beta.sessions.events.send(session_id=session.id, events=results)
                    continue
                if (require_one_of and nudges_left > 0
                        and not (called_tools & require_one_of)):
                    nudges_left -= 1
                    print(f"\n  [nudge] no decision tool called yet — pressing for one "
                          f"({nudges_left} nudge(s) left)")
                    nudge_text = (
                        "You haven't called propose_trade or pass_with_reason yet — "
                        "a debate has to end in one or the other. Pick now, based on "
                        "everything you've already gathered. If you're torn, that's "
                        "what pass_with_reason is for."
                    )
                    c.beta.sessions.events.send(
                        session_id=session.id,
                        events=[{"type": "user.message",
                                "content": [{"type": "text", "text": nudge_text}]}],
                    )
                    continue
                print()
                break
    report_cost(session.id, model=MODEL, label=f"{TICKER}:{title}")
    # Reserved key, not a real tool name — lets callers tell a genuinely
    # decision-less session apart from one that crashed on an MCP/API error
    # without having to widen this function's return shape everywhere.
    captured["_diagnostics"] = {"called_tools": sorted(called_tools),
                                "errors": session_errors,
                                "nudged": nudges_left < max_nudges}
    return session.id, captured


# ------------------------------ orchestration ---------------------------------
def _warn_if_vault_token_stale(min_hours: float = 3.0) -> None:
    """The agents reach Robinhood through the vault's access token, which only
    the Mac's sync_vault.py renews. Say so loudly if it is about to lapse."""
    from datetime import datetime, timezone
    from lab import vault_token_status
    status = vault_token_status()
    exp = (status or {}).get("expires_at")
    if exp is None:
        return
    left = (exp - datetime.now(timezone.utc)).total_seconds() / 3600
    if left < min_hours:
        print(f"[vault] WARNING: the vault's Robinhood token {'expired' if left <= 0 else 'expires'} "
              f"{abs(left):.1f}h {'ago' if left <= 0 else 'from now'}; the agents' broker calls will fail. "
              "Run cma_lab/sync_vault.py on the Mac.")


def run_once() -> dict:
    debate_id = "deb_" + uuid.uuid4().hex[:10]
    env_id = get_or_create_environment()
    vault_id = get_or_create_vault()
    ensure_robinhood_credential(vault_id)
    _warn_if_vault_token_stale()

    bull_id = deploy_bull()
    bear_id = deploy_bear()
    pm_id = deploy_pm()

    engine_snapshot = h_engine({})
    activity = _activity_status()
    regret = h_regret({})
    playbook_view = Playbook().context_view()
    theses_view = theses_index_text()
    debate_track_record = _debate_track_record()

    print(f"\n=== committee debate {debate_id} ===")

    print("\n--- BULL ---")
    bull_kickoff = (
        f"Today's ticker: {TICKER}\n\n"
        f"Open today's {TICKER} committee debate as the Bull. Your accumulated beliefs "
        f"(weigh them, don't just recite):\n{_read_beliefs('bull')}\n\n"
        f"The current hypothesis playbook (trial/active/retired ideas the desk "
        f"is tracking):\n{playbook_view}\n\n"
        f"{theses_view}\n\n"
        "Gather context with your tools, then call submit_case with a concrete, "
        "falsifiable case."
    )
    _, bull_captured = _run_session(
        bull_id, env_id, vault_id, title=f"{debate_id}-bull", kickoff_text=bull_kickoff,
        handlers={**READ_HANDLERS, "submit_case": lambda i: "Case recorded.",
                 "register_hypothesis": make_h_register_hypothesis("bull"),
                 "log_prediction": make_h_log_prediction("bull", debate_id)},
        capture={"submit_case"})
    bull_case = bull_captured.get("submit_case", {})

    print("\n--- BEAR ---")
    bear_kickoff = (
        f"Today's ticker: {TICKER}\n\n"
        f"Your beliefs (weigh, don't just recite):\n{_read_beliefs('bear')}\n\n"
        f"The current hypothesis playbook:\n{playbook_view}\n\n"
        f"{theses_view}\n\n"
        f"Here is the Bull's full case:\n{json.dumps(bull_case, indent=2)}\n\n"
        "Attack its strongest points using your own evidence, or propose an "
        "alternative read. Then call submit_case with YOUR stance."
    )
    _, bear_captured = _run_session(
        bear_id, env_id, vault_id, title=f"{debate_id}-bear", kickoff_text=bear_kickoff,
        handlers={**READ_HANDLERS, "submit_case": lambda i: "Case recorded.",
                 "register_hypothesis": make_h_register_hypothesis("bear"),
                 "log_prediction": make_h_log_prediction("bear", debate_id)},
        capture={"submit_case"})
    bear_case = bear_captured.get("submit_case", {})

    print("\n--- PM ---")
    pm_kickoff = (
        f"Today's ticker: {TICKER}\n\n"
        f"Your beliefs (weigh, don't just recite):\n{_read_beliefs('pm')}\n\n"
        f"The current hypothesis playbook:\n{playbook_view}\n\n"
        f"{theses_view}\n\n"
        f"Bull case:\n{json.dumps(bull_case, indent=2)}\n\n"
        f"Bear case:\n{json.dumps(bear_case, indent=2)}\n\n"
        f"{activity}\n"
        f"{debate_track_record}\n"
        f"Regret stats (past passes graded against what happened): {regret}\n"
        f"{_calibration_text()}\n"
        f"{exploration.status_text()}\n\n"
        "Decide: propose_trade or pass_with_reason."
    )
    pm_pass_reason = {}
    pass_handler = make_h_pass(debate_id, bull_case, engine_snapshot)

    def capture_pm_pass(inp: dict) -> str:
        pm_pass_reason["reason"] = str(inp.get("reason", "")).strip() or "no reason given"
        return pass_handler(inp)

    pm_handlers = {**READ_HANDLERS,
                  "propose_trade": make_h_pm_propose(debate_id),
                  "pass_with_reason": capture_pm_pass,
                  "register_hypothesis": make_h_register_hypothesis("pm"),
                  "log_prediction": make_h_log_prediction("pm", debate_id)}
    _, pm_captured = _run_session(pm_id, env_id, vault_id, title=f"{debate_id}-pm",
                kickoff_text=pm_kickoff, handlers=pm_handlers, capture=set(),
                require_one_of={"propose_trade", "pass_with_reason"})
    pm_diag = pm_captured.get("_diagnostics", {})

    # Resolve the outcome from what was actually WRITTEN, not the model's
    # claimed intent — journal.json / shadow.json are the source of truth.
    journal_entries = [e for e in J._load() if e.get("debate_id") == debate_id]
    shadow_entries = [e for e in ShadowStore()._load() if e.get("debate_id") == debate_id]
    if journal_entries:
        pm_decision = {"decision": "propose", "journal_id": journal_entries[-1]["id"],
                      "mode": journal_entries[-1].get("mode"),
                      "status": journal_entries[-1].get("status")}
    elif pm_pass_reason:
        pm_decision = {"decision": "pass", "reason": pm_pass_reason["reason"]}
        if shadow_entries:
            pm_decision["shadow_id"] = shadow_entries[-1]["id"]
    elif pm_diag.get("errors"):
        # The session hit an MCP/API error (e.g. Robinhood auth) — nothing
        # written is a symptom of that outage, not the PM declining to act.
        # Keeping this apart from "no_decision" stops an infra outage from
        # looking like the desk being indecisive in its own regret stats.
        pm_decision = {"decision": "session_error", "errors": pm_diag["errors"],
                      "note": "session hit an error before any decision tool ran"}
    else:
        # PM ran cleanly (including after a nudge, if one fired) and still
        # never called propose_trade or pass_with_reason — a genuine
        # decision-forcing failure, distinct from an infra-caused "unclear".
        pm_decision = {"decision": "no_decision", "nudged": pm_diag.get("nudged", False),
                      "note": "PM ran without error but never called a decision tool"}

    debate = {
        "id": debate_id,
        "ticker": TICKER,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "engine_snapshot": engine_snapshot,
        "bull_case": bull_case,
        "bear_case": bear_case,
        "pm_decision": pm_decision,
    }
    journal_entry = journal_entries[-1] if journal_entries else None
    shadow_entry = shadow_entries[-1] if shadow_entries else None
    operator_report = _operator_report(debate, journal_entry, shadow_entry)
    debate["operator_report"] = operator_report["text"]
    debate["notification"] = operator_report["notification"]
    save_debate(debate)
    print("\n" + operator_report["text"])
    print("\nSTRUCTURED_NOTIFICATION " + json.dumps(operator_report["notification"], sort_keys=True))
    print(f"\n=== debate {debate_id} recorded: {pm_decision['decision']} ===")
    delivery = _notify_operator(operator_report["notification_title"],
                                operator_report["notification_body"],
                                operator_report["notification"])
    debate["notification_delivery"] = delivery
    save_debate(debate)
    return debate


# ------------------------------- add reviews --------------------------------
def _add_review_context(parent: dict, level: int, notional: float, quote: float) -> str:
    gained = (quote / float(parent["fill_price"]) - 1.0) * 100.0
    plan = parent.get("exit_plan") or {}
    return (
        f"ADD REVIEW (not a new trade) for {parent['symbol']}.\n"
        f"The desk owner's standing rule: when a position is more than one step in profit, "
        f"add ${notional:.0f} for each step (2% for most names, 6% for 3x ETFs). "
        f"This position has reached rung {level}: first filled at ${float(parent['fill_price']):.2f}, "
        f"now ${quote:.2f} ({gained:+.1f}%).\n"
        f"The proposed add is ${notional:.2f} of {parent['symbol']} as a fractional market buy.\n\n"
        f"Original thesis: {parent.get('thesis', '')}\n"
        f"Kill criteria: {parent.get('kill_criteria', '')}\n"
        f"Exit plan: stop {plan.get('stop')}, target {plan.get('target')}, time stop {plan.get('time_stop')}.\n"
        f"Opened {parent.get('executed_at') or parent.get('created_at')}.\n\n"
        "The question is only whether to ADD NOW. Weigh whether the original thesis is "
        "still intact and whether the evidence says the move has room to run or is "
        "exhausted. The PM may veto; a veto is final for this rung."
    )


def run_add_review(parent_id: str, level: int, notional: float, quote: float) -> dict:
    """Bull / Bear / PM review of one pyramid add. The PM's existing tools are
    reused with capture-only handlers: propose_trade = approve the add,
    pass_with_reason = veto it. Nothing is journaled or traded here; pyramid.py
    records the decision and places the order, so the only path to a real order
    stays the same risk-gated one."""
    parent = J.get(parent_id)
    if not parent:
        return {"decision": "error", "reason": f"unknown position {parent_id}"}
    debate_id = "add_" + uuid.uuid4().hex[:10]
    env_id = get_or_create_environment()
    vault_id = get_or_create_vault()
    ensure_robinhood_credential(vault_id)
    _warn_if_vault_token_stale()
    bull_id, bear_id, pm_id = deploy_bull(), deploy_bear(), deploy_pm()
    context = _add_review_context(parent, level, notional, quote)
    engine_snapshot = h_engine({})
    playbook_view = Playbook().context_view()
    print(f"\n=== add review {debate_id}: {TICKER} rung {level} ===")

    print("\n--- BULL ---")
    _, bull_cap = _run_session(
        bull_id, env_id, vault_id, title=f"{debate_id}-bull",
        kickoff_text=(f"{context}\n\nYour beliefs (weigh, don't just recite):\n{_read_beliefs('bull')}\n\n"
                      f"Latest engine read (context only; it may be stale or say no trade):\n{engine_snapshot}\n\n"
                      "Make the case FOR adding now, with a falsifiable claim. Gather what you need "
                      "with your tools, then call submit_case."),
        handlers={**READ_HANDLERS, "submit_case": lambda i: "Case recorded.",
                  "register_hypothesis": make_h_register_hypothesis("bull"),
                  "log_prediction": make_h_log_prediction("bull", debate_id)},
        capture={"submit_case"})
    bull_case = bull_cap.get("submit_case", {})

    print("\n--- BEAR ---")
    _, bear_cap = _run_session(
        bear_id, env_id, vault_id, title=f"{debate_id}-bear",
        kickoff_text=(f"{context}\n\nYour beliefs (weigh, don't just recite):\n{_read_beliefs('bear')}\n\n"
                      f"The Bull's case:\n{json.dumps(bull_case, indent=2)}\n\n"
                      "Argue AGAINST adding now (late entry, exhaustion, thesis drift, concentration), "
                      "then call submit_case with your stance."),
        handlers={**READ_HANDLERS, "submit_case": lambda i: "Case recorded.",
                  "register_hypothesis": make_h_register_hypothesis("bear"),
                  "log_prediction": make_h_log_prediction("bear", debate_id)},
        capture={"submit_case"})
    bear_case = bear_cap.get("submit_case", {})

    print("\n--- PM ---")
    outcome: dict = {}

    def approve(inp: dict) -> str:
        outcome["decision"] = "approve"
        outcome["reason"] = (str(inp.get("thesis", "")).strip() or "approved")[:600]
        return ("Add approved. The desk sizes and places it under its own rule and risk "
                "checks; you do not need to set quantity or prices.")

    def veto(inp: dict) -> str:
        outcome["decision"] = "veto"
        outcome["reason"] = (str(inp.get("reason", "")).strip() or "no reason given")[:600]
        return "Veto recorded for this rung."

    _, pm_cap = _run_session(
        pm_id, env_id, vault_id, title=f"{debate_id}-pm",
        kickoff_text=(f"{context}\n\nYour beliefs (weigh, don't just recite):\n{_read_beliefs('pm')}\n\n"
                      f"Bull case:\n{json.dumps(bull_case, indent=2)}\n\n"
                      f"Bear case:\n{json.dumps(bear_case, indent=2)}\n\n"
                      "Decide now. Call propose_trade to APPROVE the add (fill thesis, kill_criteria "
                      "and exit_plan as you normally would; quantity is ignored and the desk sizes it), "
                      "or pass_with_reason to VETO it."),
        handlers={**READ_HANDLERS, "propose_trade": approve, "pass_with_reason": veto,
                  "register_hypothesis": make_h_register_hypothesis("pm"),
                  "log_prediction": make_h_log_prediction("pm", debate_id)},
        capture=set(), require_one_of={"propose_trade", "pass_with_reason"})
    if "decision" not in outcome:
        errs = (pm_cap.get("_diagnostics") or {}).get("errors")
        outcome = {"decision": "error",
                   "reason": f"PM made no decision ({errs or 'no decision tool was called'})"}
    outcome.update(debate_id=debate_id, bull=str(bull_case)[:800], bear=str(bear_case)[:800])
    return outcome


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "--add-review":
        result = run_add_review(args[1], int(args[2]), float(args[3]), float(args[4]))
        print("ADD_REVIEW_RESULT " + json.dumps(result))
        return
    if args and args[0] == "deploy":
        deploy_bull(); deploy_bear(); deploy_pm()
        print("[committee] deploy-only.")
        return
    run_once()


if __name__ == "__main__":
    main()
