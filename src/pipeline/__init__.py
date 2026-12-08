"""Pipeline orchestration and per-record state machine."""

from __future__ import annotations

from src.pipeline.destination_client import (
    CompensationResult,
    DestinationClient,
    DestinationDispatchResult,
    HttpDestinationClient,
)
from src.pipeline.orchestrator import (
    BatchExecutionSummary,
    OutcomeAction,
    PipelineOrchestrator,
    RecordProcessingOutcome,
)

__all__ = [
    "BatchExecutionSummary",
    "CompensationResult",
    "DestinationClient",
    "DestinationDispatchResult",
    "HttpDestinationClient",
    "OutcomeAction",
    "PipelineOrchestrator",
    "RecordProcessingOutcome",
]
