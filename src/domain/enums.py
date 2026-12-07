"""Domain enums for OpsGuard pipeline processing states."""

from __future__ import annotations

from enum import StrEnum


class ProcessingStatus(StrEnum):
    """Lifecycle states for a single operational request record."""

    RECEIVED = "RECEIVED"
    VALIDATED = "VALIDATED"
    AI_CLASSIFIED = "AI_CLASSIFIED"
    COMMITTED = "COMMITTED"
    ROLLED_BACK = "ROLLED_BACK"
    MANUAL_REVIEW = "MANUAL_REVIEW"
