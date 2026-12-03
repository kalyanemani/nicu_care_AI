"""
Autonomous Regular-Interval Reminder Scheduler for NICU HomeCare AI.
Monitors care timelines, feeding intervals, KMC sessions, post-feed sterilization,
maternal rest/well-being, and user-chosen medication times with Firestore deduplication,
local timezone awareness (e.g. Asia/Kolkata), and stage debug logging.
"""
import threading
import re
from datetime import datetime, timedelta, timezone, time as dt_time
from typing import Dict, Any, Optional, Tuple

from .notification_service import notification_service
from .care_log_service import CareLogService
from .timeline_service import TimelineService
from ..models.reminder import ReminderCategory, NotificationChannel
from ..core.logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("reminder_scheduler")


def _resolve_tz(tz_name: str = "Asia/Kolkata") -> timezone:
    """Resolves IANA timezone with safe fallback when system tzdata is missing (e.g. Windows)."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:
        tz_lower = (tz_name or "").lower()
        if "kolkata" in tz_lower or "calcutta" in tz_lower or "ist" in tz_lower:
            return timezone(timedelta(hours=5, minutes=30))
        return timezone.utc


def local_now_naive(tz_name: str = "Asia/Kolkata") -> datetime:
    """Returns current wall-clock time in caregiver's timezone as a naive datetime."""
    utc_now = datetime.now(timezone.utc)
    return utc_now.astimezone(_resolve_tz(tz_name)).replace(tzinfo=None)


def parse_flexible_time(time_str: str) -> Optional[dt_time]:
    """
    Parses flexible medication schedule strings:
    - '10:00 AM', '10:00AM', '9:30 pm', '09:30 PM'
    - '22:00', '09:30', '9:05'
    """
    if not time_str:
        return None
    s = re.sub(r"\s+", " ", str(time_str).strip().upper())
    # Normalize "10:00AM" -> "10:00 AM"
    s = re.sub(r"(\d)(AM|PM)$", r"\1 \2", s)
    for fmt in ("%I:%M %p", "%H:%M", "%I %p"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            continue
    return None


class ReminderScheduler:
    """Background worker that continuously evaluates interval schedules and dispatches reminders."""

    def __init__(self, check_interval_seconds: int = 60):
        self.check_interval_seconds = check_interval_seconds
        self.care_log_service = CareLogService()
        self.timeline_service = TimelineService()
        self.is_running = False
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self.last_check_time: Optional[datetime] = None
        self.check_count = 0
        self.last_dispatched: Dict[str, datetime] = {}

    def _load_dispatch_state(self) -> None:
        """Hydrates cross-instance dispatch deduplication locks from Firestore if connected."""
        try:
            from .firestore_service import firestore_service
            if firestore_service.is_connected:
                raw_state = firestore_service.get_scheduler_dispatch_state()
                for k, ts_str in raw_state.items():
                    try:
                        parsed = datetime.fromisoformat(ts_str)
                        if k not in self.last_dispatched or parsed > self.last_dispatched[k]:
                            self.last_dispatched[k] = parsed
                    except Exception:
                        pass
        except Exception as e:
            log_stage_debug(logger, "REMINDER_SCHEDULER", f"Firestore state load notice: {e}")

    def _persist_dispatch_state(self) -> None:
        """Persists dispatch deduplication locks to Firestore across Cloud Run instances."""
        try:
            from .firestore_service import firestore_service
            if firestore_service.is_connected:
                serialized = {k: v.isoformat() for k, v in self.last_dispatched.items()}
                firestore_service.save_scheduler_dispatch_state(serialized)
        except Exception as e:
            log_stage_debug(logger, "REMINDER_SCHEDULER", f"Firestore state save notice: {e}")

    def clear_throttle_for_baby(self, baby_id: str, category_prefix: Optional[str] = None) -> None:
        """
        Resets dispatch throttle locks for a baby when user updates reminder frequency,
        edits medicine schedule times, or logs a new feed. Ensures chosen timings run immediately.
        """
        self._load_dispatch_state()
        prefix = f"{baby_id}_{category_prefix}" if category_prefix else f"{baby_id}_"
        keys_to_remove = [k for k in list(self.last_dispatched.keys()) if k.startswith(prefix)]
        for k in keys_to_remove:
            self.last_dispatched.pop(k, None)
        if keys_to_remove:
            log_stage_debug(
                logger,
                "REMINDER_SCHEDULER",
                f"Cleared {len(keys_to_remove)} dispatch lock(s) for baby={baby_id} prefix={prefix}",
                baby_id=baby_id,
            )
            self._persist_dispatch_state()

    def start(self) -> None:
        """Starts the background evaluation thread."""
        if self.is_running:
            return
        self.is_running = True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="NICUReminderScheduler")
        self._thread.start()
        log_stage_debug(logger, "REMINDER_SCHEDULER", f"Background scheduler started (interval={self.check_interval_seconds}s)")

    def stop(self) -> None:
        """Stops the background evaluation thread."""
        if not self.is_running:
            return
        self.is_running = False
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        log_stage_debug(logger, "REMINDER_SCHEDULER", "Background scheduler stopped")

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.evaluate_schedules()
            except Exception as e:
                log_stage_debug(logger, "REMINDER_SCHEDULER", f"Error in reminder loop: {e}")
            self._stop_event.wait(self.check_interval_seconds)

    def evaluate_schedules(self, force_baby_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Evaluates interval rules for active babies across all registered users/preferences:
        1. Feeding interval: triggers reliably at exact chosen feeding_interval_hours
        2. KMC interval: triggers when remaining_hours > 0 and elapsed >= kmc_interval_hours
        3. Post-feed sterilization & cleaning: delay_mins .. delay_mins + 45 post-feed
        4. Maternal rest & well-being checks
        5. Scheduled medications: timezone-aware flexible time matching (triggered within 0..15m window)
        """
        self._load_dispatch_state()
        now_utc_local_default = local_now_naive("Asia/Kolkata")
        self.last_check_time = now_utc_local_default
        self.check_count += 1
        dispatched_events = []

        # Discover active targets across BOTH Auth users AND NotificationPreferences
        from .auth_service import auth_service
        all_users = auth_service.get_all_users()
        all_prefs = notification_service.get_all_preferences()

        target_map: Dict[Tuple[str, str], str] = {}  # baby_id -> preferred user_id

        if force_baby_id:
            pref = notification_service.get_preferences_for_baby(force_baby_id)
            target_map[force_baby_id] = pref.user_id
        else:
            for u in all_users.values():
                uid = u.get("id", "usr_mother_01")
                for bid in (u.get("assigned_baby_ids") or []):
                    target_map[bid] = uid
            for uid, p in all_prefs.items():
                if p.baby_id and p.baby_id not in target_map:
                    target_map[p.baby_id] = uid
            if not target_map:
                target_map["baby_liam_01"] = "usr_mother_01"

        log_stage_debug(
            logger,
            "REMINDER_SCHEDULER",
            f"Check #{self.check_count}: evaluating {len(target_map)} baby target(s)",
            data={"targets": target_map},
        )

        for baby_id, fallback_uid in target_map.items():
            prefs = notification_service.get_preferences_for_baby(baby_id, fallback_user_id=fallback_uid)
            if not (prefs.email_enabled or prefs.sms_enabled):
                log_stage_debug(logger, "REMINDER_SCHEDULER", "Both email & SMS disabled; skipping baby", baby_id=baby_id)
                continue

            now = local_now_naive(getattr(prefs, "timezone", "Asia/Kolkata"))

            # ── 1. Feeding Interval Check ────────────────────────────────────
            feed_interval = float(getattr(prefs, "feeding_interval_hours", 3.0) or 3.0)
            recent_feeds = self.care_log_service.get_feeds(baby_id, since_hours=24)
            needs_feed_reminder = False
            hours_since_feed = 999.0
            last_feed_time_str = "None recorded today"

            if recent_feeds:
                latest_feed = max(recent_feeds, key=lambda f: f.timestamp)
                last_feed_time_str = latest_feed.timestamp.strftime("%I:%M %p")
                hours_since_feed = (now - latest_feed.timestamp).total_seconds() / 3600.0
                if hours_since_feed >= feed_interval:
                    needs_feed_reminder = True
            else:
                needs_feed_reminder = True

            # Scale throttle to 90% of chosen feed_interval (min 5 mins) so exact chosen interval triggers properly
            feed_throttle_key = f"{baby_id}_FEEDING"
            last_feed_notif = self.last_dispatched.get(feed_throttle_key)
            throttle_seconds = max(300, int(feed_interval * 3600 * 0.90))
            secs_since_notif = (now - last_feed_notif).total_seconds() if last_feed_notif else 999999
            vol_range = getattr(prefs, "feeding_volume_range", None) or f"{getattr(prefs, 'target_volume_ml', 50):.0f} mL"

            log_stage_debug(
                logger,
                "REMINDER_SCHEDULER",
                f"Feed check: interval={feed_interval}h, hours_since_feed={hours_since_feed:.2f}h, due={needs_feed_reminder}, throttle={throttle_seconds}s, secs_since_last_notif={secs_since_notif:.0f}s",
                baby_id=baby_id,
            )

            if needs_feed_reminder and secs_since_notif >= throttle_seconds:
                rec = notification_service.send_notification(
                    category=ReminderCategory.FEEDING,
                    baby_id=baby_id,
                    user_id=prefs.user_id,
                    channel=NotificationChannel.BOTH,
                    details={
                        "target_volume_ml": getattr(prefs, "target_volume_ml", 50.0),
                        "feeding_volume_range": vol_range,
                        "last_feed_time": last_feed_time_str
                    }
                )
                self.last_dispatched[feed_throttle_key] = now
                dispatched_events.append({
                    "baby_id": baby_id,
                    "category": "FEEDING",
                    "notification_id": rec.id,
                    "reason": f"Feed interval ({feed_interval}h) elapsed with target {vol_range}"
                })

            # ── 2. Kangaroo Mother Care (KMC) Interval Check ─────────────────
            kmc_interval = float(getattr(prefs, "kmc_interval_hours", 3.0) or 3.0)
            kmc_summary = self.timeline_service.get_daily_kmc_summary(baby_id)
            recent_kmc = self.timeline_service.get_kmc_sessions(baby_id)
            needs_kmc_reminder = False
            last_kmc_time_str = "None today"

            if recent_kmc:
                latest_kmc = max(recent_kmc, key=lambda k: k.timestamp)
                last_kmc_time_str = latest_kmc.timestamp.strftime("%I:%M %p")
                hours_since_kmc = (now - latest_kmc.timestamp).total_seconds() / 3600.0
                if hours_since_kmc >= kmc_interval and kmc_summary.get("remaining_hours", 0) > 0:
                    needs_kmc_reminder = True
            elif kmc_summary.get("remaining_hours", 0) > 0:
                needs_kmc_reminder = True

            kmc_throttle_key = f"{baby_id}_KMC"
            last_kmc_notif = self.last_dispatched.get(kmc_throttle_key)
            kmc_throttle_seconds = max(300, int(kmc_interval * 3600 * 0.90))

            if needs_kmc_reminder and (not last_kmc_notif or (now - last_kmc_notif).total_seconds() >= kmc_throttle_seconds):
                rec = notification_service.send_notification(
                    category=ReminderCategory.KMC_SESSION,
                    baby_id=baby_id,
                    user_id=prefs.user_id,
                    channel=NotificationChannel.BOTH,
                    details={
                        "target_minutes": 60,
                        "last_kmc_time": last_kmc_time_str,
                        "remaining_hours": kmc_summary.get("remaining_hours", 2.0)
                    }
                )
                self.last_dispatched[kmc_throttle_key] = now
                dispatched_events.append({
                    "baby_id": baby_id,
                    "category": "KMC_SESSION",
                    "notification_id": rec.id,
                    "reason": f"KMC interval ({kmc_interval}h) elapsed (Last session: {last_kmc_time_str})"
                })

            # ── 3. Post-Feed Sterilization & Hygiene Check ──────────────────
            if getattr(prefs, "post_feed_sterilization_enabled", True) and recent_feeds:
                latest_feed = max(recent_feeds, key=lambda f: f.timestamp)
                mins_since_feed = (now - latest_feed.timestamp).total_seconds() / 60.0
                delay_mins = getattr(prefs, "post_feed_sterilization_delay_minutes", 25)
                steril_throttle_key = f"{baby_id}_STERIL_{latest_feed.timestamp.strftime('%Y%m%d_%H%M')}"
                if (delay_mins <= mins_since_feed <= (delay_mins + 45)) and (steril_throttle_key not in self.last_dispatched):
                    rec = notification_service.send_notification(
                        category=ReminderCategory.STERILIZATION,
                        baby_id=baby_id,
                        user_id=prefs.user_id,
                        channel=NotificationChannel.BOTH,
                        details={
                            "feed_time": latest_feed.timestamp.strftime("%I:%M %p"),
                            "clean_target": "Disassemble, wash in warm soapy water, and steam sterilize bottles & nipples"
                        }
                    )
                    self.last_dispatched[steril_throttle_key] = now
                    dispatched_events.append({
                        "baby_id": baby_id,
                        "category": "STERILIZATION",
                        "notification_id": rec.id,
                        "reason": f"Post-feed sterilization reminder triggered ({int(mins_since_feed)}m post-feed)"
                    })

            # ── 4. Maternal Rest & Well-Being Schedule ───────────────────────
            if getattr(prefs, "maternal_wellbeing_enabled", True):
                sleep_interval_hrs = getattr(prefs, "maternal_sleep_reminder_hours", 3.0)
                mom_throttle_key = f"{baby_id}_MOM_WELLBEING"
                last_mom_notif = self.last_dispatched.get(mom_throttle_key)
                mom_throttle_secs = max(900, int(sleep_interval_hrs * 3600 * 0.85))
                if not last_mom_notif or (now - last_mom_notif).total_seconds() >= mom_throttle_secs:
                    rec = notification_service.send_notification(
                        category=ReminderCategory.MATERNAL_WELLBEING,
                        baby_id=baby_id,
                        user_id=prefs.user_id,
                        channel=NotificationChannel.BOTH,
                        details={
                            "rest_target": "45-60 min restorative rest window & 250 mL hydration",
                            "interval_hours": sleep_interval_hrs
                        }
                    )
                    self.last_dispatched[mom_throttle_key] = now
                    dispatched_events.append({
                        "baby_id": baby_id,
                        "category": "MATERNAL_WELLBEING",
                        "notification_id": rec.id,
                        "reason": f"Maternal well-being & rest window check ({sleep_interval_hrs}h interval)"
                    })

            # ── 5. Scheduled Medication Routine Check (Timezone & Window Aware) ──
            if prefs.medication_reminder_enabled:
                meds_to_check = []
                scheduled_meds = getattr(prefs, "scheduled_medications", None) or []
                for med in scheduled_meds:
                    med_dict = med if isinstance(med, dict) else med.model_dump()
                    if med_dict.get("is_active", True):
                        meds_to_check.append({
                            "id": str(med_dict.get("id", med_dict.get("schedule_time", "med"))),
                            "name": med_dict.get("name", "Vitamin D3 Drops (400 IU)"),
                            "dose": med_dict.get("dose", "1.0 mL oral syringe"),
                            "schedule_time": med_dict.get("schedule_time", "10:00 AM"),
                        })

                if not meds_to_check:
                    for med_time in (prefs.medication_times or []):
                        meds_to_check.append({
                            "id": med_time,
                            "name": "Vitamin D3 Drops (400 IU)",
                            "dose": "1.0 mL oral syringe",
                            "schedule_time": med_time,
                        })

                now_mins = now.hour * 60 + now.minute
                for med_item in meds_to_check:
                    med_time = str(med_item["schedule_time"]).strip()
                    t_parsed = parse_flexible_time(med_time)
                    if not t_parsed:
                        log_stage_debug(
                            logger,
                            "REMINDER_SCHEDULER",
                            f"Could not parse medication schedule time '{med_time}' for '{med_item['name']}'",
                            baby_id=baby_id,
                        )
                        continue

                    target_mins = t_parsed.hour * 60 + t_parsed.minute
                    diff_mins = now_mins - target_mins  # >= 0 means scheduled time has arrived

                    # Trigger cleanly if within [0, +15] mins of chosen time (so 2-5 min cron never skips it),
                    # or 1 minute early anticipation (-1 <= diff <= 15). Key includes schedule_time so edits re-arm.
                    med_throttle_key = f"{baby_id}_MED_{now.strftime('%Y-%m-%d')}_{med_item['id']}_{t_parsed.strftime('%H%M')}"
                    log_stage_debug(
                        logger,
                        "REMINDER_SCHEDULER",
                        f"Med check '{med_item['name']}' @ {med_time} (now={now.strftime('%H:%M')}, diff={diff_mins}m, already_sent={med_throttle_key in self.last_dispatched})",
                        baby_id=baby_id,
                    )

                    if (-1 <= diff_mins <= 15) and (med_throttle_key not in self.last_dispatched):
                        rec = notification_service.send_notification(
                            category=ReminderCategory.MEDICATION,
                            baby_id=baby_id,
                            user_id=prefs.user_id,
                            channel=NotificationChannel.BOTH,
                            details={"med_name": med_item["name"], "dose": med_item["dose"]}
                        )
                        self.last_dispatched[med_throttle_key] = now
                        dispatched_events.append({
                            "baby_id": baby_id,
                            "category": "MEDICATION",
                            "notification_id": rec.id,
                            "reason": f"Scheduled medication '{med_item['name']}' chosen time {med_time} reached (local={now.strftime('%I:%M %p')})"
                        })

        self._persist_dispatch_state()
        return {
            "status": "EVALUATED",
            "timestamp": now_utc_local_default.strftime("%Y-%m-%d %H:%M:%S"),
            "check_count": self.check_count,
            "targets_evaluated": len(target_map),
            "dispatched_count": len(dispatched_events),
            "dispatched_events": dispatched_events
        }

    def trigger_check_now(self, baby_id: Optional[str] = None) -> Dict[str, Any]:
        """Manually triggers an immediate interval schedule evaluation."""
        return self.evaluate_schedules(force_baby_id=baby_id)

    def get_status(self) -> Dict[str, Any]:
        """Returns scheduler operational health and configuration."""
        prefs = notification_service.get_preferences("usr_mother_01")
        return {
            "is_running": self.is_running,
            "check_interval_seconds": self.check_interval_seconds,
            "last_check_time": self.last_check_time.strftime("%Y-%m-%d %H:%M:%S") if self.last_check_time else "Never",
            "total_evaluations": self.check_count,
            "active_feeding_interval_hours": prefs.feeding_interval_hours,
            "registered_email": prefs.email,
            "registered_phone": prefs.phone_number,
            "channels_active": {
                "email": prefs.email_enabled,
                "sms": prefs.sms_enabled
            },
            "last_dispatched": {k: v.strftime("%I:%M %p") for k, v in self.last_dispatched.items()}
        }


# Global Singleton Scheduler
reminder_scheduler = ReminderScheduler(check_interval_seconds=60)
