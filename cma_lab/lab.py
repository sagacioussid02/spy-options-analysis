"""
cma_lab/lab.py — shared helpers for the Claude Managed Agents (CMA) learning lab.

The whole point of this file is to encode the ONE rule that matters in CMA:

    Environments and Agents are PERSISTENT, versioned resources.
    You create them ONCE and reuse them by ID. Only Sessions are per-run.


So instead of calling agents.create()/environments.create() every time a script
runs (which silently piles up orphaned resources), we store their IDs in
cma_lab/cma_state.json and reuse them. That JSON file is your "I already made
these" memory across runs.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import anthropic

from store import store

# --- where we remember the IDs of things we've already created -----------------
# Collection "cma_state" (cma_state.json locally, Postgres in the cloud).

# CMA is in beta; the SDK sets the beta header automatically on client.beta.*,
# so we just use a normal client.
_client: Optional[anthropic.Anthropic] = None


def _dotenv() -> dict:
    """Minimal .env reader (no dependency). Parses cma_lab/.env into a dict."""
    env_file = Path(__file__).parent / ".env"
    out: dict = {}
    if not env_file.exists():
        return out
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        out[key.strip()] = val.strip().strip('"').strip("'")
    return out


# Robinhood tokens ROTATE on refresh. A cloud run has no persistent .env, so
# the current pair lives in the store's "secrets" collection (Postgres only —
# with the JSON backend it stays in .env exactly as before) and is consulted
# first, so local and cloud runs share one token lineage.
_SECRET_KEYS = {"ROBINHOOD_ACCESS_TOKEN", "ROBINHOOD_REFRESH_TOKEN",
                "ROBINHOOD_TOKEN_EXPIRES_AT", "ROBINHOOD_CLIENT_ID"}


def _secrets_store_active() -> bool:
    # Any Postgres-backed store counts, not just a direct connection — a
    # Claude Code cloud routine reaches Neon over HttpProxyStore (STORE_
    # PROXY_URL; the sandbox can't open a raw Postgres TCP connection), and
    # that one was missing here. The effect was silent, not an error: this
    # returning False just makes lab_env() skip straight to OS env/.env,
    # both of which are legitimately empty in the cloud, so the Robinhood
    # tokens — already sitting fresh in the secrets collection — were never
    # read, and every direct mcp_call_tool (sweep.py, execution.py) got a
    # real 401 from Robinhood instead of a useful token.
    return type(store()).__name__ in ("PostgresStore", "HttpProxyStore")


def lab_env(key: str, default: Optional[str] = None) -> Optional[str]:
    """Read a value from the secrets store (Postgres only), then the OS
    environment, then cma_lab/.env.

    OS env before .env: a real environment variable represents a deliberate
    per-invocation override (e.g. `TICKER=JPM python committee.py`, which
    run_basket.sh relies on to run one subprocess per basket ticker) and
    must win over the file's default — a .env value is a local fallback,
    not a pin. (This was the reverse order until the basket runner exposed
    it: every subprocess was silently reading .env's TICKER regardless of
    what the shell exported.)"""
    import os
    if key in _SECRET_KEYS and _secrets_store_active():
        v = (store().load("secrets", {}) or {}).get(key.lower())
        if v:
            return v
    return os.environ.get(key) or _dotenv().get(key) or default


def _save_secret(key: str, value: str) -> None:
    """Persist a rotated token: to the store when Postgres is active, and to
    .env when that file exists (local)."""
    if _secrets_store_active():
        secrets = store().load("secrets", {}) or {}
        secrets[key.lower()] = value
        store().save("secrets", secrets)
    if (Path(__file__).parent / ".env").exists():
        _update_env_value(key, value)


def seed_secrets_from_env() -> list[str]:
    """One-time: copy the Robinhood token fields from .env into the store so
    a cloud run can start from them. Returns the keys copied."""
    if not _secrets_store_active():
        return []
    secrets = store().load("secrets", {}) or {}
    copied = []
    for key in sorted(_SECRET_KEYS):
        v = _dotenv().get(key)
        if v:
            secrets[key.lower()] = v
            copied.append(key)
    store().save("secrets", secrets)
    return copied


# The active ticker for THIS process invocation. Set TICKER=<SYM> in
# cma_lab/.env (or export it) to trade/analyze something other than SPY.
# Every agent kickoff message and decision_view.py read this same value, so
# the engine and cma_lab never disagree about which ticker is active this run.
TICKER = lab_env("TICKER", "SPY")

# The full basket risk_gate's symbol_whitelist allows, across however many
# separate per-ticker process invocations a basket run loops through (see
# run_basket.sh). Comma-separated, e.g. TICKER_BASKET=AAPL,JPM,XOM. Defaults
# to just [TICKER] — an unset TICKER_BASKET changes nothing for a
# single-ticker setup.
TICKER_BASKET = [t.strip().upper() for t in
                 lab_env("TICKER_BASKET", TICKER).split(",") if t.strip()]


def _update_env_value(key: str, value: str) -> None:
    env_file = Path(__file__).parent / ".env"
    lines = env_file.read_text().splitlines() if env_file.exists() else []
    out, seen = [], False
    for line in lines:
        if line.strip().startswith(key + "="):
            out.append(f"{key}={value}"); seen = True
        else:
            out.append(line)
    if not seen:
        out.append(f"{key}={value}")
    env_file.write_text("\n".join(out) + "\n")


# Single-writer token refresh. Robinhood refresh tokens are single use: when
# two processes refresh from the same token, the loser's request is rejected
# and the whole lineage can be revoked, which 401s every process until a human
# re-auths. So exactly ONE host refreshes: the one with
# ROBINHOOD_REFRESH_OWNER=1. Since 2026-12-15 that is the cloud desk-briefing
# task; do not set the flag on the Mac, or there are two writers. Every other
# process (including everything on the Mac) only re-reads the shared token.
# On the owner host, a file lock serializes processes on that host.
_REFRESH_LOCK = Path(__file__).parent / ".robinhood_refresh.lock"
_reauth_alert_sent = False


class RobinhoodReauthRequired(RuntimeError):
    """The Robinhood token is rejected and this process may not refresh it."""


def is_refresh_owner() -> bool:
    return (lab_env("ROBINHOOD_REFRESH_OWNER") or "").strip().lower() in ("1", "true", "yes")


def refresh_robinhood_token(stale_token: Optional[str] = None) -> Optional[str]:
    """Refresh the Robinhood access token, but only on the owner host.

    stale_token is the access token that just got a 401. If another process
    has replaced it by the time this one holds the lock, that newer token is
    returned and the refresh token is left alone. Returns the usable access
    token, or None when this host isn't the owner or the refresh failed."""
    if not is_refresh_owner():
        print("[refresh] skipped: this host is not the Robinhood token owner "
              "(ROBINHOOD_REFRESH_OWNER is not set)")
        return None
    import fcntl
    with open(_REFRESH_LOCK, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            if stale_token is not None:
                current = lab_env("ROBINHOOD_ACCESS_TOKEN")
                if current and current != stale_token:
                    print("[refresh] another process already refreshed; using its token")
                    return current
            return _refresh_robinhood_token_locked()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _alert_reauth_needed() -> None:
    """One high-priority push per process: the token is dead and only a human
    re-auth (chunk3_get_robinhood_token.py) can fix it."""
    global _reauth_alert_sent
    if _reauth_alert_sent:
        return
    _reauth_alert_sent = True
    try:
        from notifications import send_ntfy_text
        send_ntfy_text("Robinhood re-auth needed",
                       "Broker token rejected and could not be refreshed. "
                       "Run chunk3_get_robinhood_token.py on the Mac.",
                       priority="high")
    except Exception as e:  # noqa: BLE001 — alerting must never break the caller
        print(f"[refresh] re-auth alert failed: {e}")


def _refresh_robinhood_token_locked() -> Optional[str]:
    """Use the stored refresh_token to mint a fresh access token (public client,
    no secret) and persist it. Call only through refresh_robinhood_token, which
    holds the owner check and the lock."""
    import json as _json
    import urllib.parse
    import urllib.request

    refresh = lab_env("ROBINHOOD_REFRESH_TOKEN")
    client_id = lab_env("ROBINHOOD_CLIENT_ID")
    if not (refresh and client_id):
        return None
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "client_id": client_id,
        "resource": ROBINHOOD_MCP_URL,
    }).encode()
    req = urllib.request.Request(
        ROBINHOOD_TOKEN_ENDPOINT, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=ROBINHOOD_REFRESH_TIMEOUT_S) as r:
            tok = _json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        print(f"[refresh] failed: {e}")
        return None
    access = tok.get("access_token")
    if not access:
        return None
    _save_secret("ROBINHOOD_ACCESS_TOKEN", access)
    if tok.get("refresh_token"):
        _save_secret("ROBINHOOD_REFRESH_TOKEN", tok["refresh_token"])
    if tok.get("expires_in"):
        from datetime import datetime, timedelta, timezone
        exp = datetime.now(timezone.utc) + timedelta(seconds=int(tok["expires_in"]))
        _save_secret("ROBINHOOD_TOKEN_EXPIRES_AT", exp.isoformat())
    print("[refresh] Robinhood token refreshed")
    # The vault holds an access token only (see ensure_robinhood_credential), so
    # push the new one. The cloud sandbox is not allowed to write vault
    # credentials (403 "not allowed from this sandbox"); there the Mac's
    # sync_vault.py, run daily by the reflection job, keeps the vault current.
    try:
        ensure_robinhood_credential(get_or_create_vault(), force=True)
    except BaseException as e:  # noqa: BLE001 — SystemExit too; never break the caller
        print(f"[refresh] vault sync {'skipped' if is_sandbox_denied(e) else 'failed'}: "
              f"{describe_vault_error(e)}")
    return access


def is_sandbox_denied(exc) -> bool:
    """The vault API refuses credential writes made from inside a cloud sandbox."""
    return "not allowed from this sandbox" in str(exc)


def describe_vault_error(exc) -> str:
    if is_sandbox_denied(exc):
        return ("cloud sandbox cannot write vault credentials (403); the Mac's "
                "sync_vault.py keeps the vault token current")
    return str(exc)


def recreate_robinhood_credential(vault_id: str) -> None:
    """Replace the vault's Robinhood credential with one that has no refresh
    config. An update cannot remove the immutable refresh block, so the only way
    to clear it is delete + create. The new credential holds the host's current
    access token; the create is retried once because, between the two calls, the
    committee's agents have no Robinhood access."""
    c = client().beta.vaults.credentials
    for cred in list(c.list(vault_id)):
        if getattr(getattr(cred, "auth", None), "mcp_server_url", None) == ROBINHOOD_MCP_URL:
            c.delete(cred.id, vault_id=vault_id)
            print(f"[vault] deleted credential {cred.id}")
    state = load_state()
    state.pop("robinhood_credential_id", None)
    save_state(state)
    try:
        ensure_robinhood_credential(vault_id)
    except BaseException as e:  # noqa: BLE001
        print(f"[vault] create failed ({describe_vault_error(e)}); retrying once")
        ensure_robinhood_credential(vault_id)


def vault_token_status() -> Optional[dict]:
    """Read-only view of the Robinhood credential in the vault: when its access
    token expires and whether it (wrongly) carries a refresh config. None when
    it cannot be read. Never raises."""
    try:
        vid = load_state().get("vault_id")
        if not vid:
            return None
        for cred in client().beta.vaults.credentials.list(vid):
            auth = getattr(cred, "auth", None)
            if getattr(auth, "mcp_server_url", None) == ROBINHOOD_MCP_URL:
                return {"expires_at": getattr(auth, "expires_at", None),
                        "has_refresh": bool(getattr(auth, "refresh", None))}
    except BaseException as e:  # noqa: BLE001
        print(f"[vault] status unreadable: {describe_vault_error(e)}")
    return None


def client() -> anthropic.Anthropic:
    """
    One shared Anthropic client.

    Credential precedence: cma_lab/.env's ANTHROPIC_API_KEY, then the OS env
    ANTHROPIC_API_KEY, then CMA_ANTHROPIC_API_KEY (.env or OS env) as a
    fallback name. The fallback exists because Claude Code cloud routine
    environments appear to reserve ANTHROPIC_API_KEY for the session's own
    model auth — a user-set value under that exact name doesn't reach the
    process env there (confirmed: DATABASE_URL/ROBINHOOD_ACCOUNT_NUMBER/
    TICKER all propagate fine as plain env vars, only this name doesn't) —
    so a routine's environment should set CMA_ANTHROPIC_API_KEY instead.
    """
    global _client
    if _client is None:
        key = lab_env("ANTHROPIC_API_KEY") or lab_env("CMA_ANTHROPIC_API_KEY")
        _client = anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()
    return _client


def load_state() -> dict:
    return store().load("cma_state", {}) or {}


def save_state(state: dict) -> None:
    store().save("cma_state", state)


def get_or_create_environment(
    name: str = "spy-cma-lab",
    state_key: str = "environment_id",
) -> str:
    """
    Return an environment_id, creating the environment only the first time.

    An environment is just a template for the sandbox container your agent's
    tools run in. 'cloud' = Anthropic hosts it; 'unrestricted' networking = the
    container has full outbound internet (we'll tighten this later for safety).
    """
    state = load_state()
    env_id = state.get(state_key)

    if env_id:
        # Confirm it still exists; if it was deleted out from under us, recreate.
        try:
            client().beta.environments.retrieve(env_id)
            return env_id
        except anthropic.NotFoundError:
            pass

    env = client().beta.environments.create(
        name=name,
        config={"type": "cloud", "networking": {"type": "unrestricted"}},
    )
    state[state_key] = env.id
    save_state(state)
    print(f"[lab] created environment {env.id}")
    return env.id


def console_url(session_id: str, workspace: str = "default") -> str:
    """A clickable link to watch the session live in the Anthropic Console."""
    return f"https://platform.claude.com/workspaces/{workspace}/sessions/{session_id}"


# USD per 1M tokens: (input, output). Cache reads ~0.1x input, writes ~1.25x.
MODEL_PRICES = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-opus-4-8": (5.0, 25.0),
}


def report_cost(session_id: str, model: str = "claude-haiku-4-5", label: str = "") -> float:
    """Print this session's token usage and an estimated USD cost, and persist
    a row to the "usage_log" collection so it can be reviewed later instead
    of only ever appearing in a scrollback log. Returns the estimate. Reads
    usage off the session object after it goes idle."""
    try:
        s = client().beta.sessions.retrieve(session_id)
        usage = getattr(s, "usage", None)
        u = usage.to_dict() if hasattr(usage, "to_dict") else (dict(usage) if usage else {})
        stats = getattr(s, "stats", None)
        stats_d = stats.to_dict() if hasattr(stats, "to_dict") else (dict(stats) if stats else {})
    except Exception as e:  # noqa: BLE001
        print(f"[cost] could not fetch usage: {e}")
        return 0.0

    fresh_in = u.get("input_tokens") or 0
    out = u.get("output_tokens") or 0
    cache_read = u.get("cache_read_input_tokens") or 0
    cache_write = u.get("cache_creation_input_tokens") or 0
    in_rate, out_rate = MODEL_PRICES.get(model, (1.0, 5.0))

    cost = (
        fresh_in / 1e6 * in_rate
        + cache_read / 1e6 * in_rate * 0.1
        + cache_write / 1e6 * in_rate * 1.25
        + out / 1e6 * out_rate
    )
    print(f"[cost] {model}: input {fresh_in} fresh + {cache_read} cached + "
          f"{cache_write} written, output {out}")
    print(f"[cost] estimated this run: ${cost:.4f}")

    try:
        from datetime import datetime, timezone
        log = store().load("usage_log", []) or []
        log.append({
            "at": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "model": model,
            "label": label,
            "fresh_in": fresh_in,
            "cache_read": cache_read,
            "cache_write": cache_write,
            "output": out,
            "cost": round(cost, 6),
            "active_seconds": stats_d.get("active_seconds"),
        })
        store().save("usage_log", log)
    except Exception as e:  # noqa: BLE001
        print(f"[cost] could not persist usage_log row: {e}")

    return cost


# ============================== Robinhood / vaults ============================
# Values discovered from Robinhood's published OAuth metadata:
#   https://agent.robinhood.com/.well-known/oauth-authorization-server
ROBINHOOD_MCP_URL = "https://agent.robinhood.com/mcp/trading"
ROBINHOOD_TOKEN_ENDPOINT = "https://api.robinhood.com/oauth2/token/"
ROBINHOOD_SCOPE = "internal"
ROBINHOOD_REFRESH_TIMEOUT_S = 20


def get_or_create_vault(
    display_name: str = "spy-robinhood-vault",
    state_key: str = "vault_id",
) -> str:
    """
    A vault holds MCP credentials that Anthropic manages + auto-refreshes.

    Crucial security property: the credential NEVER enters the agent's container.
    CMA injects it by proxy *after* a tool call leaves the sandbox, so even a
    prompt-injected agent cannot read or exfiltrate your Robinhood token.
    """
    state = load_state()
    vid = state.get(state_key)
    if vid:
        try:
            client().beta.vaults.retrieve(vid)
            return vid
        except anthropic.NotFoundError:
            pass
    vault = client().beta.vaults.create(display_name=display_name)
    state[state_key] = vault.id
    save_state(state)
    print(f"[lab] created vault {vault.id}")
    return vault.id


def ensure_robinhood_credential(vault_id: str, force: bool = False) -> None:
    """
    Store the Robinhood OAuth tokens (captured by chunk3_get_robinhood_token.py
    into cma_lab/.env) as an mcp_oauth credential inside the vault. Idempotent:
    only created once unless force=True.

    force=True does NOT delete-and-recreate — the vault API rejects a second
    create() for the same mcp_server_url with 409 Conflict ("A credential
    already exists for this MCP server URL"). Instead it UPDATES the existing
    credential in place: by the id in local state if we have it, else by
    searching the vault for the credential whose mcp_server_url matches (self-
    healing if local state's id is stale/missing — e.g. after a Postgres/JSON
    state split, or a credential created outside this flow).

    The `refresh` block is what lets CMA keep the session alive indefinitely —
    it posts the refresh_token to Robinhood's token endpoint when the access
    token nears expiry. token_endpoint_auth is {"type": "none"} because
    Robinhood registers public OAuth clients (no client secret).
    """
    state = load_state()
    if state.get("robinhood_credential_id") and not force:
        return

    access = lab_env("ROBINHOOD_ACCESS_TOKEN")
    refresh = lab_env("ROBINHOOD_REFRESH_TOKEN")
    client_id = lab_env("ROBINHOOD_CLIENT_ID")
    expires_at = lab_env("ROBINHOOD_TOKEN_EXPIRES_AT")

    if not (access and client_id):
        raise SystemExit(
            "Missing Robinhood tokens in cma_lab/.env.\n"
            "Run:  .venv/bin/python cma_lab/chunk3_get_robinhood_token.py  first."
        )

    # create() payload: full shape, including the immutable fields
    # (mcp_server_url, refresh.client_id/token_endpoint/resource/
    # token_endpoint_auth) that only exist at creation time.
    create_auth: dict = {
        "type": "mcp_oauth",
        "mcp_server_url": ROBINHOOD_MCP_URL,
        "access_token": access,
    }
    if expires_at:
        create_auth["expires_at"] = expires_at
    # No "refresh" block on create: see the note on update_auth below.

    # update() payload: the API rejects mcp_server_url (immutable) and
    # refresh.client_id/token_endpoint/resource/token_endpoint_auth (also
    # immutable — token_endpoint_auth there is only for rotating a client
    # SECRET, which Robinhood's public/no-secret client never had). Only
    # access_token/expires_at/refresh_token/scope are actually updatable.
    update_auth: dict = {"type": "mcp_oauth", "access_token": access}
    if expires_at:
        update_auth["expires_at"] = expires_at
    # The vault must NOT hold a refresh token. Robinhood refresh tokens rotate
    # (single use), so a vault that refreshes on its own kills the host's copy
    # and vice versa. The host is the only refresher (refresh_robinhood_token)
    # and pushes each fresh access token here; refresh=None clears any
    # refresh config left on an existing credential.
    update_auth["refresh"] = None

    existing_id = state.get("robinhood_credential_id")
    if force and existing_id:
        cred = client().beta.vaults.credentials.update(existing_id, vault_id=vault_id, auth=update_auth)
        state["robinhood_credential_id"] = cred.id
        save_state(state)
        print(f"[lab] rotated Robinhood credential {cred.id} in vault {vault_id}")
        return

    try:
        cred = client().beta.vaults.credentials.create(
            vault_id, auth=create_auth, display_name="Robinhood Trading MCP"
        )
    except anthropic.ConflictError:
        # A credential for this mcp_server_url already exists server-side but
        # local state didn't have its id (or force skipped straight to
        # create because existing_id was empty) — find it and update instead
        # of leaving the stale/unauthenticated one in place.
        found = None
        page = client().beta.vaults.credentials.list(vault_id)
        for c in page:
            if getattr(getattr(c, "auth", None), "mcp_server_url", None) == ROBINHOOD_MCP_URL:
                found = c
                break
        if not found:
            raise
        cred = client().beta.vaults.credentials.update(found.id, vault_id=vault_id, auth=update_auth)
        print(f"[lab] found existing Robinhood credential {cred.id} via list(), rotated it")

    state["robinhood_credential_id"] = cred.id
    save_state(state)
    print(f"[lab] stored Robinhood credential {cred.id} in vault {vault_id}")


# ====================== deterministic MCP tool calls =========================
# These let YOUR code call Robinhood tools directly (host-side), with no LLM in
# the loop — used for executing an order the human already approved.
async def _mcp_call(name: str, arguments: dict) -> str:
    import importlib
    ClientSession = importlib.import_module("mcp").ClientSession
    streamablehttp_client = importlib.import_module(
        "mcp.client.streamable_http").streamablehttp_client

    token = lab_env("ROBINHOOD_ACCESS_TOKEN")
    headers = {"Authorization": f"Bearer {token}"}
    async with streamablehttp_client(ROBINHOOD_MCP_URL, headers=headers) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            result = await session.call_tool(name, arguments)
            parts = []
            for block in getattr(result, "content", []) or []:
                text = getattr(block, "text", None)
                if text:
                    parts.append(text)
            return "\n".join(parts)


def _is_auth_error(exc) -> bool:
    """Detect a 401 even when wrapped in an anyio ExceptionGroup / chained."""
    s = str(exc)
    if "401" in s or "Unauthorized" in s:
        return True
    for sub in (getattr(exc, "exceptions", None) or []):
        if _is_auth_error(sub):
            return True
    for chained in (getattr(exc, "__cause__", None), getattr(exc, "__context__", None)):
        if chained is not None and _is_auth_error(chained):
            return True
    return False


def _run_mcp_call(name: str, arguments: dict) -> str:
    """Run _mcp_call to completion, whether or not this thread already has a
    running event loop. FastMCP calls sync tools on its loop thread, where
    asyncio.run() raises, so there the call gets a thread of its own."""
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_mcp_call(name, arguments))
    import contextvars
    from concurrent.futures import ThreadPoolExecutor
    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(
            ctx.run, lambda: asyncio.run(_mcp_call(name, arguments))).result()


def mcp_call_tool(name: str, arguments: dict) -> str:
    """Synchronous Robinhood MCP tool call. Returns the tool's text output.

    On a 401: if the shared token changed since this call started, another
    process refreshed it, so retry with it. Otherwise ask the owner-only
    refresh for a new one. If neither works, alert once and raise
    RobinhoodReauthRequired instead of looping on 401s."""
    used = lab_env("ROBINHOOD_ACCESS_TOKEN")
    try:
        return _run_mcp_call(name, arguments)
    except BaseException as e:  # noqa: BLE001  (ExceptionGroup is BaseException)
        if not _is_auth_error(e):
            raise
        current = lab_env("ROBINHOOD_ACCESS_TOKEN")
        if (current and current != used) or refresh_robinhood_token(stale_token=used):
            return _run_mcp_call(name, arguments)
        _alert_reauth_needed()
        raise RobinhoodReauthRequired(
            f"Robinhood rejected the token for {name} and this process cannot "
            "refresh it. Re-auth with chunk3_get_robinhood_token.py on the "
            "owner host (ROBINHOOD_REFRESH_OWNER=1).") from e


def account_standing(account: Optional[str] = None) -> dict:
    """Live account standing from Robinhood get_portfolio. buying_power is the
    authoritative spendable figure — what the user can actually afford."""
    import json as _json
    account = account or lab_env("ROBINHOOD_ACCOUNT_NUMBER")
    data = _json.loads(mcp_call_tool("get_portfolio", {"account_number": account})).get("data", {})
    bp = data.get("buying_power", {}) or {}
    return {
        "buying_power": float(bp.get("buying_power") or data.get("cash") or 0),
        "cash": float(data.get("cash") or 0),
        "total_value": float(data.get("total_value") or 0),
        "equity_value": float(data.get("equity_value") or 0),
        "currency": data.get("currency", "USD"),
    }


# ============================== session driver ===============================
def drive_session_with_approval(
    session_id: str,
    *,
    kickoff_text: str,
    approve_fn,
    verbose: bool = True,
) -> None:
    """
    Reusable version of the chunk-2 loop. Streams a session, sends the kickoff
    message, and whenever a tool under an `always_ask` policy wants to run,
    calls approve_fn(name, tool_input) -> (allow: bool, deny_message: str|None)
    and replies with user.tool_confirmation.

    Handles BOTH built-in tools (agent.tool_use) and MCP tools
    (agent.mcp_tool_use) — that's why chunk 3 (MCP) can reuse it unchanged.
    """
    c = client()
    pending: list = []

    with c.beta.sessions.events.stream(session_id=session_id) as stream:
        c.beta.sessions.events.send(
            session_id=session_id,
            events=[{"type": "user.message",
                     "content": [{"type": "text", "text": kickoff_text}]}],
        )
        for event in stream:
            if verbose:
                print(f"  <event> {event.type}")

            if event.type in ("agent.tool_use", "agent.mcp_tool_use"):
                if getattr(event, "evaluated_permission", None) == "ask":
                    pending.append(event)
                elif verbose:
                    print(f"    [auto-ran] {getattr(event, 'name', '?')} "
                          f"{getattr(event, 'input', {})}")

            elif event.type in ("agent.tool_result", "agent.mcp_tool_result"):
                if verbose:
                    print(f"    [result] {str(getattr(event, 'content', ''))[:400]}")

            elif event.type == "agent.message":
                for block in event.content:
                    if block.type == "text":
                        print(f"    agent: {block.text}")

            elif event.type == "session.error":
                error = getattr(event, "error", event)
                message = str(error)
                print(f"    [SESSION ERROR] {message}")
                if ("mcp_authentication_failed_error" in message.lower()
                        or "credential has been invalidated" in message.lower()):
                    raise RuntimeError(
                        "Robinhood MCP authentication failed. Reauthorize with "
                        ".venv/bin/python cma_lab/chunk3_get_robinhood_token.py"
                    ) from None

            elif event.type == "session.status_terminated":
                break

            elif event.type == "session.status_idle":
                stop_type = getattr(getattr(event, "stop_reason", None), "type", None)
                if verbose:
                    print(f"    [idle: stop_reason={stop_type}]")
                if stop_type == "requires_action":
                    confs = []
                    for tu in pending:
                        allow, deny_msg = approve_fn(
                            getattr(tu, "name", "<tool>"),
                            getattr(tu, "input", {}),
                        )
                        conf = {
                            "type": "user.tool_confirmation",
                            "tool_use_id": tu.id,
                            "result": "allow" if allow else "deny",
                        }
                        if not allow and deny_msg:
                            conf["deny_message"] = deny_msg
                        confs.append(conf)
                    pending.clear()
                    # CMA can re-emit a requires_action idle for tools we already
                    # answered (a transient race). Only send if we actually have
                    # new confirmations — an empty events list is a 400.
                    if confs:
                        c.beta.sessions.events.send(session_id=session_id, events=confs)
                    continue
                break
