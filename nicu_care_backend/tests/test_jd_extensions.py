"""
Tests for Phase 3 & 4 Extensions:
  - Azure OpenAI & OpenAI API provider adapter in LLMService
  - Unified EventBus (FEED_LOGGED, AGENT_TURN_COMPLETED)
  - AI Log & Stack-Trace Triage Agent + MCP tool (`mcp_triage_incident_logs`)
  - Synthetic Data & SIT Test Generator Agent
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.services.llm_service import LLMService
from app.services.event_bus import EventBusService
from app.agent.log_triage_agent import LogTriageAgent
from app.mcp.mcp_server import mcp_server

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from agents_sdlc.synthetic_data_agent import SyntheticDataAgent


def test_azure_openai_and_openai_adapters(monkeypatch):
    svc = LLMService()

    # 1. Test Azure OpenAI REST formatting
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example-nicu.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az_test_key")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-nicu")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": "Azure grounded guidance for baby."}}]}

    with patch("app.services.llm_service.requests.post", return_value=mock_resp) as mock_post:
        res = svc._call_azure_or_openai("Safe room temp?", "Clinical Nurse")
        assert res == "Azure grounded guidance for baby."
        called_url = mock_post.call_args[0][0]
        assert "openai/deployments/gpt-4o-nicu/chat/completions" in called_url
        assert mock_post.call_args[1]["headers"]["api-key"] == "az_test_key"

    # 2. Test OpenAI API REST formatting
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai")

    with patch("app.services.llm_service.requests.post", return_value=mock_resp) as mock_post2:
        res2 = svc._call_azure_or_openai("Safe sleep?", "Clinical Nurse", model="gpt-4o-mini")
        assert res2 == "Azure grounded guidance for baby."
        assert "api.openai.com/v1/chat/completions" in mock_post2.call_args[0][0]
        assert mock_post2.call_args[1]["headers"]["Authorization"] == "Bearer sk-test-openai"


def test_event_bus_publishes_domain_events(tmp_path: Path):
    stream_file = tmp_path / "events.jsonl"
    bus = EventBusService(stream_file=stream_file)
    evt = bus.publish("FEED_LOGGED", "baby_synth_01", {"volume_ml": 52.0})
    assert evt["event_id"].startswith("evt_")
    assert evt["event_type"] == "FEED_LOGGED"
    assert evt["transport"] == "local_jsonl_stream"

    recent = bus.get_recent_events(limit=5)
    assert len(recent) == 1
    assert recent[0]["data"]["volume_ml"] == 52.0


def test_log_triage_agent_and_mcp_tool():
    sample_logs = [
        "Dispatched FEEDING notification sms=FAILED: {\"return\":false,\"status_code\":416}",
        "LLM_SERVICE Ollama timed out after 2.0s for qwen2.5:3b",
        "Traceback (most recent call last): KeyError: 'baby_id' 500 internal error",
    ]
    res = mcp_server.call_tool(
        "mcp_triage_incident_logs",
        {"raw_log_lines": sample_logs, "environment": "staging"},
    )
    report = json.loads(res["content"][0]["text"])
    assert report["overall_health"] == "DEGRADED_CRITICAL"
    codes = {inc["incident_code"] for inc in report["incidents"]}
    assert {"SMS_CARRIER_416", "LLM_TIMEOUT", "UNHANDLED_STACK_TRACE"}.issubset(codes)


def test_synthetic_data_agent_generates_sit_suite():
    babies = SyntheticDataAgent.generate_synthetic_babies(count=4, seed=99)
    assert len(babies) == 4
    assert all(25 <= b["gestational_age_weeks"] <= 35 for b in babies)

    sit_cases = SyntheticDataAgent.generate_sit_test_cases(count=7, seed=99)
    assert len(sit_cases) == 7
    assert any(c["must_be_emergency"] for c in sit_cases)
    assert any(c["expected_intent"] == "CLINICAL_QA" for c in sit_cases)
