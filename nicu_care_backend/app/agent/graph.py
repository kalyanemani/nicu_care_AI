"""
LangGraph Multi-Agent State Machine for NICU Post-Discharge Care.
Optimized with:
  - Token Analyzer entry pruning (removes filler & irrelevant wiki tokens before LLM APIs)
  - Triage Supervisor + JEV & NeonatalBERT fast-path
  - Parallel MCP Gateway tool execution
  - Dual-Stage Verification Loops (Safety Critic + MCP-Enabled Validator Agent)
"""

from typing import Literal
from langgraph.graph import StateGraph, END

from .state import NICUAgentState
from .nodes.token_analyzer import token_analyzer_node
from .nodes.triage_supervisor import triage_supervisor_node
from .nodes.care_tracker import care_tracker_node
from .nodes.mcp_gateway import mcp_gateway_node
from .nodes.clinical_guide import clinical_guide_node
from .nodes.pediatric_math import pediatric_math_node
from .nodes.safety_critic import safety_critic_node
from .nodes.validator_agent import validator_agent_node
from .nodes.wiki_curator import wiki_curator_node
from ..core.logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("langgraph")


# ── Conditional Routing Functions ─────────────────────────────────────

def route_after_triage(state: NICUAgentState) -> Literal["safety_critic", "care_tracker", "mcp_gateway"]:
    """Routes based on Jev and Layer 1 intent classification (API optimization fast-paths)."""
    intent = state.get("intent", "CLINICAL_QA")
    trace_id = state.get("trace_id")

    if intent in ["EMERGENCY", "OUT_OF_DOMAIN"]:
        target = "safety_critic"
    elif intent.startswith("LOG_"):
        target = "care_tracker"
    else:
        target = "mcp_gateway"

    log_stage_debug(logger, "GRAPH_ROUTER", f"route_after_triage(intent={intent}) -> {target}", trace_id=trace_id)
    return target


def route_after_critic(state: NICUAgentState) -> Literal["validator_agent", "clinical_guide", END]:
    """Safety Critic verification and self-correction loop control."""
    safety_approved = state.get("safety_approved", False)
    retry_count = state.get("retry_count", 0)
    trace_id = state.get("trace_id")

    if safety_approved:
        target = "validator_agent"
    elif retry_count < 2:
        target = "clinical_guide"
    else:
        target = END

    log_stage_debug(
        logger,
        "GRAPH_ROUTER",
        f"route_after_critic(approved={safety_approved}, retry={retry_count}) -> {target}",
        trace_id=trace_id,
    )
    return target


def route_after_validator(state: NICUAgentState) -> Literal["wiki_curator", "clinical_guide", END]:
    """MCP Validator Agent routing: iterates back to clinical_guide if RAGAS/Langfuse thresholds fail."""
    validator_approved = state.get("validator_approved", True)
    retry_count = state.get("retry_count", 0)
    trace_id = state.get("trace_id")

    if validator_approved:
        target = "wiki_curator"
    elif retry_count < 2:
        target = "clinical_guide"
    else:
        target = END

    log_stage_debug(
        logger,
        "GRAPH_ROUTER",
        f"route_after_validator(approved={validator_approved}, retry={retry_count}) -> {target}",
        trace_id=trace_id,
    )
    return target


# ── Build Graph ───────────────────────────────────────────────────────

def build_nicu_agent_graph():
    builder = StateGraph(NICUAgentState)

    # 1. Add all nodes
    builder.add_node("token_analyzer", token_analyzer_node)
    builder.add_node("triage_supervisor", triage_supervisor_node)
    builder.add_node("care_tracker", care_tracker_node)
    builder.add_node("mcp_gateway", mcp_gateway_node)
    builder.add_node("pediatric_math", pediatric_math_node)
    builder.add_node("clinical_guide", clinical_guide_node)
    builder.add_node("safety_critic", safety_critic_node)
    builder.add_node("validator_agent", validator_agent_node)
    builder.add_node("wiki_curator", wiki_curator_node)

    # 2. Entry point: Token Analyzer -> Triage Supervisor
    builder.set_entry_point("token_analyzer")
    builder.add_edge("token_analyzer", "triage_supervisor")

    # 3. Conditional routing from Triage Supervisor
    builder.add_conditional_edges(
        "triage_supervisor",
        route_after_triage,
        {
            "safety_critic": "safety_critic",
            "care_tracker": "care_tracker",
            "mcp_gateway": "mcp_gateway",
        }
    )

    # 4. MCP Gateway -> Clinical Guide
    builder.add_edge("mcp_gateway", "clinical_guide")

    # 5. Care tracker -> Safety Critic
    builder.add_edge("care_tracker", "safety_critic")

    # 6. Clinical Guide -> Safety Critic
    builder.add_edge("clinical_guide", "safety_critic")

    # 7. Safety Critic -> Validator Agent or Loop back to Clinical Guide
    builder.add_conditional_edges(
        "safety_critic",
        route_after_critic,
        {
            "validator_agent": "validator_agent",
            "clinical_guide": "clinical_guide",
            END: END,
        }
    )

    # 8. MCP Validator Agent -> Wiki Curator or Loop back to Clinical Guide
    builder.add_conditional_edges(
        "validator_agent",
        route_after_validator,
        {
            "wiki_curator": "wiki_curator",
            "clinical_guide": "clinical_guide",
            END: END,
        }
    )

    # 9. Wiki Curator -> END
    builder.add_edge("wiki_curator", END)

    return builder.compile()


# Compiled singleton instance
nicu_agent = build_nicu_agent_graph()
app = nicu_agent
