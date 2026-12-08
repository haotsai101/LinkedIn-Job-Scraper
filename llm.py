"""llm.py — Claude Agent SDK helpers (ticket T14).

Subscription auth only: the Agent SDK talks to Claude through the machine's
``claude`` CLI login. There is **no** ``ANTHROPIC_API_KEY`` and no
OpenAI-compatible endpoint for this path (see
``config.get_llm_config("guided_apply")`` — ``api_key`` / ``base_url`` are
``None`` by design).

Entry points:

* :func:`query_json` — a **fresh, fully isolated session per call**, built on the
  Agent SDK's one-shot ``query()`` function. Structured (JSON-schema) output.
  Used by ``apply_jobs.JobAgent`` to classify each job posting independently.

* :func:`query` — the same fresh-session-per-call foundation, returning free
  text. Used by the T14b offsite/EasyApply browser agent (``linkedin_apply``):
  every one of those call sites
  builds a fully self-contained prompt (profile + job context + progress recap
  + page snapshot + rules, re-sent each call), so there is nothing for a shared
  conversation to add — only redundant history, latency, and subscription
  usage burn.

There is deliberately no persistent ``ClaudeSDKClient`` wrapper: every call site
is self-contained, and per-``session_id`` isolation on one client is not an
option (see the #560 note below).

The ``claude_agent_sdk`` package is imported **lazily** inside each entry point
so that ``import llm`` (hence ``import apply_jobs``) succeeds where the SDK is
absent — ``apply_jobs.py --stats``, the test suite, etc. A call actually
attempted without the package raises :class:`ClaudeAgentSDKError`.

Structured output
-----------------
``ClaudeAgentOptions(output_format={"type": "json_schema", "schema": ...})`` →
``ResultMessage.structured_output``. If that field is absent / not a dict, the
reply text is parsed with ``json.loads`` then ``common.extract_json_object``
salvage; a non-JSON reply raises :class:`ClaudeAgentSDKError`.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

from common import extract_json_object, write_llm_log

_SDK_MISSING_HINT = (
    "claude-agent-sdk is not installed / importable. Install it "
    "(`pip install claude-agent-sdk`) and run `claude` once to authenticate — "
    "this path uses subscription auth, not an API key."
)

# NOTE (issue #560, https://github.com/anthropics/claude-agent-sdk-python/issues/560,
# OPEN as of v0.2.x): with a persistent ClaudeSDKClient, passing a fresh
# session_id per query() call does NOT isolate context — earlier prompts stay
# visible to later calls. Anything that needs per-item isolation (the job
# classifier) must use the one-shot query() function, which starts a brand-new
# session each call. See query_json below.

_JSON_INSTRUCTION = (
    "\n\nReturn ONLY a single JSON object matching this schema, with no "
    "surrounding prose or code fence:\n"
)

# Turn budget for the one-shot classifier call. Structured output empirically
# costs a turn on top of the reasoning turn; max_turns=1 hard-failed ~15-40% of
# real classifications with "Reached maximum number of turns" (verified
# 2026-09-01). 3 gives headroom — extra turns are only consumed if the model
# uses them, and no tool can run regardless (allowed_tools=[] + no
# setting_sources → no allow-rule exists to pre-approve one). Bump if
# error_max_turns recurs during QA.
_CLASSIFIER_MAX_TURNS = 3


class ClaudeAgentSDKError(RuntimeError):
    """Any failure originating from the Claude Agent SDK: a missing package, a
    transport/protocol error, or an error result message. Callers catch this
    single type instead of the SDK's internal exception hierarchy."""


# ── shared message-stream handling ───────────────────────────────────────────

async def _consume(message_iter: Any) -> tuple[str, Any, str | None]:
    """Drain an Agent SDK message stream.

    Returns ``(text, structured_dict_or_None, error_detail_or_None)``.
    """
    text_parts: list[str] = []
    result_text: str | None = None
    structured: Any = None
    err: str | None = None

    async for msg in message_iter:
        name = type(msg).__name__
        if name == "AssistantMessage":
            for block in getattr(msg, "content", None) or []:
                if type(block).__name__ == "TextBlock":
                    text_parts.append(getattr(block, "text", "") or "")
        elif name == "ResultMessage":
            result_text = getattr(msg, "result", None)
            # Native structured output has moved names across SDK versions.
            for attr in ("structured_output", "structured_result", "output"):
                val = getattr(msg, attr, None)
                if isinstance(val, dict):
                    structured = val
                    break
            else:
                meta = getattr(msg, "metadata", None) or {}
                if isinstance(meta, dict) and isinstance(
                    meta.get("structuredOutput"), dict
                ):
                    structured = meta["structuredOutput"]
            if (bool(getattr(msg, "is_error", False))
                    or str(getattr(msg, "subtype", "") or "").startswith("error")):
                detail = (getattr(msg, "errors", None)
                          or getattr(msg, "api_error_status", None))
                err = " ".join(
                    str(p) for p in (result_text, detail) if p
                ).strip() or "unknown Agent SDK error"

    text = (result_text if result_text is not None else "".join(text_parts)).strip()
    return text, structured, err


def _parse_json_object(text: str) -> dict:
    """``json.loads`` with a first→last-brace salvage fallback."""
    for candidate in (text, extract_json_object(text)):
        try:
            parsed = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    raise ClaudeAgentSDKError(
        f"Agent SDK returned output that is not a JSON object: {text[:200]!r}"
    )


def _import_sdk() -> Any:
    try:
        import claude_agent_sdk as sdk
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise ClaudeAgentSDKError(_SDK_MISSING_HINT) from exc
    return sdk


# ── one-shot isolated call (the classifier) ──────────────────────────────────

async def query_json(
    prompt: str,
    schema: dict,
    *,
    model: str,
    system: str | None = None,
    log_type: str = "classifier",
    log_calls: bool = False,
) -> dict:
    """One structured Agent SDK call in a **fresh, isolated session**.

    Built on the module-level ``query()`` function rather than
    ``ClaudeSDKClient``: every call starts a brand-new ``claude`` session, so no
    prompt from a previous call is visible to this one. That is a hard
    requirement for the job classifier — each posting must be judged on its own.

    Do **not** "optimize" this onto a persistent ``ClaudeSDKClient``. A fresh
    ``session_id`` on one persistent client does not isolate context (issue #560:
    https://github.com/anthropics/claude-agent-sdk-python/issues/560). The
    per-call subprocess spawn (~300 ms) is negligible next to the model
    round-trip, and the classifier already runs sequentially with a 1 s sleep
    between jobs.
    """
    sdk = _import_sdk()
    full_prompt = prompt + _JSON_INSTRUCTION + json.dumps(schema)

    t0 = time.monotonic()
    try:
        options = sdk.ClaudeAgentOptions(
            model=model,
            system_prompt=system,
            allowed_tools=[],
            max_turns=_CLASSIFIER_MAX_TURNS,  # see the constant's rationale
            setting_sources=[],
            # "dontAsk": deny anything not in an allow rule without prompting.
            # NOT "bypassPermissions" — the classifier ingests attacker-
            # controlled job text. With allowed_tools=[] and no setting_sources,
            # no allow-rule exists to pre-approve any tool, so no tool can run
            # regardless of the turn budget.
            permission_mode="dontAsk",
            output_format={"type": "json_schema", "schema": schema},
        )
        text, structured, err = await _consume(
            sdk.query(prompt=full_prompt, options=options)
        )
    except ClaudeAgentSDKError:
        raise
    except TypeError as exc:
        # A kwarg the installed SDK doesn't accept — pin mismatch. Fail loudly
        # rather than silently dropping output_format and losing all structure.
        raise ClaudeAgentSDKError(
            f"ClaudeAgentOptions rejected a kwarg ({exc}); check the "
            f"claude-agent-sdk version pin in pyproject.toml"
        ) from exc
    except Exception as exc:
        raise ClaudeAgentSDKError(f"Agent SDK query failed: {exc}") from exc
    duration_ms = int((time.monotonic() - t0) * 1000)

    if err is not None:
        raise ClaudeAgentSDKError(f"Agent SDK returned an error result: {err}")

    data = structured if isinstance(structured, dict) else _parse_json_object(text)

    if log_calls:
        write_llm_log({
            "ts": datetime.now(UTC).isoformat(),
            "type": log_type,
            "model": model,
            "duration_ms": duration_ms,
            "result": data,
        })
    return data


async def query(
    prompt: str,
    *,
    model: str,
    system: str | None = None,
    timeout: float | None = None,
    log_type: str = "agent",
    log_calls: bool = False,
) -> str:
    """One free-text Agent SDK call in a **fresh, isolated session**.

    Same one-shot ``query()`` foundation and lockdown as :func:`query_json`
    (``allowed_tools=[]``, ``permission_mode="dontAsk"``, ``setting_sources=[]``
    — no tool can run) but returns the assistant's plain text. For the T14b
    browser agent's call sites (``linkedin_apply._ask_llm`` /
    ``_ask_llm_action`` / ``_summarize_job`` / the EEO pickers): each builds a
    fully self-contained prompt, so a shared conversation would only add
    redundant history, latency, and subscription-usage burn.

    ``timeout`` (seconds), when set, bounds the whole call with
    ``asyncio.wait_for``; a slow call raises :class:`asyncio.TimeoutError`
    **unwrapped** so callers can distinguish it from an SDK error.
    """
    sdk = _import_sdk()

    t0 = time.monotonic()
    try:
        options = sdk.ClaudeAgentOptions(
            model=model,
            system_prompt=system,
            allowed_tools=[],
            setting_sources=[],
            # deny, never bypass — see query_json.
            permission_mode="dontAsk",
        )
        consume = _consume(sdk.query(prompt=prompt, options=options))
        if timeout is not None:
            text, _structured, err = await asyncio.wait_for(consume, timeout)
        else:
            text, _structured, err = await consume
    except ClaudeAgentSDKError:
        raise
    except (TimeoutError, asyncio.CancelledError):
        raise
    except TypeError as exc:
        raise ClaudeAgentSDKError(
            f"ClaudeAgentOptions rejected a kwarg ({exc}); check the "
            f"claude-agent-sdk version pin in pyproject.toml"
        ) from exc
    except Exception as exc:
        raise ClaudeAgentSDKError(f"Agent SDK query failed: {exc}") from exc
    duration_ms = int((time.monotonic() - t0) * 1000)

    if err is not None:
        raise ClaudeAgentSDKError(f"Agent SDK returned an error result: {err}")

    if log_calls:
        write_llm_log({
            "ts": datetime.now(UTC).isoformat(),
            "type": log_type,
            "model": model,
            "duration_ms": duration_ms,
            "result": text,
        })
    return text
