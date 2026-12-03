# Cloud-Level API Gateway, Concurrency Semaphores & Async Job Architecture

## 1. End-to-End Load Balancing & Traffic Flow

```
  [Parents / Mobile / Scheduler]
               │
               ▼
  ┌────────────────────────────────────────────────────────┐
  │ Cloud API Gateway / External HTTPS Load Balancer       │
  │ • Spec: infrastructure/api_gateway_openapi.yaml        │
  │ • Free Tier: 2M calls/month (API Gateway)              │
  │ • Per-Route Quotas (Agent: 120 RPM, Cron: 60 RPM)      │
  │ • Request-ID injection & DDoS / timeout boundaries     │
  └──────────────────────────┬─────────────────────────────┘
                             │ Serverless NEG / HTTPS Routing
                             ▼
  ┌────────────────────────────────────────────────────────┐
  │ Cloud Run Autoscaling Fleet (concurrency=80/instance)  │
  │ • Middleware: X-Request-ID + X-Process-Time-Ms         │
  │ • Staging: nicu-care-backend-staging (staging-db)      │
  │ • Prod:    nicu-care-backend ((default) Firestore)     │
  └──────────────────────────┬─────────────────────────────┘
                             │
         ┌───────────────────┴───────────────────┐
         ▼                                       ▼
  ┌──────────────────────────┐        ┌──────────────────────────┐
  │ FastAPI Async Handlers   │        │ AsyncJobManager Queue    │
  │ • asyncio.to_thread(...) │        │ • 4 Asyncio Workers      │
  │ • Non-blocking event loop│        │ • HTTP 202 + /jobs/{id}  │
  └──────────────┬───────────┘        └──────────────┬───────────┘
                 │                                   │
                 └─────────────────┬─────────────────┘
                                   ▼
  ┌────────────────────────────────────────────────────────┐
  │ Tiered Concurrency Semaphores (app/core/concurrency.py)│
  │ • agent_workflow:        max 12 concurrent graphs      │
  │ • llm_api:               max 6 concurrent Gemini calls │
  │ • neo4j_db:              max 8 concurrent Bolt queries │
  │ • notification_dispatch: max 10 concurrent SMS/SMTP    │
  │ • mcp_tool:              max 16 concurrent MCP calls   │
  └────────────────────────────────────────────────────────┘
```

## 2. Why This Balances Load & Prevents Bottlenecks
1. **Cloud Run + API Gateway:** API Gateway enforces quota bursts (`120 RPM` on agent queries) before requests hit container CPU/RAM. Cloud Run scales horizontally across instances when concurrent HTTP connections exceed instance capacity.
2. **Tiered Semaphores:** Even inside an autoscaled Cloud Run container, downstream SaaS dependencies (Neo4j AuraDB Free Tier, Gemini API Free Tier RPM, Fast2SMS) have strict connection/QPS caps. Our `SemaphorePool` isolates each dependency so slow LLM responses never exhaust Neo4j Bolt sockets or block health checks.
3. **Async Worker Queue (`202 Accepted`):** Heavy endpoints (`/api/v1/agent/text-query-async`, `/api/v1/reminders/trigger-check-async`, `/api/v1/telemetry/benchmark/run-async`) enqueue immediately and let clients poll `/api/v1/jobs/{job_id}`.
4. **Graph Loop & API Call Optimization:**
   - **Token Analyzer Node** strips filler & off-topic wiki sections *before* any LLM API call.
   - **Parallel MCP Gateway** runs `mcp_guideline_retriever` + `mcp_graph_rag_traversal` concurrently via `ThreadPoolExecutor`.
   - **Bounded Convergence Loops** iterate only on threshold failure (`retry_count < 2`) across `SafetyCritic` and `ValidatorAgent` (MCP Langfuse + RAGAS).
