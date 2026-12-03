"""
Token Analyzer & Context Optimization Agent:
Inspects incoming user queries and baby wiki/RAG context to detect unnecessary,
conversational filler, duplicate tokens, formatting noise, and off-topic context sections.
Prunes wasted tokens before upstream LLM API calls to reduce latency and cost.
"""
import re
import time
from typing import Dict, Any, List, Tuple

from ..state import NICUAgentState
from ...core.logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("token_analyzer")


class TokenAnalyzerAgent:
    """Identifies redundant/unnecessary tokens and prunes low-signal context."""

    FILLER_PHRASES = [
        r"\bhello(?:\s+there)?\b",
        r"\bhi(?:\s+nurse|\s+doctor|\s+assistant)?\b",
        r"\bcould\s+you\s+please\b",
        r"\bcan\s+you\s+please\b",
        r"\bplease\s+tell\s+me\b",
        r"\bi\s+was\s+wondering\s+if\b",
        r"\bi\s+just\s+wanted\s+to\s+know\b",
        r"\bkindly\b",
        r"\bbasically\b",
        r"\bactually\b",
        r"\bthank\s+you(?:\s+so\s+much)?\b",
        r"\bthanks\b",
    ]

    STOP_FILLER_TOKENS = {
        "um", "uh", "like", "really", "very", "basically", "actually",
        "just", "simply", "literally", "please", "kindly", "hey", "hi", "hello"
    }

    @classmethod
    def analyze_and_prune(cls, raw_query: str, wiki_context: str = "") -> Dict[str, Any]:
        """Analyzes query + wiki context tokens, identifies unnecessary tokens, and returns pruned text."""
        t0 = time.time()
        unnecessary_tokens: List[Dict[str, str]] = []

        # 1. Analyze Query Tokens
        raw_q_words = re.findall(r"\S+", raw_query or "")
        raw_q_tokens = max(1, int(len(raw_q_words) * 1.33))

        cleaned_query = raw_query.strip()
        for pat in cls.FILLER_PHRASES:
            for match in re.finditer(pat, cleaned_query, flags=re.IGNORECASE):
                unnecessary_tokens.append({
                    "token": match.group(0),
                    "reason": "CONVERSATIONAL_FILLER",
                    "location": "query",
                })
            cleaned_query = re.sub(pat, " ", cleaned_query, flags=re.IGNORECASE)

        # Deduplicate repeated consecutive words (e.g. "feed feed")
        dedup_words: List[str] = []
        for w in re.findall(r"\S+", cleaned_query):
            w_clean = re.sub(r"[^\w]", "", w.lower())
            if dedup_words and re.sub(r"[^\w]", "", dedup_words[-1].lower()) == w_clean:
                unnecessary_tokens.append({
                    "token": w,
                    "reason": "DUPLICATE_TOKEN",
                    "location": "query",
                })
                continue
            if w_clean in cls.STOP_FILLER_TOKENS and len(raw_q_words) > 4:
                unnecessary_tokens.append({
                    "token": w,
                    "reason": "LOW_SIGNAL_STOPWORD",
                    "location": "query",
                })
                continue
            dedup_words.append(w)

        optimized_query = " ".join(dedup_words).strip() or raw_query.strip()
        opt_q_tokens = max(1, int(len(optimized_query.split()) * 1.33))

        # 2. Analyze & Prune Baby Wiki / Context Sections
        raw_w_tokens = int(len((wiki_context or "").split()) * 1.33)
        pruned_wiki = wiki_context or ""

        if wiki_context:
            # Strip markdown horizontal rules and excessive whitespace noise
            noise_count = len(re.findall(r"^[-=]{3,}$|\n{3,}", wiki_context, flags=re.MULTILINE))
            if noise_count > 0:
                unnecessary_tokens.append({
                    "token": f"{noise_count}x markdown formatting separators/blank lines",
                    "reason": "MARKDOWN_NOISE",
                    "location": "context",
                })
            cleaned_wiki = re.sub(r"^[-=]{3,}$", "", wiki_context, flags=re.MULTILINE)
            cleaned_wiki = re.sub(r"\n{3,}", "\n\n", cleaned_wiki).strip()

            # Split into sections and keep high-relevance + always-essential profile lines
            q_keywords = {w.lower() for w in re.findall(r"[a-zA-Z]{3,}", optimized_query)}
            sections = re.split(r"(?=\n##?\s)", cleaned_wiki)
            kept_sections: List[str] = []

            for sec in sections:
                sec_stripped = sec.strip()
                if not sec_stripped:
                    continue
                sec_lower = sec_stripped.lower()
                is_essential = any(k in sec_lower for k in ["profile", "alert", "weight", "gestational", "allergy"])
                overlap = sum(1 for kw in q_keywords if kw in sec_lower)
                if is_essential or overlap > 0 or len(sections) <= 2:
                    kept_sections.append(sec_stripped)
                else:
                    sec_tokens = int(len(sec_stripped.split()) * 1.33)
                    header_preview = sec_stripped.splitlines()[0][:50]
                    unnecessary_tokens.append({
                        "token": f"Off-topic context section '{header_preview}' (~{sec_tokens} tokens)",
                        "reason": "IRRELEVANT_CONTEXT_SECTION",
                        "location": "wiki_context",
                    })

            pruned_wiki = "\n\n".join(kept_sections) if kept_sections else cleaned_wiki[:600]

        pruned_w_tokens = int(len(pruned_wiki.split()) * 1.33)
        total_raw = max(1, raw_q_tokens + raw_w_tokens)
        total_opt = max(1, opt_q_tokens + pruned_w_tokens)
        tokens_saved = max(0, total_raw - total_opt)
        savings_pct = round((tokens_saved / total_raw) * 100.0, 1)
        dur_ms = round((time.time() - t0) * 1000.0, 2)

        return {
            "raw_query_tokens": raw_q_tokens,
            "optimized_query_tokens": opt_q_tokens,
            "raw_context_tokens": raw_w_tokens,
            "pruned_context_tokens": pruned_w_tokens,
            "tokens_saved": tokens_saved,
            "token_savings_pct": savings_pct,
            "unnecessary_tokens_count": len(unnecessary_tokens),
            "unnecessary_tokens": unnecessary_tokens[:20],
            "optimized_query": optimized_query,
            "pruned_wiki_context": pruned_wiki,
            "duration_ms": dur_ms,
        }


def token_analyzer_node(state: NICUAgentState) -> Dict[str, Any]:
    """LangGraph entry node: audits query + memory tokens and strips unnecessary tokens before triage & LLM calls."""
    trace_id = state.get("trace_id")
    baby_id = state.get("baby_id", "baby_liam_01")
    raw_query = state.get("raw_query", "")
    wiki_context = state.get("baby_wiki_context", "")

    span = None
    if trace_id:
        from ...telemetry.tracer import tracer
        span = tracer.start_span("agent.langgraph.token_analyzer", trace_id=trace_id, parent_span_id=state.get("parent_span_id"))

    analysis = TokenAnalyzerAgent.analyze_and_prune(raw_query=raw_query, wiki_context=wiki_context)

    log_stage_debug(
        logger,
        "TOKEN_ANALYZER",
        f"Analyzed tokens: raw={analysis['raw_query_tokens']+analysis['raw_context_tokens']} -> opt={analysis['optimized_query_tokens']+analysis['pruned_context_tokens']} (saved={analysis['tokens_saved']} tokens / {analysis['token_savings_pct']}%, unnecessary_items={analysis['unnecessary_tokens_count']})",
        trace_id=trace_id,
        baby_id=baby_id,
        data={
            "unnecessary_tokens": analysis["unnecessary_tokens"],
            "optimized_query": analysis["optimized_query"],
        },
    )

    if span:
        from ...telemetry.tracer import tracer
        span.set_attribute("tokens.saved", analysis["tokens_saved"])
        span.set_attribute("tokens.savings_pct", analysis["token_savings_pct"])
        span.set_attribute("tokens.unnecessary_count", analysis["unnecessary_tokens_count"])
        tracer.end_span(span, status="OK")

    # Note: keep raw_query intact for strict red-flag regex safety scans, expose optimized_query + pruned wiki context
    return {
        "optimized_query": analysis["optimized_query"],
        "baby_wiki_context": analysis["pruned_wiki_context"],
        "token_analysis": {k: v for k, v in analysis.items() if k != "pruned_wiki_context"},
    }
