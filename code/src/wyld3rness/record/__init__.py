"""The event log: every step of an incident recorded, and the incident's state folded from it.

    agent ──Journal──► events.py (typed events, fold) ──► store.py (SQLite, one writer per incident)

A crashed run resumes by reading its incident's events back. Day 7 step 3,
ADR 11-29. Standard library and pydantic only.
"""

from wyld3rness.record.events import (
    EVENT_VERSION,
    Charged,
    Closed,
    Failed,
    Finished,
    LogInvalid,
    Opened,
    Started,
    State,
    fold,
    spend,
)
from wyld3rness.record.journal import Journal, UnfinishedStep, recorded_form
from wyld3rness.record.store import Claim, EventStore, SeqConflict, SQLiteStore, WriterBusy

__all__ = [
    "EVENT_VERSION",
    "Charged",
    "Claim",
    "Closed",
    "EventStore",
    "Failed",
    "Finished",
    "Journal",
    "LogInvalid",
    "Opened",
    "SQLiteStore",
    "SeqConflict",
    "Started",
    "State",
    "UnfinishedStep",
    "WriterBusy",
    "fold",
    "recorded_form",
    "spend",
]
