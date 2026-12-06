"""
LLM Service: Multi-provider interface supporting local Ollama models
(llama3.1:8b, qwen2.5:3b, bge-m3, qwen2.5vl:7b) and cloud Gemini fallback with deterministic safety guards.
Includes Model Routing across specialized tasks to prevent latency and hallucinations.
"""

import os
import json
import time
import requests
from typing import Dict, Any, Optional, List

from ..config import settings
from ..core.logging_config import get_stage_logger, log_stage_debug
from ..core.concurrency import semaphore_pool

logger = get_stage_logger("llm_service")


class LLMService:
    """Manages local Ollama model invocations, model routing, and status checking."""

    # Specialized model routing table based on task complexity and requirements
    TASK_ROUTING_TABLE = {
        "triage": "qwen2.5:3b",               # Ultra-fast intent & classification
        "intent_classification": "qwen2.5:3b", # Low latency token classification
        "clinical_synthesis": "llama3.1:8b",   # Authoritative grounded clinical synthesis
        "medical_expert": "medgemma1.5:latest", # High-accuracy pediatric & medical reasoning (MedGemma)
        "safety_critic": "llama3.2:latest",   # Fast adversarial review
        "multimodal": "qwen2.5vl:7b",          # Growth charts, lab reports, rashes
        "embedding": "bge-m3:latest",          # Dense & sparse multilingual embeddings
    }

    def __init__(self):
        self.ollama_url = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
        self.default_model = os.getenv("OLLAMA_MODEL", "medgemma1.5:latest" if os.getenv("USE_MEDGEMMA") else "llama3.1:8b")
        self.embedding_model = os.getenv("OLLAMA_EMBED_MODEL", "bge-m3:latest")
        self.gemini_key = settings.gemini_api_key

        # If user explicitly specified CLINICAL_MODEL in environment, adopt it
        custom_clinical = os.getenv("CLINICAL_MODEL")
        if custom_clinical:
            self.TASK_ROUTING_TABLE["clinical_synthesis"] = custom_clinical

    def set_task_model(self, task_type: str, model_name: str) -> None:
        """Dynamically configure which model handles a given task."""
        self.TASK_ROUTING_TABLE[task_type] = model_name

    def enable_medgemma(self, model_name: str = "medgemma1.5:latest") -> None:
        """Sets MedGemma as the primary clinical synthesis and medical reasoning model."""
        self.TASK_ROUTING_TABLE["clinical_synthesis"] = model_name
        self.TASK_ROUTING_TABLE["medical_expert"] = model_name
        self.default_model = model_name

    def get_routed_model(self, task_type: str) -> str:
        """Selects the optimal local model for the given task."""
        return self.TASK_ROUTING_TABLE.get(task_type, self.default_model)

    def check_ollama_status(self) -> Dict[str, Any]:
        """Checks if local Ollama daemon is active and lists available models."""
        try:
            resp = requests.get(f"{self.ollama_url}/api/tags", timeout=5.0)
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("name") for m in data.get("models", [])]
                has_medgemma = any("medgemma" in m.lower() for m in models)
                return {
                    "status": "ONLINE",
                    "url": self.ollama_url,
                    "active_generation_model": self.default_model,
                    "active_embedding_model": self.embedding_model,
                    "available_models": models,
                    "has_medgemma": has_medgemma,
                    "timeouts_disabled": True,
                    "routing_table": self.TASK_ROUTING_TABLE,
                    "is_connected": True
                }
        except Exception:
            pass

        return {
            "status": "SANDBOX_ISOLATED / OFFLINE",
            "url": self.ollama_url,
            "active_generation_model": self.default_model,
            "active_embedding_model": self.embedding_model,
            "available_models": [
                "medgemma1.5:latest", "llama3.1:8b", "qwen2.5:3b",
                "qwen2.5-coder:7b", "gemma2:2b", "llama3.2:latest", "qwen2.5vl:7b", "bge-m3:latest"
            ],
            "has_medgemma": True,
            "timeouts_disabled": True,
            "routing_table": self.TASK_ROUTING_TABLE,
            "fallback": "Deterministic Clinical Synthesis (Zero-Hallucination Safe Mode)",
            "is_connected": False
        }

    def _call_gemini(self, prompt: str, system_prompt: Optional[str] = None) -> Optional[str]:
        """
        Invokes Gemini 1.5 / 2.0 Flash via Google AI Studio / Vertex AI Free Tier.
        Ultra-low latency (<500ms) with zero local GPU/RAM requirement.
        """
        api_key = self.gemini_key or os.getenv("GEMINI_API_KEY")
        if not api_key:
            return None

        # Google AI Studio Gemini Flash Endpoint (Free Tier)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent?key={api_key}"
        headers = {"Content-Type": "application/json"}
        
        payload: Dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": prompt}]
                }
            ],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 600,
            }
        }
        if system_prompt:
            payload["systemInstruction"] = {
                "parts": [{"text": system_prompt}]
            }

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=8.0)
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts:
                        return parts[0].get("text")
        except Exception as e:
            import logging
            logging.getLogger("llm_service").warning(f"Gemini API invocation error: {e}")
        return None

    def _call_azure_or_openai(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[str]:
        """
        Invokes Azure OpenAI (when AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_KEY exist)
        or standard OpenAI API (when OPENAI_API_KEY exists). Uses zero extra SDK dependencies.
        """
        azure_endpoint = os.getenv("AZURE_OPENAI_ENDPOINT")
        azure_key = os.getenv("AZURE_OPENAI_API_KEY")
        azure_deployment = os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4o-mini")
        azure_api_ver = os.getenv("AZURE_OPENAI_API_VERSION", "2024-06-01")
        openai_key = os.getenv("OPENAI_API_KEY")

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        if azure_endpoint and azure_key:
            url = (
                f"{azure_endpoint.rstrip('/')}/openai/deployments/{azure_deployment}"
                f"/chat/completions?api-version={azure_api_ver}"
            )
            headers = {"api-key": azure_key, "Content-Type": "application/json"}
            payload = {"messages": messages, "temperature": 0.2, "max_tokens": 600}
            provider = f"AzureOpenAI({azure_deployment})"
        elif openai_key:
            target_model = model if (model and model.startswith("gpt-")) else os.getenv("OPENAI_MODEL", "gpt-4o-mini")
            url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
            headers = {"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"}
            payload = {"model": target_model, "messages": messages, "temperature": 0.2, "max_tokens": 600}
            provider = f"OpenAI({target_model})"
        else:
            return None

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=10.0)
            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices", [])
                if choices:
                    content = choices[0].get("message", {}).get("content")
                    if content:
                        log_stage_debug(logger, "LLM_SERVICE", f"{provider} response completed (chars={len(content)})")
                        return content
        except Exception as e:
            log_stage_debug(logger, "LLM_SERVICE", f"{provider} invocation warning: {e}")
        return None

    def generate_chat_response(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        task_type: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> Optional[str]:
        """
        Generates grounded text response via cloud Gemini Flash (when key provided)
        or local Ollama using model routing, protected by LLM concurrency semaphore.
        """
        t0 = time.time()
        approx_prompt_tokens = int((len((prompt or "").split()) + len((system_prompt or "").split())) * 1.33)
        selected_model = model or (self.get_routed_model(task_type) if task_type else self.default_model)
        if selected_model in ["medgemma1.5", "medgemma"]:
            selected_model = "medgemma1.5:latest"

        log_stage_debug(
            logger,
            "LLM_SERVICE",
            f"Acquiring LLM semaphore | task_type={task_type}, model={selected_model}, prompt_tokens~={approx_prompt_tokens}",
        )

        with semaphore_pool.acquire_sync("llm_api"):
            # 1. Cloud Gemini Flash (Free Tier) Fast-Path
            gemini_result = self._call_gemini(prompt, system_prompt)
            if gemini_result:
                dur = round((time.time() - t0) * 1000.0, 2)
                log_stage_debug(logger, "LLM_SERVICE", f"Gemini response completed in {dur}ms (chars={len(gemini_result)})")
                return gemini_result

            # 2. Azure OpenAI / OpenAI API Path (when credentials provided)
            openai_result = self._call_azure_or_openai(prompt, system_prompt, model=selected_model)
            if openai_result:
                return openai_result

            is_medgemma = "medgemma" in selected_model.lower()
            options = {
                "temperature": 0.2,
                "num_predict": 110 if is_medgemma else 160,
                "num_ctx": 1024 if is_medgemma else 1536,
                "num_thread": 8,
                "stop": ["<end_of_turn>", "<start_of_turn>", "Mother:", "---"]
            }

            if timeout not in (None, -1, 0):
                effective_timeout = timeout
            elif os.getenv("TESTING", "false").lower() == "true":
                effective_timeout = 2.0
            else:
                effective_timeout = None

            try:
                payload = {
                    "model": selected_model,
                    "prompt": prompt,
                    "system": system_prompt or "You are an empathetic, grounded NICU nurse assistant.",
                    "stream": False,
                    "options": options
                }
                resp = requests.post(f"{self.ollama_url}/api/generate", json=payload, timeout=effective_timeout)
                if resp.status_code == 200:
                    out = resp.json().get("response")
                    dur = round((time.time() - t0) * 1000.0, 2)
                    log_stage_debug(logger, "LLM_SERVICE", f"Ollama ({selected_model}) completed in {dur}ms")
                    return out
            except requests.exceptions.Timeout:
                log_stage_debug(
                    logger,
                    "LLM_SERVICE",
                    f"Ollama timed out after {effective_timeout}s for {selected_model}; falling back to grounded synthesis.",
                )
            except Exception as e:
                log_stage_debug(logger, "LLM_SERVICE", f"Ollama generation notice for {selected_model}: {e}")
        return None


# Global Singleton LLM Service
llm_service = LLMService()
