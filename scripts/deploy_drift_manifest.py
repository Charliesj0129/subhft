"""Approved-drift manifest for the production host check.

An approval says that one difference between the host and the commit is accepted, for a stated reason, by a
named person, until a date. A difference with no active approval is uncontrolled drift. A broken manifest is an
error, never an empty one: the host check then reports unknown state.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

MANIFEST_VERSION = 1
MAX_APPROVAL_DAYS = 180
EXPIRY_WARNING_DAYS = 14
PIN_ANY = "any"
MIN_REASON_CHARS = 10
MIN_GLOB_PREFIX_COMPONENTS = 2
GLOB_CHARS = frozenset("*?[")
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

KIND_CONTENT_DIFFERS = "content_differs"
KIND_HOST_ONLY = "host_only"
KIND_ABSENT_ON_HOST = "absent_on_host"
KIND_NON_REGULAR = "non_regular_entry"
KIND_UNLEDGERED = "unledgered_change"
KIND_CONTAINER_UNDECLARED = "container_undeclared"
KIND_CONTAINER_MISSING = "container_missing"
KIND_COMPOSE_SOURCE = "compose_source_differs"
KIND_IMAGE_REFERENCE = "image_reference_differs"
KIND_IMAGE_STALE = "image_stale"
KIND_IMAGE_UNAPPROVED = "image_id_unapproved"
KIND_RESTART_POLICY = "restart_policy_differs"
KIND_STOP_TIMEOUT = "stop_timeout_differs"

KINDS = frozenset(
    {
        KIND_CONTENT_DIFFERS,
        KIND_HOST_ONLY,
        KIND_ABSENT_ON_HOST,
        KIND_NON_REGULAR,
        KIND_UNLEDGERED,
        KIND_CONTAINER_UNDECLARED,
        KIND_CONTAINER_MISSING,
        KIND_COMPOSE_SOURCE,
        KIND_IMAGE_REFERENCE,
        KIND_IMAGE_STALE,
        KIND_IMAGE_UNAPPROVED,
        KIND_RESTART_POLICY,
        KIND_STOP_TIMEOUT,
    }
)
WILDCARD_KINDS = frozenset({KIND_ABSENT_ON_HOST, KIND_HOST_ONLY})
PIN_FREE_KINDS = frozenset({KIND_ABSENT_ON_HOST, KIND_CONTAINER_MISSING})

REQUIRED_KEYS = ("id", "kinds", "subject", "pin", "reason", "approved_by", "approved_on", "expires")


class ManifestError(ValueError):
    """The manifest cannot be trusted: missing, unparsable, or not matching the schema."""


@dataclass(frozen=True)
class Approval:
    id: str
    kinds: frozenset[str]
    subject: str
    pin: str
    reason: str
    approved_by: str
    approved_on: dt.date
    expires: dt.date

    @property
    def is_glob(self) -> bool:
        return any(ch in GLOB_CHARS for ch in self.subject)

    def active_on(self, day: dt.date) -> bool:
        return self.approved_on <= day <= self.expires

    def matches(self, kind: str, subject: str, observed: str) -> bool:
        if kind not in self.kinds:
            return False
        if self.is_glob:
            if not fnmatch.fnmatchcase(subject, self.subject):
                return False
        elif subject != self.subject:
            return False
        return self.pin == PIN_ANY or self.pin == observed

    def summary(self) -> dict[str, str]:
        return {
            "id": self.id,
            "approved_by": self.approved_by,
            "reason": self.reason,
            "expires": self.expires.isoformat(),
        }


@dataclass(frozen=True)
class Decision:
    approved: bool
    approval: Approval | None
    note: str | None


@dataclass(frozen=True)
class Manifest:
    approvals: tuple[Approval, ...]
    sha256: str
    path: str

    def decide(self, kind: str, subject: str, observed: str, today: dt.date) -> Decision:
        """Approve only through an entry that is active today; name an expired or not-yet-active match otherwise."""
        matching = [a for a in self.approvals if a.matches(kind, subject, observed)]
        active = [a for a in matching if a.active_on(today)]
        if active:
            best = max(active, key=lambda a: a.expires)
            return Decision(True, best, None)
        if not matching:
            return Decision(False, None, None)
        inactive = ", ".join(
            f"{a.id} ({'expired ' + a.expires.isoformat() if a.expires < today else 'starts ' + a.approved_on.isoformat()})"
            for a in matching
        )
        return Decision(False, None, f"matching approval is not active: {inactive}")


def _as_date(value: Any, label: str) -> dt.date:
    if isinstance(value, dt.datetime):
        raise ManifestError(f"{label}: use a plain YYYY-MM-DD date, not a timestamp")
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value)
        except ValueError as exc:
            raise ManifestError(f"{label}: {value!r} is not a YYYY-MM-DD date") from exc
    raise ManifestError(f"{label}: expected a YYYY-MM-DD date, got {type(value).__name__}")


def _text(entry: dict[str, Any], key: str, label: str, min_chars: int = 1) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or len(value.strip()) < min_chars:
        raise ManifestError(f"{label}: '{key}' must be a text of at least {min_chars} characters")
    return value.strip()


def _glob_prefix_components(subject: str) -> int:
    cut = min((subject.index(ch) for ch in GLOB_CHARS if ch in subject), default=len(subject))
    return len([part for part in subject[:cut].split("/") if part])


def _check_subject(subject: str, kinds: frozenset[str], pin: str, label: str) -> None:
    if subject.startswith("/") or ".." in subject.split("/"):
        raise ManifestError(f"{label}: subject must be a relative path or a container name")
    if any(ch in GLOB_CHARS for ch in subject):
        if not kinds <= WILDCARD_KINDS or pin != PIN_ANY:
            raise ManifestError(
                f"{label}: a wildcard subject is allowed only for {sorted(WILDCARD_KINDS)} with pin 'any'"
            )
        if _glob_prefix_components(subject) < MIN_GLOB_PREFIX_COMPONENTS:
            raise ManifestError(
                f"{label}: a wildcard must name at least {MIN_GLOB_PREFIX_COMPONENTS} leading path parts"
            )
    if kinds & PIN_FREE_KINDS and pin != PIN_ANY:
        raise ManifestError(f"{label}: kinds {sorted(kinds & PIN_FREE_KINDS)} observe nothing to pin; use pin 'any'")


def _parse_entry(raw: Any, index: int) -> Approval:
    label = f"approvals[{index}]"
    if not isinstance(raw, dict):
        raise ManifestError(f"{label}: expected a mapping")
    unknown = sorted(set(raw) - set(REQUIRED_KEYS))
    missing = [key for key in REQUIRED_KEYS if key not in raw]
    if unknown or missing:
        raise ManifestError(f"{label}: unknown keys {unknown}, missing keys {missing}")
    approval_id = _text(raw, "id", label)
    if not ID_PATTERN.match(approval_id):
        raise ManifestError(f"{label}: id {approval_id!r} must match {ID_PATTERN.pattern}")
    label = f"approval {approval_id}"
    raw_kinds = raw["kinds"]
    if not isinstance(raw_kinds, list) or not raw_kinds or not all(isinstance(k, str) for k in raw_kinds):
        raise ManifestError(f"{label}: 'kinds' must be a non-empty list of kind names")
    kinds = frozenset(raw_kinds)
    if not kinds <= KINDS:
        raise ManifestError(f"{label}: unknown kinds {sorted(kinds - KINDS)}")
    subject = _text(raw, "subject", label)
    pin = _text(raw, "pin", label)
    _check_subject(subject, kinds, pin, label)
    approved_on = _as_date(raw["approved_on"], f"{label} approved_on")
    expires = _as_date(raw["expires"], f"{label} expires")
    if expires < approved_on:
        raise ManifestError(f"{label}: expires is before approved_on")
    if (expires - approved_on).days > MAX_APPROVAL_DAYS:
        raise ManifestError(f"{label}: an approval may last at most {MAX_APPROVAL_DAYS} days")
    return Approval(
        id=approval_id,
        kinds=kinds,
        subject=subject,
        pin=pin,
        reason=_text(raw, "reason", label, MIN_REASON_CHARS),
        approved_by=_text(raw, "approved_by", label),
        approved_on=approved_on,
        expires=expires,
    )


def parse_manifest(data: bytes, path: str = "<memory>") -> Manifest:
    try:
        document = yaml.safe_load(data)
    except yaml.YAMLError as exc:
        raise ManifestError(f"{path}: not valid YAML: {exc}") from exc
    if not isinstance(document, dict) or set(document) != {"version", "approvals"}:
        raise ManifestError(f"{path}: expected exactly the keys 'version' and 'approvals'")
    if document["version"] != MANIFEST_VERSION:
        raise ManifestError(f"{path}: version must be {MANIFEST_VERSION}")
    entries = document["approvals"]
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise ManifestError(f"{path}: 'approvals' must be a list")
    approvals = tuple(_parse_entry(raw, i) for i, raw in enumerate(entries))
    ids = [a.id for a in approvals]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ManifestError(f"{path}: duplicate approval ids {duplicates}")
    return Manifest(approvals=approvals, sha256=hashlib.sha256(data).hexdigest(), path=path)


def load_manifest(path: Path) -> Manifest:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ManifestError(f"{path}: cannot read manifest: {exc}") from exc
    return parse_manifest(data, str(path))
