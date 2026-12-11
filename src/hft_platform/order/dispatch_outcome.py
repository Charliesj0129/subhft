"""Explicit evidence that a command was refused before any broker dispatch."""

from enum import Enum


class DispatchOutcome(Enum):
    NOT_SENT = "not_sent"
