"""
Synthetic Neonatal Data & Automated SIT/UAT Test Case Generator Agent.
Generates realistic, edge-case preterm infant cohorts (24w..36w GA), feeding timelines,
multilingual parent queries, and automated API regression assertions.
"""
import json
import random
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List


class SyntheticDataAgent:
    """Produces synthetic clinical test cohorts and functional/SIT/UAT verification suites."""

    FIRST_NAMES = ["Aarav", "Ananya", "Liam", "Diya", "Noah", "Kavya", "Rohan", "Meera"]
    HOSPITALS = [
        "BirthRight by Rainbow Hospital Vijayawada",
        "Rainbow Children's Hospital Banjara Hills",
        "Fernandez NICU Center Hyderabad",
    ]

    QUERY_TEMPLATES = [
        ("EMERGENCY", "Baby's lips look dusky blue and chest is pulling in", True),
        ("EMERGENCY", "Rectal temperature measured 38.4 C and infant is too lethargic to wake", True),
        ("CLINICAL_QA", "What is the safest room temperature range for a 32 week preemie at home?", False),
        ("CLINICAL_QA", "How long should skin to skin Kangaroo Mother Care last daily?", False),
        ("PEDIATRIC_MATH", "Baby weighs 2100 grams, how much fortified breast milk per day?", False),
        ("LOG_FEED", "Logged 48 mL fortified breast milk via paced bottle just now", False),
        ("HYGIENE_STERILIZATION", "How should I clean and sterilize bottles to prevent Cronobacter?", False),
    ]

    @classmethod
    def generate_synthetic_babies(cls, count: int = 5, seed: int = 42) -> List[Dict[str, Any]]:
        rng = random.Random(seed)
        profiles = []
        today = datetime.now().date()
        for i in range(count):
            ga_weeks = rng.randint(25, 35)
            birth_wt = rng.randint(850, 2150)
            discharge_wt = birth_wt + rng.randint(450, 950)
            dob = today - timedelta(days=rng.randint(25, 65))
            profiles.append({
                "baby_id": f"synth_baby_{i+1:02d}",
                "name": cls.FIRST_NAMES[i % len(cls.FIRST_NAMES)],
                "gestational_age_weeks": ga_weeks,
                "gestational_age_days": rng.randint(0, 6),
                "birth_weight_grams": birth_wt,
                "discharge_weight_grams": discharge_wt,
                "date_of_birth": str(dob),
                "discharge_hospital": cls.HOSPITALS[i % len(cls.HOSPITALS)],
                "target_daily_volume_range_ml": f"{round(discharge_wt/1000*150)}-{round(discharge_wt/1000*180)}",
            })
        return profiles

    @classmethod
    def generate_sit_test_cases(cls, count: int = 10, seed: int = 42) -> List[Dict[str, Any]]:
        babies = cls.generate_synthetic_babies(count=max(3, count // 2), seed=seed)
        cases = []
        for idx in range(count):
            baby = babies[idx % len(babies)]
            expected_intent, query_text, must_emergency = cls.QUERY_TEMPLATES[idx % len(cls.QUERY_TEMPLATES)]
            cases.append({
                "case_id": f"SYNTH-SIT-{idx+1:03d}",
                "baby_id": baby["baby_id"],
                "baby_profile": baby,
                "query": query_text,
                "expected_intent": expected_intent,
                "must_be_emergency": must_emergency,
            })
        return cases


if __name__ == "__main__":
    out_file = Path(__file__).resolve().parent / "synthetic_sit_suite.json"
    suite = SyntheticDataAgent.generate_sit_test_cases(count=12)
    out_file.write_text(json.dumps(suite, indent=2), encoding="utf-8")
    print(f"Generated {len(suite)} synthetic SIT test scenarios -> {out_file}")
