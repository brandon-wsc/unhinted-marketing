# pyright: reportUnusedFunction=false
"""Session service graph invoke: bundle scope, progress, provider-error salvage."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

from internal.llm import resolve
from internal.llm.resolve import llm_bundle_scope
from internal.llm.router import LlmProviderError
from internal.memory.database import open_session
from internal.session import graph, graph_state
from internal.session.events import session_event_bus
from internal.session.trace import turn_trace

if TYPE_CHECKING:
    from internal.memory.models import Session

logger = logging.getLogger(__name__)


def _extract_llm_provider_error(exc: BaseException) -> LlmProviderError | None:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, LlmProviderError):
            return cur
        cur = cur.__cause__ or cur.__context__
    return None


def _uses_cjk(text: str) -> bool:
    return any("\u4e00" <= c <= "\u9fff" for c in text)


def _turn_failure_reply(user_content: str) -> str:
    """User-facing copy when the graph dies for a non-LLM reason."""
    if _uses_cjk(user_content):
        return "呢輪處理失敗，請再試一次。"
    return "This turn failed. Please try again."


def _llm_failure_reply(user_content: str, err: LlmProviderError) -> str:
    extra = f" · {err.model}" if err.model else ""
    if _uses_cjk(user_content):
        return f"AI 服務暫時唔可用（{err.kind}{extra}）：{err.message}"
    return f"AI service unavailable ({err.kind}{extra}): {err.message}"


async def _state_after_provider_error(
    graph: Any,
    config: dict[str, Any],
    session_id: uuid.UUID,
    provider_error: LlmProviderError,
    user_content: str,
    message_dicts: list[dict[str, Any]],
) -> tuple[dict[str, Any], bool, str | None]:
    logger.warning(
        "LLM provider error during session turn (session=%s model=%s kind=%s): %s",
        session_id,
        provider_error.model,
        provider_error.kind,
        provider_error.message,
    )
    try:
        snapshot = await graph.aget_state(config)
        values = dict(snapshot.values or {})
        still_interrupted = bool(snapshot.next)
        parked_node = str(snapshot.next[0]) if snapshot.next else None
    except Exception:
        logger.exception("aget_state after LLM error failed (session=%s)", session_id)
        values = {}
        still_interrupted = False
        parked_node = None
    values["error"] = provider_error.message
    values["messages"] = [
        *(values.get("messages") or message_dicts),
        {"role": "assistant", "content": _llm_failure_reply(user_content, provider_error)},
    ]
    return values, still_interrupted, parked_node


async def _invoke_graph(
    session: Session,
    *,
    graph_input: dict[str, Any] | None,
    user_content: str,
    message_dicts: list[dict[str, Any]],
) -> tuple[
    dict[str, Any],
    bool,
    str | None,
    LlmProviderError | None,
    list[dict[str, Any]],
    int,
]:
    # Capture PKs before invoke — a failed node can expire the ORM row, and
    # lazy-loading session.id in except/finally then masks the original error.
    session_id = session.id
    user_id = session.user_id
    company_id = session.company_id
    session_graph = graph.get_session_graph()
    config = graph_state.session_config(session_id)
    provider_error: LlmProviderError | None = None
    values: dict[str, Any] = {}
    still_interrupted = False
    parked_node: str | None = None
    progress_events: list[dict[str, Any]] = []
    started = time.perf_counter()

    async with open_session() as bundle_db:
        bundle = await resolve.load_company_llm_bundle(bundle_db, company_id)
    with (
        llm_bundle_scope(bundle),
        turn_trace(
            session_id=session_id,
            user_id=user_id,
            company_id=company_id,
        ),
    ):
        session_event_bus.begin_turn_progress(session_id)
        try:
            result = await session_graph.ainvoke(graph_input, config)
            snapshot = await session_graph.aget_state(config)
            values = dict(snapshot.values or result or {})
            still_interrupted = bool(snapshot.next)
            parked_node = str(snapshot.next[0]) if snapshot.next else None
        except asyncio.CancelledError:
            progress_events = session_event_bus.end_turn_progress(session_id)
            raise
        except Exception as exc:
            provider_error = _extract_llm_provider_error(exc)
            if provider_error is None:
                logger.exception("Session turn failed (session=%s)", session_id)
                fail_msg = _turn_failure_reply(user_content)
                values = {
                    "error": fail_msg,
                    "messages": [
                        *message_dicts,
                        {"role": "assistant", "content": fail_msg},
                    ],
                }
                still_interrupted = False
            else:
                values, still_interrupted, parked_node = await _state_after_provider_error(
                    session_graph, config, session_id, provider_error, user_content, message_dicts
                )
        finally:
            if not progress_events:
                progress_events = session_event_bus.end_turn_progress(session_id)

    duration_ms = max(0, int((time.perf_counter() - started) * 1000))
    return (
        values,
        still_interrupted,
        parked_node,
        provider_error,
        progress_events,
        duration_ms,
    )
