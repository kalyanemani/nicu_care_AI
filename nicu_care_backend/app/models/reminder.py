"""
Reminder and Notification Models for NICU HomeCare AI.
Defines notification channels, preferences, delivery audit logs, and trigger payloads.
"""
from enum import Enum
from typing import List, Dict, Any, Optional
from datetime import datetime
from pydantic import BaseModel, EmailStr, Field


class NotificationChannel(str, Enum):
    EMAIL = "email"
    SMS = "sms"
    BOTH = "both"


class ReminderCategory(str, Enum):
    FEEDING = "FEEDING"
    KMC = "KMC_SESSION"
    KMC_SESSION = "KMC_SESSION"
    MEDICATION = "MEDICATION"
    STERILIZATION = "STERILIZATION"
    MATERNAL_WELLBEING = "MATERNAL_WELLBEING"
    HYGIENE = "HYGIENE"
    MILESTONE = "MILESTONE"
    SYSTEM_TEST = "SYSTEM_TEST"


class NotificationStatus(str, Enum):
    SENT = "SENT"
    SIMULATED = "SIMULATED"
    FAILED = "FAILED"


class ScheduledMedicationItem(BaseModel):
    id: str = Field(default_factory=lambda: f"med_{datetime.now().strftime('%M%S')}")
    name: str = "Vitamin D3 Drops (400 IU)"
    dose: str = "1.0 mL oral syringe"
    schedule_time: str = "10:00 AM" # e.g. "10:00 AM", "06:00 PM"
    instructions: Optional[str] = "Administer slowly via oral syringe between feeds"
    is_active: bool = True


STANDARD_NEONATAL_MEDICATIONS: List[Dict[str, str]] = [
    {"name": "Vitamin D3 Drops (400 IU)", "standard_dose": "1.0 mL oral syringe", "frequency": "Once daily"},
    {"name": "Iron Supplement Drops (Ferrous Ascorbate)", "standard_dose": "0.5 mL oral syringe", "frequency": "Twice daily"},
    {"name": "Multivitamin & Zinc Pediatric Drops", "standard_dose": "0.5 mL oral syringe", "frequency": "Once daily"},
    {"name": "Calcium & Phosphate Suspension", "standard_dose": "1.5 mL oral syringe", "frequency": "Twice daily"},
    {"name": "Probiotic Drops (L. reuteri)", "standard_dose": "5 drops directly into mouth", "frequency": "Once daily"},
    {"name": "Saline Nasal Drops (0.9% Sterile)", "standard_dose": "1-2 drops per nostril before feeds", "frequency": "As needed"},
    {"name": "Caffeine Citrate Solution (10 mg/mL)", "standard_dose": "As prescribed by neonatologist", "frequency": "Once daily"},
    {"name": "Paracetamol Infant Drops (100 mg/mL)", "standard_dose": "Pediatrician SOS fever guidance", "frequency": "Every 6-8 hrs SOS"},
]


class NotificationPreferences(BaseModel):
    user_id: str = "usr_mother_01"
    baby_id: str = "baby_liam_01"
    email: EmailStr = "mother_liam@example.com"
    phone_number: str = "+919876543210"
    email_enabled: bool = True
    sms_enabled: bool = True
    feeding_interval_hours: float = Field(default=3.0, ge=0.25, le=8.0, description="Interval between feeds in hours (supports 0.25h, 0.5h, 1.0h hourly alerts up to 8.0h)")
    timezone: str = Field(default="Asia/Kolkata", description="Caregiver local IANA timezone for accurate medication & cron triggers")
    feeding_volume_range: str = Field(default="45-54 mL", description="Configured feeding volume range or manual volume target")
    target_volume_ml: float = Field(default=50.0, description="Manual or baseline volume in mL")
    kmc_interval_hours: float = Field(default=4.0, ge=1.0, le=12.0, description="Interval between Kangaroo Mother Care sessions")
    medication_reminder_enabled: bool = True
    medication_times: List[str] = Field(default_factory=lambda: ["10:00 AM", "06:00 PM"])
    scheduled_medications: List[ScheduledMedicationItem] = Field(
        default_factory=lambda: [
            ScheduledMedicationItem(id="med_vitd", name="Vitamin D3 Drops (400 IU)", dose="1.0 mL oral syringe", schedule_time="10:00 AM"),
            ScheduledMedicationItem(id="med_iron", name="Iron Supplement Drops (Ferrous Ascorbate)", dose="0.5 mL oral syringe", schedule_time="06:00 PM")
        ]
    )
    post_feed_sterilization_enabled: bool = Field(default=True, description="Reminder to wash and sterilize bottles & nipples 25 mins post-feed")
    post_feed_sterilization_delay_minutes: int = Field(default=25, ge=10, le=60, description="Minutes after feed to remind sterilization")
    maternal_wellbeing_enabled: bool = Field(default=True, description="Proactive reminders for mother's sleep, hydration, and postpartum well-being")
    maternal_sleep_reminder_hours: float = Field(default=3.0, ge=1.0, le=8.0, description="Interval between maternal rest/sleep checks")
    hourly_updates_enabled: bool = Field(default=False, description="Whether to send proactive hourly care check updates")
    quiet_hours_enabled: bool = False
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "06:00"
    last_updated: str = Field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


class NotificationRecord(BaseModel):
    id: str
    timestamp: str = Field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    baby_id: str
    user_id: str
    recipient_email: Optional[str] = None
    recipient_phone: Optional[str] = None
    channel: NotificationChannel
    category: ReminderCategory
    title: str
    message_sms: str
    message_html: str
    status: NotificationStatus
    metadata: Dict[str, Any] = Field(default_factory=dict)


class SendTestReminderRequest(BaseModel):
    user_id: str = "usr_mother_01"
    baby_id: str = "baby_default"
    baby_name: Optional[str] = None
    category: ReminderCategory = ReminderCategory.FEEDING
    recipient_email: Optional[str] = None
    recipient_phone: Optional[str] = None
    channel: NotificationChannel = NotificationChannel.BOTH
    custom_note: Optional[str] = None
    feeding_volume_range: Optional[str] = "45-54 mL"
    target_volume_ml: Optional[float] = 50.0


class SendTestReminderResponse(BaseModel):
    success: bool
    notification_id: str
    category: str
    channel: str
    email_status: str
    sms_status: str
    recipient_email: str
    recipient_phone: str
    preview_sms: str
    preview_html: str
    timestamp: str
