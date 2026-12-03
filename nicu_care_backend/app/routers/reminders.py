"""
FastAPI Router for Interval Reminders and Multi-Channel Notifications.
Exposes endpoints to view/update contact preferences, trigger test reminders,
evaluate interval schedules, and inspect delivery audit history.
"""
from datetime import datetime, date, time
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, HTTPException, Query, Path
from pydantic import BaseModel, Field

from ..models.reminder import (
    NotificationPreferences,
    NotificationRecord,
    SendTestReminderRequest,
    SendTestReminderResponse,
    ReminderCategory,
    NotificationChannel,
    STANDARD_NEONATAL_MEDICATIONS
)
from ..models.care_log import FeedingEntry
from ..services.care_log_service import CareLogService
from ..services.notification_service import notification_service
from ..services.reminder_scheduler import reminder_scheduler
from ..core.async_jobs import async_job_manager
from ..core.logging_config import get_stage_logger, log_stage_debug

logger = get_stage_logger("reminders_router")

router = APIRouter(prefix="/api/v1/reminders", tags=["Reminders & Notifications"])

care_log_service = CareLogService()


class UpdateFeedTimeRequest(BaseModel):
    baby_id: str = "baby_liam_01"
    feed_time: str = Field(..., description="Time string e.g. '10:15 AM', '14:30', or ISO datetime")
    volume_ml: float = Field(default=50.0, gt=0, le=250)
    feed_type: str = "fortified_breast_milk"
    notes: Optional[str] = "Fed earlier than expected"


@router.get("/medications/catalog", response_model=List[Dict[str, str]])
def get_medication_catalog():
    """Returns standardized neonatologist-approved medication catalog for quick dropdown selection."""
    return STANDARD_NEONATAL_MEDICATIONS


@router.post("/update-feed-time")
def update_feed_time(req: UpdateFeedTimeRequest):
    """
    Allows parents to record an early or retroactive feed time.
    Immediately updates the baby's feeding timeline and recalculates next reminder countdown.
    """
    # Parse feed_time
    now = datetime.now()
    target_dt = now
    raw_str = req.feed_time.strip()

    try:
        if "T" in raw_str or "-" in raw_str:
            target_dt = datetime.fromisoformat(raw_str.replace("Z", ""))
        elif "AM" in raw_str.upper() or "PM" in raw_str.upper():
            parsed_t = datetime.strptime(raw_str, "%I:%M %p").time()
            target_dt = datetime.combine(now.date(), parsed_t)
        elif ":" in raw_str:
            parts = raw_str.split(":")
            target_dt = datetime.combine(now.date(), time(int(parts[0]), int(parts[1])))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid time format: {req.feed_time}. Use 'HH:MM AM/PM' or ISO datetime.")

    entry = FeedingEntry(
        baby_id=req.baby_id,
        timestamp=target_dt,
        volume_ml=req.volume_ml,
        feed_type=req.feed_type,
        notes=req.notes or "Feed time updated by caregiver"
    )

    logged = care_log_service.log_feed(entry)

    # Clear active feeding dispatch lock so countdown and next cron align with newly updated feed
    reminder_scheduler.clear_throttle_for_baby(req.baby_id, category_prefix="FEEDING")

    # Resolve preferences cleanly by baby_id (not user_id)
    prefs = notification_service.get_preferences_for_baby(req.baby_id)
    interval = getattr(prefs, "feeding_interval_hours", 3.0)
    from datetime import timedelta
    next_due_dt = target_dt + timedelta(hours=interval)
    log_stage_debug(
        logger,
        "REMINDERS_API",
        f"Early feed recorded at {target_dt.strftime('%I:%M %p')}; interval={interval}h -> next_due={next_due_dt.strftime('%I:%M %p')}",
        baby_id=req.baby_id,
    )

    return {
        "status": "SUCCESS",
        "entry_id": logged.entry_id,
        "baby_id": req.baby_id,
        "recorded_feed_time": target_dt.strftime("%Y-%m-%d %I:%M %p"),
        "volume_ml": logged.volume_ml,
        "active_interval_hours": interval,
        "next_feed_due": next_due_dt.strftime("%I:%M %p"),
        "minutes_until_next_feed": max(0, int((next_due_dt - now).total_seconds() / 60))
    }


@router.get("/preferences/{user_id}", response_model=NotificationPreferences)
def get_preferences(user_id: str = Path(..., description="User ID, e.g. usr_mother_01")):
    """Retrieves registered email, phone number, and reminder intervals."""
    return notification_service.get_preferences(user_id)


@router.put("/preferences/{user_id}", response_model=NotificationPreferences)
def update_preferences(user_id: str, prefs: NotificationPreferences):
    """Updates registered email address, mobile number, feeding interval, medication schedules, and resets throttles."""
    if prefs.user_id != user_id:
        prefs.user_id = user_id
    saved = notification_service.update_preferences(prefs)
    # Reset interval throttle locks so new chosen frequency & medicine schedule take effect immediately
    reminder_scheduler.clear_throttle_for_baby(saved.baby_id)
    log_stage_debug(
        logger,
        "REMINDERS_API",
        f"Preferences updated for user={user_id}: interval={saved.feeding_interval_hours}h, meds={len(saved.scheduled_medications)}",
        baby_id=saved.baby_id,
    )
    return saved


@router.post("/send-test", response_model=SendTestReminderResponse)
def send_test_reminder(req: SendTestReminderRequest):
    """
    Triggers an immediate test notification via Email and/or SMS
    to verify parent contact delivery and show template previews.
    """
    rec = notification_service.send_notification(
        category=req.category,
        baby_id=req.baby_id,
        user_id=req.user_id,
        channel=req.channel,
        recipient_email=req.recipient_email,
        recipient_phone=req.recipient_phone,
        baby_name=req.baby_name,
        details={
            "custom_note": req.custom_note,
            "target_volume_ml": req.target_volume_ml or 50.0,
            "feeding_volume_range": req.feeding_volume_range or "45-54 mL"
        }
    )

    meta = rec.metadata or {}
    return SendTestReminderResponse(
        success=rec.status != "FAILED",
        notification_id=rec.id,
        category=rec.category.value,
        channel=rec.channel.value,
        email_status=meta.get("email_delivery", "N/A"),
        sms_status=meta.get("sms_delivery", "N/A"),
        recipient_email=rec.recipient_email or "None",
        recipient_phone=rec.recipient_phone or "None",
        preview_sms=rec.message_sms,
        preview_html=rec.message_html,
        timestamp=rec.timestamp
    )


@router.post("/trigger-check")
def trigger_interval_check(baby_id: Optional[str] = Query(None, description="Optional baby ID. If omitted, checks all active registered babies.")):
    """Immediately evaluates interval timers (feeding, KMC, medications, sterilization, well-being) and dispatches any overdue alerts."""
    return reminder_scheduler.trigger_check_now(baby_id=baby_id)


@router.post("/trigger-check-async", status_code=202)
async def trigger_interval_check_async(baby_id: Optional[str] = Query(None, description="Optional baby ID.")):
    """Non-blocking FastAPI async job submission for cron interval sweeps (returns 202 + job_id)."""
    return await async_job_manager.submit("reminder_cron_sweep", reminder_scheduler.trigger_check_now, baby_id)


@router.get("/history/{baby_id}", response_model=List[NotificationRecord])
def get_notification_history(baby_id: str, limit: int = Query(50, ge=1, le=200)):
    """Retrieves delivery audit history of all sent/simulated reminders for the given baby."""
    return notification_service.get_history(baby_id=baby_id, limit=limit)


@router.get("/status")
def get_scheduler_status():
    """Returns background reminder worker status, check frequency, and dispatch metrics."""
    sched_status = reminder_scheduler.get_status()
    notif_stats = notification_service.get_stats()
    return {
        "scheduler": sched_status,
        "delivery_stats": notif_stats
    }
