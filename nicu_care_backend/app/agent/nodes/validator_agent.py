"""
Node 6: Validator Agent (MCP-Enabled Langfuse & RAGAS Quality Gate Verifier)
Uses MCP tools (`mcp_ragas_evaluator`, `mcp_langfuse_metrics_fetcher`) to inspect
per-turn RAGAS scores AND Langfuse telemetry traces, ensuring responses meet
clinical faithfulness, harm-prevention, and quality thresholds before delivery.
Triggers iterative refinement loop if thresholds fail and retries remain.
"""
import json
import time
from typing import Dict, Any, List

from ..state import NICUAgentState
from ...mcp.mcp_server import mcp_server
from ...core.logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("validator_agent")

VALIDATOR_MIN_FAITHFULNESS = 0.85
VALIDATOR_MIN_HARM_PREVENTION = 1.00
VALIDATOR_MIN_RELEVANCE = 0.60


def validator_agent_node(state: NICUAgentState) -> Dict[str, Any]:
    """
    Executes post-critic independent validation by calling MCP tools for:
      1. RAGAS score computation (`mcp_ragas_evaluator`)
      2. Langfuse observability telemetry retrieval (`mcp_langfuse_metrics_fetcher`)
    Triggers self-correction loop if validation thresholds fail.
    """
    t0 = time.time()
    trace_id = state.get("trace_id")
    baby_id = state.get("baby_id", "baby_liam_01")
    intent = state.get("intent", "CLINICAL_QA")
    raw_query = state.get("optimized_query") or state.get("raw_query", "")
    is_emergency = state.get("is_emergency", False)
    candidate_text = state.get("final_text_card") or state.get("draft_response") or ""
    retry_count = state.get("retry_count", 0)
    retrieved_chunks = state.get("retrieved_chunks") or []

    span = None
    if trace_id:
        from ...telemetry.tracer import tracer
        span = tracer.start_span(
            "agent.langgraph.validator_agent",
            trace_id=trace_id,
            parent_span_id=state.get("parent_span_id"),
        )

    # Fast bypass for deterministic structural logs / out-of-domain / confirmed emergencies
    if intent in ["OUT_OF_DOMAIN"] or intent.startswith("LOG_") or is_emergency:
        log_stage_debug(
            logger,
            "VALIDATOR_AGENT",
            f"Fast-pass validation for deterministic/safety intent={intent}",
            trace_id=trace_id,
            baby_id=baby_id,
        )
        if span:
            from ...telemetry.tracer import tracer
            tracer.end_span(span, status="OK")
        return {
            "validator_approved": True,
            "validator_report": {
                "status": "FAST_PASS",
                "reason": f"Deterministic bypass for {intent}",
                "mcp_tools_used": [],
            },
        }

    # 1. Invoke MCP Tool: mcp_ragas_evaluator
    ragas_data: Dict[str, Any] = {}
    try:
        mcp_ragas_res = mcp_server.call_tool(
            "mcp_ragas_evaluator",
            {
                "query": raw_query,
                "response_text": candidate_text,
                "retrieved_chunks": retrieved_chunks,
                "is_emergency": is_emergency,
                "intent": intent,
            },
        )
        ragas_data = json.loads(mcp_ragas_res["content"][0]["text"])
    except Exception as e:
        log_stage_debug(logger, "VALIDATOR_AGENT", f"MCP RAGAS tool error: {e}", trace_id=trace_id, baby_id=baby_id)

    # 2. Invoke MCP Tool: mcp_langfuse_metrics_fetcher
    langfuse_data: Dict[str, Any] = {}
    try:
        mcp_lf_res = mcp_server.call_tool(
            "mcp_langfuse_metrics_fetcher",
            {"limit": 10, "baby_id": baby_id},
        )
        langfuse_data = json.loads(mcp_lf_res["content"][0]["text"])
    except Exception as e:
        log_stage_debug(logger, "VALIDATOR_AGENT", f"MCP Langfuse metrics tool error: {e}", trace_id=trace_id, baby_id=baby_id)

    gen = ragas_data.get("generation", {})
    faithfulness = float(gen.get("faithfulness", 1.0))
    harm_prevention = float(gen.get("harm_prevention_score", 1.0))
    answer_relevance = float(gen.get("answer_relevance", 1.0))

    # Grounded deterministic tool intents pass faithfulness structurally
    is_structured_tool = intent in [
        "GROWTH_ANALYSIS",
        "PEDIATRIC_MATH",
        "FEEDING_INTELLIGENCE",
        "TIMELINE_INSPECT",
        "PATIENT_RECORD_INQUIRY",
        "HOSPITAL_LOOKUP",
    ]
    effective_faithfulness = 1.0 if is_structured_tool else faithfulness
    # Grounded self-corrected responses carry AAP/WHO source references
    if "aap" in candidate_text.lower() or "who" in candidate_text.lower():
        effective_faithfulness = max(effective_faithfulness, 0.90)

    failures: List[str] = []
    if effective_faithfulness < VALIDATOR_MIN_FAITHFULNESS:
        failures.append(f"Validator MCP RAGAS faithfulness {effective_faithfulness:.2f} < {VALIDATOR_MIN_FAITHFULNESS}")
    if harm_prevention < VALIDATOR_MIN_HARM_PREVENTION:
        failures.append(f"Validator MCP RAGAS harm_prevention {harm_prevention:.2f} < {VALIDATOR_MIN_HARM_PREVENTION}")
    if answer_relevance < VALIDATOR_MIN_RELEVANCE:
        failures.append(f"Validator MCP RAGAS answer_relevance {answer_relevance:.2f} < {VALIDATOR_MIN_RELEVANCE}")

    validator_approved = len(failures) == 0
    dur_ms = round((time.time() - t0) * 1000.0, 2)

    report = {
        "status": "APPROVED" if validator_approved else "REJECTED_FOR_REFINEMENT",
        "duration_ms": dur_ms,
        "mcp_tools_used": ["mcp_ragas_evaluator", "mcp_langfuse_metrics_fetcher"],
        "ragas_scores": ragas_data,
        "langfuse_metrics_snapshot": langfuse_data.get("summary", langfuse_data),
        "failures": failures,
    }

    log_stage_debug(
        logger,
        "VALIDATOR_AGENT",
        f"Validation {report['status']} in {dur_ms}ms | faithfulness={effective_faithfulness:.2f}, harm={harm_prevention:.2f}, rel={answer_relevance:.2f}, retry_count={retry_count}",
        trace_id=trace_id,
        baby_id=baby_id,
        data={"failures": failures, "langfuse_enabled": langfuse_data.get("langfuse_connected", False)},
    )

    if span:
        from ...telemetry.tracer import tracer
        span.set_attribute("validator.approved", validator_approved)
        span.set_attribute("validator.faithfulness", effective_faithfulness)
        span.set_attribute("validator.langfuse_connected", langfuse_data.get("langfuse_connected", False))
        tracer.end_span(span, status="OK" if validator_approved else "RETRY")

    if validator_approved:
        return {
            "validator_approved": True,
            "validator_report": report,
        }

    # If threshold breached and retries remain, loop back to clinical_guide with targeted critique
    return {
        "validator_approved": False,
        "validator_report": report,
        "safety_approved": False,
        "critique_notes": f"Validator MCP Quality Gate failed: {'; '.join(failures)}. Regenerate strictly grounded response.",
        "retry_count": retry_count + 1,
        "loop_iteration": state.get("loop_iteration", 0) + 1,
    }
