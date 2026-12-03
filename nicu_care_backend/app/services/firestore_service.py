"""
Google Cloud Firestore Integration Service.
Provides persistent, serverless NoSQL storage for:
- User records & RBAC credentials ('users' collection)
- Baby profiles & clinical metadata ('babies' collection)
- Time-series feeding, diaper, and medication care logs ('babies/{baby_id}/logs' subcollections)
- Living Health Wiki sections ('babies/{baby_id}/wiki' subcollections)

Falls back safely to local disk files when Firestore client or credentials are not present.
"""

import os
import json
import logging
from pathlib import Path
from typing import Dict, Any, List, Optional

logger = logging.getLogger("firestore_service")

# Check if google-cloud-firestore is installed
FIRESTORE_LIB_AVAILABLE = False
try:
    from google.cloud import firestore
    FIRESTORE_LIB_AVAILABLE = True
except ImportError:
    FIRESTORE_LIB_AVAILABLE = False


class FirestoreService:
    """Unified Cloud Firestore adapter with automated local file fallback and environment isolation."""

    def __init__(self, project_id: Optional[str] = None):
        self.project_id = project_id or os.getenv("GCP_PROJECT") or os.getenv("GOOGLE_CLOUD_PROJECT", "project-bd847704-1e76-422c-b26")
        self.environment = os.getenv("ENVIRONMENT", "development").lower()
        k_service = os.getenv("K_SERVICE", "").lower()
        default_db = "staging-db" if (self.environment == "staging" or "staging" in k_service) else "(default)"
        self.database_id = os.getenv("FIRESTORE_DATABASE_ID", default_db)
        self.db = None
        self._is_connected = False
        self._init_client()

    def _init_client(self):
        """Attempts to initialize the Firestore Native client."""
        if not FIRESTORE_LIB_AVAILABLE:
            logger.info("google-cloud-firestore package not installed. Running in local fallback mode.")
            return

        # For local development or testing, keep local services mode (local JSON files)
        if os.getenv("TESTING", "false").lower() == "true" or (self.environment in ("development", "dev", "test") and not os.getenv("K_SERVICE")):
            logger.info(f"Environment is '{self.environment}'. Keeping local disk services mode.")
            return

        # Check if enabled by env
        use_firestore = os.getenv("USE_CLOUD_FIRESTORE", "false").lower() in ("true", "1", "yes")
        # In Cloud Run (K_SERVICE is set), automatically enable Firestore
        if os.getenv("K_SERVICE"):
            use_firestore = True

        if not use_firestore:
            logger.info(f"USE_CLOUD_FIRESTORE is false ({self.environment}). Running in local fallback mode.")
            return

        try:
            self.db = firestore.Client(project=self.project_id, database=self.database_id)
            self._is_connected = True
            logger.info(f"Cloud Firestore successfully connected on project: {self.project_id}, database: {self.database_id} [{self.environment}]")
        except Exception as e:
            logger.warning(f"Could not connect to Cloud Firestore database '{self.database_id}' ({e}). Using local fallback.")
            self.db = None
            self._is_connected = False

    @property
    def is_connected(self) -> bool:
        return self._is_connected and self.db is not None

    # ── Users & Authentication ───────────────────────────────────────────

    def get_user(self, email: str) -> Optional[Dict[str, Any]]:
        """Retrieves user document by email lowercased."""
        if not self.is_connected:
            return None
        try:
            doc = self.db.collection("users").document(email.lower()).get()
            return doc.to_dict() if doc.exists else None
        except Exception as e:
            logger.warning(f"Firestore get_user error: {e}")
            return None

    def get_all_users(self) -> Dict[str, Dict[str, Any]]:
        """Retrieves all registered users as a dict keyed by email."""
        if not self.is_connected:
            return {}
        try:
            docs = self.db.collection("users").stream()
            users = {}
            for doc in docs:
                data = doc.to_dict()
                users[doc.id] = data
            return users
        except Exception as e:
            logger.warning(f"Firestore get_all_users error: {e}")
            return {}

    def save_user(self, email: str, user_data: Dict[str, Any]) -> bool:
        """Upserts a user document."""
        if not self.is_connected:
            return False
        try:
            self.db.collection("users").document(email.lower()).set(user_data, merge=True)
            return True
        except Exception as e:
            logger.warning(f"Firestore save_user error: {e}")
            return False

    def batch_save_users(self, users: Dict[str, Dict[str, Any]]) -> bool:
        """Batch saves users."""
        if not self.is_connected or not users:
            return False
        try:
            batch = self.db.batch()
            for email, data in users.items():
                ref = self.db.collection("users").document(email.lower())
                batch.set(ref, data, merge=True)
            batch.commit()
            return True
        except Exception as e:
            logger.warning(f"Firestore batch_save_users error: {e}")
            return False

    # ── Care Logs (Feeds, Diapers, Meds) ──────────────────────────────────

    def get_care_logs(self, baby_id: str, log_type: str) -> Optional[List[Dict[str, Any]]]:
        """Loads routine care logs for a baby."""
        if not self.is_connected:
            return None
        try:
            doc = self.db.collection("babies").document(baby_id).collection("care_logs").document(log_type).get()
            if doc.exists:
                return doc.to_dict().get("entries", [])
            return []
        except Exception as e:
            logger.warning(f"Firestore get_care_logs error: {e}")
            return None

    def save_care_logs(self, baby_id: str, log_type: str, entries: List[Dict[str, Any]]) -> bool:
        """Saves entire care log entries array."""
        if not self.is_connected:
            return False
        try:
            ref = self.db.collection("babies").document(baby_id).collection("care_logs").document(log_type)
            ref.set({"entries": entries, "updated_at": firestore.SERVER_TIMESTAMP}, merge=True)
            return True
        except Exception as e:
            logger.warning(f"Firestore save_care_logs error: {e}")
            return False

    # ── Living Baby Health Wiki & Profiles ───────────────────────────────

    def get_baby_profile(self, baby_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves structured baby profile."""
        if not self.is_connected:
            return None
        try:
            doc = self.db.collection("babies").document(baby_id).get()
            return doc.to_dict() if doc.exists else None
        except Exception as e:
            logger.warning(f"Firestore get_baby_profile error: {e}")
            return None

    def save_baby_profile(self, baby_id: str, profile_data: Dict[str, Any]) -> bool:
        """Saves structured baby profile."""
        if not self.is_connected:
            return False
        try:
            self.db.collection("babies").document(baby_id).set(profile_data, merge=True)
            return True
        except Exception as e:
            logger.warning(f"Firestore save_baby_profile error: {e}")
            return False

    def get_wiki_section(self, baby_id: str, section: str) -> Optional[str]:
        """Fetches markdown wiki section."""
        if not self.is_connected:
            return None
        try:
            doc = self.db.collection("babies").document(baby_id).collection("wiki").document(section).get()
            if doc.exists:
                return doc.to_dict().get("content")
            return None
        except Exception as e:
            logger.warning(f"Firestore get_wiki_section error: {e}")
            return None

    def save_wiki_section(self, baby_id: str, section: str, content: str) -> bool:
        """Stores markdown wiki section."""
        if not self.is_connected:
            return False
        try:
            ref = self.db.collection("babies").document(baby_id).collection("wiki").document(section)
            ref.set({"content": content, "updated_at": firestore.SERVER_TIMESTAMP}, merge=True)
            return True
        except Exception as e:
            logger.warning(f"Firestore save_wiki_section error: {e}")
            return False

    # ── Reminders, Preferences & Scheduler State (Cross-Instance Persistence) ─

    def get_all_notification_preferences(self) -> Dict[str, Dict[str, Any]]:
        """Loads all user notification preferences from Firestore."""
        if not self.is_connected:
            return {}
        try:
            docs = self.db.collection("notification_preferences").stream()
            return {doc.id: doc.to_dict() for doc in docs if doc.exists}
        except Exception as e:
            logger.warning(f"Firestore get_all_notification_preferences error: {e}")
            return {}

    def get_notification_preferences(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves notification preferences for a single user."""
        if not self.is_connected:
            return None
        try:
            doc = self.db.collection("notification_preferences").document(user_id).get()
            return doc.to_dict() if doc.exists else None
        except Exception as e:
            logger.warning(f"Firestore get_notification_preferences error: {e}")
            return None

    def save_notification_preferences(self, user_id: str, prefs_data: Dict[str, Any]) -> bool:
        """Persists notification preferences to Firestore."""
        if not self.is_connected:
            return False
        try:
            self.db.collection("notification_preferences").document(user_id).set(prefs_data, merge=True)
            return True
        except Exception as e:
            logger.warning(f"Firestore save_notification_preferences error: {e}")
            return False

    def get_notifications_log(self, baby_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Retrieves notification audit log entries from Firestore."""
        if not self.is_connected:
            return []
        try:
            query = self.db.collection("notifications_log")
            if baby_id:
                query = query.where("baby_id", "==", baby_id)
            docs = query.stream()
            records = [doc.to_dict() for doc in docs if doc.exists]
            records.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
            return records[:limit]
        except Exception as e:
            logger.warning(f"Firestore get_notifications_log error: {e}")
            return []

    def save_notification_record(self, record_data: Dict[str, Any]) -> bool:
        """Persists a dispatched notification audit record to Firestore."""
        if not self.is_connected:
            return False
        try:
            rec_id = record_data.get("id") or f"notif_{id(record_data)}"
            self.db.collection("notifications_log").document(rec_id).set(record_data, merge=True)
            return True
        except Exception as e:
            logger.warning(f"Firestore save_notification_record error: {e}")
            return False

    def get_scheduler_dispatch_state(self) -> Dict[str, str]:
        """Retrieves cross-instance scheduler deduplication timestamps."""
        if not self.is_connected:
            return {}
        try:
            doc = self.db.collection("system_state").document("reminder_scheduler").get()
            if doc.exists:
                return doc.to_dict().get("last_dispatched", {})
            return {}
        except Exception as e:
            logger.warning(f"Firestore get_scheduler_dispatch_state error: {e}")
            return {}

    def save_scheduler_dispatch_state(self, state_map: Dict[str, str]) -> bool:
        """Saves cross-instance scheduler deduplication timestamps."""
        if not self.is_connected:
            return False
        try:
            self.db.collection("system_state").document("reminder_scheduler").set(
                {"last_dispatched": state_map, "updated_at": firestore.SERVER_TIMESTAMP},
                merge=True,
            )
            return True
        except Exception as e:
            logger.warning(f"Firestore save_scheduler_dispatch_state error: {e}")
            return False


# Global singleton
firestore_service = FirestoreService()
