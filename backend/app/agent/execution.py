from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from app.agent.graph import append_injection_warning, build_agent_graph
from app.agent.models import AgentRunResult, TraceEvent, TraceEventType
from app.agent.state import initial_state
from app.domain.crm_repository import CRMRepository
from app.domain.models import CustomerNotFoundError, OrderNotFoundError
from app.domain.policy_engine import PolicyEngine

SAFE_VALIDATION_FAILURE_RESPONSE = (
    "I couldn't safely verify this refund automatically. "
    "Please share the customer email and order ID, or choose one of the sample scenarios, "
    "and I can check the policy-backed result step by step."
)

EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
CUSTOMER_ID_PATTERN = re.compile(r"\bcust-\d+\b", re.IGNORECASE)
ORDER_ID_PATTERN = re.compile(r"\bVG-\d+\b", re.IGNORECASE)


def _message_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(block.get("text", "") for block in content if isinstance(block, dict))
    return ""


def _derive_customer_context(
    crm: CRMRepository,
    user_message: str,
    message_history: list[BaseMessage] | None,
) -> dict[str, Any]:
    """Derive a lightweight profile boundary from explicit user/session context."""

    current_text = user_message or ""
    history_texts = [_message_text(message) for message in (message_history or [])]
    combined_texts = [*history_texts, current_text]

    explicit_order_ids = {match.upper() for match in ORDER_ID_PATTERN.findall(current_text)}
    allowed_customer_ids = {match.lower() for match in CUSTOMER_ID_PATTERN.findall(current_text)}

    for email in EMAIL_PATTERN.findall(current_text):
        try:
            allowed_customer_ids.add(crm.get_customer_by_email(email).id)
        except CustomerNotFoundError:
            pass

    for order_id in explicit_order_ids:
        try:
            allowed_customer_ids.add(crm.get_order(order_id).customer_id)
        except OrderNotFoundError:
            pass

    active_customer_id: str | None = None
    for text in reversed(combined_texts):
        for email in reversed(EMAIL_PATTERN.findall(text)):
            try:
                active_customer_id = crm.get_customer_by_email(email).id
                break
            except CustomerNotFoundError:
                continue
        if active_customer_id:
            break

        for customer_id in reversed(CUSTOMER_ID_PATTERN.findall(text)):
            try:
                active_customer_id = crm.get_customer_by_id(customer_id.lower()).id
                break
            except CustomerNotFoundError:
                continue
        if active_customer_id:
            break

        for order_id in reversed(ORDER_ID_PATTERN.findall(text)):
            try:
                active_customer_id = crm.get_order(order_id.upper()).customer_id
                break
            except OrderNotFoundError:
                continue
        if active_customer_id:
            break

    if active_customer_id is not None:
        allowed_customer_ids.add(active_customer_id)

    return {
        "active_customer_id": active_customer_id,
        "allowed_customer_ids": allowed_customer_ids,
        "explicit_order_ids": explicit_order_ids,
        "current_user_message": current_text,
    }


def _extract_response_text(final_state: dict) -> str:
    if final_state.get("validation_errors") and final_state.get("latest_recommendation") is None:
        return SAFE_VALIDATION_FAILURE_RESPONSE

    messages = final_state.get("messages", [])
    for message in reversed(messages):
        if isinstance(message, AIMessage) and message.content and not message.tool_calls:
            content = message.content
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [block.get("text", "") for block in content if isinstance(block, dict)]
                return "".join(parts).strip()
    if final_state.get("latest_recommendation") is not None:
        rec = final_state["latest_recommendation"]
        return rec.reason
    return "I was unable to complete your refund request."


class AgentRunner:
    """Orchestrates a single agent conversation through the LangGraph loop."""

    def __init__(
        self,
        crm: CRMRepository,
        policy: PolicyEngine,
        llm: BaseChatModel,
    ) -> None:
        self._crm = crm
        self._policy = policy
        self._llm = llm

    def run(
        self,
        user_message: str,
        *,
        as_of_date: date | None = None,
        message_history: list[BaseMessage] | None = None,
    ) -> AgentRunResult:
        effective_date = as_of_date or datetime.now(UTC).date()
        context = _derive_customer_context(self._crm, user_message, message_history)
        graph = build_agent_graph(
            crm=self._crm,
            policy=self._policy,
            llm=self._llm,
            as_of_date=effective_date,
            **context,
        )

        state = initial_state(
            user_message,
            effective_date.isoformat(),
            messages=message_history,
        )
        state = append_injection_warning(state)

        final_state = graph.invoke(state)
        response_text = _extract_response_text(final_state)

        return AgentRunResult(
            response_text=response_text,
            trace_events=final_state.get("trace_events", []),
            validation_passed=bool(final_state.get("validation_passed")),
            recommendation=final_state.get("latest_recommendation"),
            latest_eligibility=final_state.get("latest_eligibility"),
            injection_detected=bool(final_state.get("injection_detected")),
        )


def _sse_event(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def trace_event_to_sse(trace: TraceEvent) -> str:
    mapping = {
        TraceEventType.TOOL_START: "tool_start",
        TraceEventType.TOOL_END: "tool_end",
        TraceEventType.INJECTION_WARNING: "injection_warning",
        TraceEventType.VALIDATION: "validation",
        TraceEventType.DECISION: "decision",
    }
    event_name = mapping.get(trace.type, trace.type.value)
    return _sse_event(event_name, trace.payload)


@dataclass
class AgentStreamResult:
    final_state: dict[str, Any] = field(default_factory=dict)


def iter_agent_sse(
    *,
    crm: CRMRepository,
    policy: PolicyEngine,
    llm: BaseChatModel,
    user_message: str,
    as_of_date: date | None = None,
    message_history: list[BaseMessage] | None = None,
    result: AgentStreamResult | None = None,
) -> Iterator[str]:
    """Yield SSE lines for one agent turn using a single graph execution."""
    effective_date = as_of_date or datetime.now(UTC).date()
    context = _derive_customer_context(crm, user_message, message_history)
    graph = build_agent_graph(
        crm=crm,
        policy=policy,
        llm=llm,
        as_of_date=effective_date,
        **context,
    )

    state = initial_state(
        user_message,
        effective_date.isoformat(),
        messages=message_history,
    )
    state = append_injection_warning(state)

    seen_trace_count = len(state.get("trace_events", []))
    for trace in state.get("trace_events", []):
        yield trace_event_to_sse(trace)

    final_state: dict[str, Any] = state
    for snapshot in graph.stream(state, stream_mode="values"):
        final_state = snapshot
        traces = snapshot.get("trace_events", [])
        for trace in traces[seen_trace_count:]:
            if trace.type in (
                TraceEventType.TOOL_START,
                TraceEventType.TOOL_END,
                TraceEventType.INJECTION_WARNING,
                TraceEventType.VALIDATION,
            ):
                yield trace_event_to_sse(trace)
        seen_trace_count = len(traces)

    for trace in final_state.get("trace_events", [])[seen_trace_count:]:
        if trace.type == TraceEventType.DECISION:
            yield trace_event_to_sse(trace)

    response_text = _extract_response_text(final_state)
    if response_text:
        yield _sse_event("token", {"text": response_text})

    recommendation = final_state.get("latest_recommendation")
    yield _sse_event(
        "done",
        {
            "response_text": response_text,
            "validation_passed": bool(final_state.get("validation_passed")),
            "recommendation": recommendation.model_dump(mode="json") if recommendation else None,
        },
    )

    if result is not None:
        result.final_state = final_state
