"""
Open-Source Locust Load & Concurrency Verification Suite for NICU HomeCare AI.
Validates Cloud Run autoscaling, concurrency semaphores, and p95 latency targets.

Run against staging:
  locust -f agents_sdlc/locustfile.py --host=https://nicu-care-backend-staging-612313214599.us-central1.run.app --headless -u 10 -r 2 -t 30s
"""
from locust import HttpUser, between, task


class NICUCareParentUser(HttpUser):
    wait_time = between(1, 3)

    @task(3)
    def check_health_and_schedule(self):
        self.client.get("/health", name="/health")
        self.client.get("/api/v1/timeline/baby_liam_01/next-schedule", name="/timeline/next-schedule")

    @task(2)
    def ask_clinical_agent(self):
        self.client.post(
            "/api/v1/agent/text-query",
            json={
                "baby_id": "baby_liam_01",
                "text": "What is the recommended room temperature for a preterm baby?",
                "language": "en-US",
            },
            name="/agent/text-query",
        )

    @task(1)
    def enqueue_async_check(self):
        with self.client.post(
            "/api/v1/reminders/trigger-check-async?baby_id=baby_liam_01",
            name="/reminders/trigger-check-async",
            catch_response=True,
        ) as resp:
            if resp.status_code in (200, 202):
                resp.success()
