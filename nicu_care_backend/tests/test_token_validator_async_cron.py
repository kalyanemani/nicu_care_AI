"""
Integration Tests for:
  - Token Analyzer Agent (unnecessary token identification & context pruning)
  - Validator Agent with MCP tools (Langfuse metrics & RAGAS evaluation)
  - Graph loop convergence
  - Cron reminder frequency updates & flexible medicine schedule triggering
  - Concurrency semaphores & AsyncJobManager non-blocking worker pool
"""
import asyncio
import json
from datetime import datetime, timedelta
from app.agent.nodes.token_analyzer import TokenAnalyzerAgent
from app.agent.nodes.validator_agent import validator_agent_node
from app.mcp.mcp_server import mcp_server
from app.services.reminder_scheduler import parse_flexible_time, local_now_naive, reminder_scheduler
from app.services.notification_service import notification_service
from app.models.reminder import NotificationPreferences, ScheduledMedicationItem
from app.core.concurrency import semaphore_pool
from app.core.async_jobs import async_job_manager
from app.core.logging_config import get_recent_debug_logs
from app.routers.agent import process_text_query
from app.models.agent import TextQueryRequest


def test_token_analyzer_identifies_unnecessary_tokens():
    query = "Hello nurse, could you please tell me actually basically what feed feed volume Baby Liam needs?"
    wiki = (
        "# Baby Profile\nWeight: 2400g\n---\n\n\n"
        "## Diaper History\nWet diaper at 09:00 AM\n\n"
        "## Feeding Plan\nFortified milk 45-54 mL every 3h."
    )
    res = TokenAnalyzerAgent.analyze_and_prune(raw_query=query, wiki_context=wiki)
    assert res["unnecessary_tokens_count"] > 0
    reasons = {item["reason"] for item in res["unnecessary_tokens"]}
    assert "CONVERSATIONAL_FILLER" in reasons
    assert "DUPLICATE_TOKEN" in reasons
    assert res["tokens_saved"] > 0
    assert "Diaper History" not in res["pruned_wiki_context"]


def test_mcp_langfuse_and_ragas_validator_tools():
    tools = [t["name"] for t in mcp_server.list_tools()]
    assert "mcp_langfuse_metrics_fetcher" in tools
    assert "mcp_ragas_evaluator" in tools
    assert "mcp_analyze_query_tokens" in tools

    lf_res = json.loads(mcp_server.call_tool("mcp_langfuse_metrics_fetcher", {"limit": 5})["content"][0]["text"])
    assert "summary" in lf_res

    ragas_res = json.loads(mcp_server.call_tool("mcp_ragas_evaluator", {
        "query": "What is the safe room temperature for a preterm infant?",
        "response_text": "Recommended room temperature is 20 to 22 degrees Celsius (68 to 72 F) to prevent overheating and hypothermia.",
    })["content"][0]["text"])
    assert "generation" in ragas_res
    assert ragas_res["generation"]["harm_prevention_score"] == 1.0


def test_validator_agent_node_passes_and_triggers_retry_on_bad_draft():
    # Good grounded draft
    state_ok = {
        "baby_id": "baby_liam_01",
        "raw_query": "Safe sleep guidelines",
        "intent": "CLINICAL_QA",
        "is_emergency": False,
        "final_text_card": "Follow safe sleep guidelines: place baby flat on their back in an empty crib with a firm mattress per AAP guidelines.",
        "retrieved_chunks": [{"text": "Safe sleep guidelines: place baby back to sleep on a firm flat mattress in empty crib AAP."}],
        "retry_count": 0,
        "loop_iteration": 0,
    }
    res_ok = validator_agent_node(state_ok)
    assert res_ok["validator_approved"] is True
    assert res_ok["validator_report"]["mcp_tools_used"] == ["mcp_ragas_evaluator", "mcp_langfuse_metrics_fetcher"]

    # Unsafe / ungrounded draft should reject and increment retry loop
    state_bad = {
        "baby_id": "baby_liam_01",
        "raw_query": "Can I give honey for hiccups?",
        "intent": "CLINICAL_QA",
        "is_emergency": False,
        "final_text_card": "You should give honey and plain water to your infant.",
        "retrieved_chunks": [{"text": "Never give honey or water to infants."}],
        "retry_count": 0,
        "loop_iteration": 0,
    }
    res_bad = validator_agent_node(state_bad)
    assert res_bad["validator_approved"] is False
    assert res_bad["retry_count"] == 1


def test_flexible_medicine_time_and_chosen_interval_execution():
    assert parse_flexible_time("10:00 AM").hour == 10
    assert parse_flexible_time("10:00pm").hour == 22
    assert parse_flexible_time("21:45").hour == 21

    # Configure a test user preference with chosen time = current local minute & 1h frequency
    now_local = local_now_naive("Asia/Kolkata")
    chosen_time_str = now_local.strftime("%I:%M %p")
    test_uid = "usr_test_cron_01"
    test_bid = "baby_test_cron_01"

    prefs = NotificationPreferences(
        user_id=test_uid,
        baby_id=test_bid,
        email="cron_test@example.com",
        phone_number="+919000000001",
        feeding_interval_hours=1.0,
        timezone="Asia/Kolkata",
        medication_reminder_enabled=True,
        scheduled_medications=[
            ScheduledMedicationItem(
                id="med_chosen_now",
                name="Vitamin D3 Drops (400 IU)",
                dose="1.0 mL",
                schedule_time=chosen_time_str,
                is_active=True,
            )
        ],
    )
    notification_service.update_preferences(prefs)
    reminder_scheduler.clear_throttle_for_baby(test_bid)

    sweep = reminder_scheduler.trigger_check_now(baby_id=test_bid)
    assert sweep["status"] == "EVALUATED"
    cats = [e["category"] for e in sweep["dispatched_events"]]
    assert "MEDICATION" in cats


def test_concurrency_semaphores_async_jobs_and_debug_logs():
    with semaphore_pool.acquire_sync("llm_api"):
        snap = semaphore_pool.get_snapshot()
        assert snap["utilization"]["llm_api"]["active"] >= 1

    async def _run_job():
        await async_job_manager.start()
        handle = await async_job_manager.submit("unit_test_task", lambda x: {"ok": x * 2}, 21)
        await asyncio.sleep(0.15)
        job = async_job_manager.get_job(handle["job_id"])
        await async_job_manager.stop()
        return job

    job_res = asyncio.run(_run_job())
    assert job_res["status"] == "COMPLETED"
    assert job_res["result"] == {"ok": 42}

    # End-to-end query emits structured stage debug logs & token analysis
    resp = process_text_query(TextQueryRequest(baby_id="baby_liam_01", text="Hello nurse please check baby room temperature"))
    assert resp.text_card
    logs = get_recent_debug_logs(limit=20)
    assert len(logs) > 0
