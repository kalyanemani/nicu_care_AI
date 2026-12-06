"""
AI Log & Stack-Trace Triage Agent (Incident RCA across Functional, SIT, UAT, and Staging).
Analyzes structured backend debug logs, stack traces, and telemetry streams via pattern recognition
to classify incidents, correlate affected traces, and propose automated remediations.
Exposed both as a standalone agent service and via MCP (`mcp_triage_incident_logs`).
"""
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.logging_config import get_recent_debug_logs, get_stage_logger, log_stage_debug

logger = get_stage_logger("log_triage_agent")


class LogTriageAgent:
    """Applies clinical & SRE pattern recognition across debug logs and stack traces."""

    INCIDENT_SIGNATURES = [
        {
            "code": "SMS_CARRIER_416",
            "severity": "P2_HIGH",
            "pattern": r"status_code[\"':\s]*416|insufficient.*balance|fast2sms",
            "component": "NotificationService / Fast2SMS",
            "remediation": "Recharge Fast2SMS promotional/API wallet or switch fallback SMS carrier to Twilio verified number.",
        },
        {
            "code": "RATE_LIMIT_429",
            "severity": "P2_HIGH",
            "pattern": r"429|rate.?limit|quota.?exceeded|resource.?exhausted",
            "component": "LLMService / API Gateway",
            "remediation": "Lower MAX_CONCURRENT_LLM semaphore limit or enable Azure OpenAI / Ollama local fallback.",
        },
        {
            "code": "NEO4J_CONNECTIVITY",
            "severity": "P2_HIGH",
            "pattern": r"neo4j.*fail|serviceunavailable|sessionexpired|connection.?refused.*7687",
            "component": "GraphRAGService / Neo4j AuraDB",
            "remediation": "Verify NEO4J_URI/NEO4J_PASSWORD env vars and confirm embedded property graph fallback is serving safety paths.",
        },
        {
            "code": "LLM_TIMEOUT",
            "severity": "P3_MEDIUM",
            "pattern": r"ollama timed out|readtimedout|timeout after",
            "component": "LLMService / Upstream Inference",
            "remediation": "Ensure Cloud Run uses Gemini Flash or Azure OpenAI key instead of unreachable local Ollama daemon.",
        },
        {
            "code": "VALIDATION_GATE_RETRY",
            "severity": "P3_MEDIUM",
            "pattern": r"rejected_for_refinement|faithfulness threshold failed|validator mcp quality gate failed",
            "component": "SafetyCritic / ValidatorAgent Loop",
            "remediation": "Inspect retrieved RAG chunk score for query domain and ensure grounded AAP/WHO chunks cover prompt entities.",
        },
        {
            "code": "UNHANDLED_STACK_TRACE",
            "severity": "P1_CRITICAL",
            "pattern": r"traceback \(most recent call last\)|attributeerror|keyerror|valueerror|500 internal",
            "component": "FastAPI Runtime / Backend Handler",
            "remediation": "Examine exact failing frame in stack trace and add defensive schema validation + regression pytest case.",
        },
    ]

    @classmethod
    def analyze_logs(
        cls,
        raw_log_lines: Optional[List[str]] = None,
        limit: int = 100,
        environment: str = "staging",
    ) -> Dict[str, Any]:
        """Analyzes recent backend debug logs + optional external stack trace strings."""
        entries: List[Dict[str, Any]] = []

        if raw_log_lines:
            for idx, line in enumerate(raw_log_lines):
                entries.append({"stage": "RAW_TRACE_INPUT", "trace_id": f"raw_{idx}", "message": str(line)})
        else:
            entries = get_recent_debug_logs(limit=limit)

        clusters: Dict[str, Dict[str, Any]] = {}
        stage_counts: Counter = Counter()
        affected_traces = defaultdict(set)

        for entry in entries:
            stage = entry.get("stage", "UNKNOWN")
            stage_counts[stage] += 1
            msg = f"{entry.get('message', '')} {entry.get('data', '')}"
            trace_id = entry.get("trace_id", "-")

            for sig in cls.INCIDENT_SIGNATURES:
                if re.search(sig["pattern"], msg, flags=re.IGNORECASE):
                    code = sig["code"]
                    if code not in clusters:
                        clusters[code] = {
                            "incident_code": code,
                            "severity": sig["severity"],
                            "component": sig["component"],
                            "occurrences": 0,
                            "sample_message": entry.get("message", "")[:220],
                            "recommended_remediation": sig["remediation"],
                        }
                    clusters[code]["occurrences"] += 1
                    if trace_id and trace_id != "-":
                        affected_traces[code].add(trace_id)

        incidents = []
        for code, info in clusters.items():
            info["affected_trace_ids"] = sorted(affected_traces[code])[:10]
            incidents.append(info)

        # Sort critical P1 first, then P2, then count
        incidents.sort(key=lambda x: (x["severity"], -x["occurrences"]))
        overall_health = "DEGRADED_CRITICAL" if any(i["severity"] == "P1_CRITICAL" for i in incidents) else (
            "ATTENTION_NEEDED" if incidents else "HEALTHY"
        )

        report = {
            "analyzed_at": datetime.now(timezone.utc).isoformat(),
            "environment": environment,
            "logs_inspected": len(entries),
            "overall_health": overall_health,
            "incident_clusters_found": len(incidents),
            "incidents": incidents,
            "stage_activity_counts": dict(stage_counts.most_common(12)),
        }
        log_stage_debug(
            logger,
            "LOG_TRIAGE_AGENT",
            f"Inspected {len(entries)} log records -> health={overall_health}, clusters={len(incidents)}",
        )
        return report
