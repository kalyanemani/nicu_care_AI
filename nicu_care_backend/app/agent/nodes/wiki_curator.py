"""
Node 6: Wiki Curator Agent
Background memory updater. Extracts durable facts from the completed turn
and writes patches to the Baby Health Wiki.
"""

from typing import Dict, Any
from ..state import NICUAgentState
from ..llm_wiki_curator import LLMWikiCurator
from ...core.logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("wiki_curator")
wiki_curator = LLMWikiCurator()


def wiki_curator_node(state: NICUAgentState) -> Dict[str, Any]:
    baby_id = state["baby_id"]
    query = state["raw_query"]
    trace_id = state.get("trace_id")
    ext_knowledge = state.get("external_search_results")

    # Analyze conversation turn and patch wiki if relevant durable facts or external knowledge exist
    patch_res = wiki_curator.extract_and_patch_wiki(
        baby_id=baby_id,
        conversation_turn=query,
        external_knowledge=ext_knowledge
    )

    log_stage_debug(
        logger,
        "WIKI_CURATOR",
        f"Wiki curation complete: success={patch_res['success']}, patches={len(patch_res.get('patches_applied', []))}",
        trace_id=trace_id,
        baby_id=baby_id,
    )

    return {
        "wiki_updated": patch_res["success"],
        "wiki_patches": patch_res.get("patches_applied", [])
    }
