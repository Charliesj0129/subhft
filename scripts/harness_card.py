"""Open a task card and keep its fixed fields (task T07 of docs/agent-harness).

The fixed fields are entries of the `cards` ledger; the card file in the task's worktree holds only what
the agent drafts (acceptance conditions and open questions). What each command does, who may run it and
what a same-user process can still do are in docs/agent-harness/card.md.

Usage: harness_card.py open TASK --text TEXT --file PATH...            owner only
       harness_card.py split PARENT TASK --text TEXT --file PATH...    owner only
       harness_card.py freeze TASK                                     hash the drafted conditions
       harness_card.py show TASK
       harness_card.py answer TASK HOLE (--condition N | --why-not TEXT)   close a hole the second model named
       harness_card.py approve TASK --digest PREFIX [--by model]       owner only
       harness_card.py veto TASK --why TEXT                            owner only
       harness_card.py recompute TASK                                  level and drift from the changed files
       harness_card.py finding TASK --finding TEXT --evidence TEXT     a problem outside the task
       harness_card.py minutes TASK MINUTES                            owner only

Options before the command: --root WORKTREE, --store DIR, --archive DIR.

Exit 0 done; 1 refused, or recompute found drift or an unapproved card; 2 bad arguments, git or file error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from scripts import harness_ledger as ledger  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_level as level  # noqa: E402 - needs ROOT on sys.path

CARD_DIR = ".runtime/harness"
DRAFT_FIELDS = ("conditions", "open_questions")
RESERVED_FIELDS = ("standing_conditions", "required_situations")
LIMIT, COUNTS = "limit", "counts"
UNSORTED_LEVELS = ("data", level.MONEY)
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class CardError(Exception):
    """A refused command or a card that cannot be read."""


@dataclass(frozen=True)
class Place:
    """The worktree of the task and the ledger store that holds its card."""

    root: Path
    store: Path = ledger.DEFAULT_STORE
    archive: Path = ledger.DEFAULT_ARCHIVE


@dataclass(frozen=True)
class Card:
    task_id: str
    opened: Mapping[str, Any]
    history: tuple[Mapping[str, Any], ...]

    @property
    def level(self) -> str:
        return level.highest(e["level"] for e in (self.opened, *self._of("recomputed")))

    @property
    def judge(self) -> bool:
        return any(e["judge"] for e in (self.opened, *self._of("recomputed")))

    @property
    def approver(self) -> str:
        return approver_for(self.level, self.judge)

    @property
    def frozen(self) -> Mapping[str, Any] | None:
        found = self._of("frozen")
        return found[-1] if found else None

    def _of(self, *events: str) -> list[Mapping[str, Any]]:
        return [e for e in self.history if e["event"] in events]

    def holes(self) -> list[str]:
        """Every input a second model named against any conditions of this card, oldest first."""
        return list(dict.fromkeys(hole for e in self._of("read") for hole in e["items"]))

    def answer(self, hole: str) -> str | None:
        """How a hole was closed; None while it is open. A condition closes it only while it is frozen."""
        for entry in reversed(self._of("answered")):
            if entry["items"][0] != hole:
                continue
            if len(entry["items"]) == 1:
                return f"no condition: {entry['text']}"
            condition = entry["items"][1]
            if self.frozen is None or condition not in self.frozen["items"] or self.named_despite(hole, condition):
                return None
            return f"condition: {condition}"
        return None

    def named_despite(self, hole: str, condition: str) -> bool:
        """Whether a reader named the hole although it saw this condition."""
        sets = {e["digest"]: e["items"] for e in self._of("frozen")}
        return any(hole in e["items"] and condition in sets[e["digest"]] for e in self._of("read"))

    def reading_problem(self) -> str | None:
        """Why the frozen conditions may not be approved yet; None if a second model read them and every hole is closed.

        Conditions added after the reading need no new one: they are the answers to it.
        """
        if self.frozen is None:
            return "the acceptance conditions are not frozen"
        sets = {e["digest"]: set(e["items"]) for e in self._of("frozen")}
        if not any(sets[e["digest"]] <= set(self.frozen["items"]) for e in self._of("read")):
            return "no second model has read these conditions"
        still_open = [str(n) for n, hole in enumerate(self.holes(), start=1) if self.answer(hole) is None]
        return f"holes without an answer: {', '.join(still_open)}" if still_open else None

    def _attacks(self) -> list[Mapping[str, Any]]:
        """Every try to break the code of the last submit, once one followed it; a try on other code says nothing."""
        numbers = [n for n, e in enumerate(self.history) if e["event"] == "submitted"]
        if not numbers:
            return []
        code = self.history[numbers[-1]]["digest"]
        tries = [(n, e) for n, e in enumerate(self.history) if e["event"] == "attacked"]
        after = [e for n, e in tries if n > numbers[-1] and code in ("", e["digest"])]
        earlier = [e for n, e in tries if n < numbers[-1] and code and e["digest"] == code]
        return [*earlier, *after] if after else []

    def attack(self) -> Mapping[str, Any] | None:
        """The last try that broke the change of the last submit, or the last try if none did."""
        tries = self._attacks()
        return next((e for e in reversed(tries) if e["items"]), tries[-1] if tries else None)

    def sorted_breaks(self) -> list[tuple[Mapping[str, Any], str, str]]:
        """Every break as (its attack, the reader's words, how it was sorted), oldest first.

        A sorting covers the same words on the same code recorded before it. What nobody sorted has an empty text and
        counts, also when a later reader names it again.
        """
        found = []
        for number, entry in enumerate(self.history):
            if entry["event"] != "attacked":
                continue
            sortings = [
                e["items"]
                for e in self.history[number + 1 :]
                if e["event"] == "sorted" and (e["digest"], e["text"]) == (entry["digest"], digest(entry["items"]))
            ]
            said = sortings[-1] if sortings else [""] * len(entry["items"])
            found += [(entry, item, how) for item, how in zip(entry["items"], said, strict=True)]
        return found

    def breaks(self) -> list[str]:
        """What second models broke in any submitted version of this card, oldest first."""
        return [f"{e['text']}: {item}" + (f" [{how}]" if how else "") for e, item, how in self.sorted_breaks()]

    def broken_by(self, code: str) -> str | None:
        """The model that broke exactly this code, whichever submit it belonged to; a limit breaks nothing."""
        found = [e["text"] for e, _, how in self.sorted_breaks() if e["digest"] == code and not is_limit(how)]
        return found[-1] if found else None

    def attack_limits(self) -> list[str]:
        """The breaks of the last submitted code, if there are any and every one was sorted as a limit."""
        tries = self._attacks()
        breaks = [(item, how) for e, item, how in self.sorted_breaks() if any(e is t for t in tries)]
        return [f"{item} [{how}]" for item, how in breaks] if all(is_limit(how) for _, how in breaks) else []

    def approval_problem(self, drafted: str) -> str | None:
        """Why the card is not approved for the drafted conditions with this digest; None if it is."""
        if self.frozen is None:
            return "the acceptance conditions are not frozen"
        if drafted != self.frozen["digest"]:
            return "the acceptance conditions changed after they were frozen"
        decided = [i for i, e in enumerate(self.history) if e["event"] in ("approved", "vetoed")]
        if not decided:
            return f"not approved; needs the {self.approver}"
        last = self.history[decided[-1]]
        if last["event"] == "vetoed":
            return "vetoed by the owner"
        later = self.history[decided[-1] + 1 :]
        if last["digest"] != drafted or any(e["event"] == "frozen" and e["digest"] != drafted for e in later):
            return "the acceptance conditions changed after approval; the owner must approve again"
        rose = level.LEVELS.index(self.level) > level.LEVELS.index(last["level"])
        if rose or (self.judge and not last["judge"]):
            covered = _named(last["level"], last["judge"])
            return f"the level rose from {covered} to {_named(self.level, self.judge)}; needs the {self.approver}"
        return None


def is_limit(how: str) -> bool:
    return how.startswith(f"{LIMIT}, ")


def approver_for(card_level: str, judge: bool) -> str:
    return "owner" if judge or card_level == level.MONEY else "model"


def _named(card_level: str, judge: bool) -> str:
    return f"{card_level} (judge-class)" if judge else card_level


def _owner_only(action: str) -> None:
    if ledger.AGENT_ENV in os.environ:
        raise CardError(f"refused: {action} is the owner's, not an agent session's ({ledger.AGENT_ENV} is set)")


def digest(items: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps(list(items)).encode("utf-8")).hexdigest()


def draft_path(place: Place, task_id: str) -> Path:
    if not TASK_ID.fullmatch(task_id):
        raise CardError("refused: a task id is letters, digits, '.', '_' and '-', at most 64")
    return place.root / CARD_DIR / f"{task_id}.card.json"


def read_draft(place: Place, task_id: str) -> dict[str, list[str]]:
    """The agent-written fields; reserved and unknown names are refused."""
    path = draft_path(place, task_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CardError(f"{path} is missing") from None
    except ValueError:
        raise CardError(f"{path} is not JSON") from None
    if not isinstance(data, dict):
        raise CardError(f"{path} is not one JSON object")
    reserved = sorted(set(data) & set(RESERVED_FIELDS))
    if reserved:
        raise CardError(f"refused: {', '.join(reserved)}: reserved for money-class cards until stage 3")
    if set(data) - set(DRAFT_FIELDS):
        raise CardError(f"refused: the card file holds only {', '.join(DRAFT_FIELDS)}")
    draft = {name: data.get(name, []) for name in DRAFT_FIELDS}
    for name, items in draft.items():
        if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
            raise CardError(f"{path}: {name} is a list of non-empty text")
    return draft


def cards(place: Place) -> list[Mapping[str, Any]]:
    return ledger.entries(place.store, place.archive, "cards")


def load(place: Place, task_id: str) -> Card:
    history = tuple(e for e in cards(place) if e["task_id"] == task_id)
    opened = next((e for e in history if e["event"] == "opened"), None)
    if opened is None:
        raise CardError(f"no card {task_id!r}; the owner opens cards")
    return Card(task_id, opened, history)


def _record(place: Place, task_id: str, event: str, **values: Any) -> None:
    fields: dict[str, Any] = {
        "task_id": task_id,
        "event": event,
        "by": "program",
        "level": level.LEVELS[0],
        "judge": False,
        "text": "",
        "items": [],
        "digest": "",
        "parent": "",
        "base": "",
        "max_minutes": 0,
        "max_thousand_tokens": 0,
    }
    ledger.append(place.store, place.archive, "cards", {**fields, **values})


def _tables(trees: level.Trees, base: str) -> list[level.Table]:
    """The table of the working tree and of the base, so that a change to it cannot lower its own card."""
    tables = [level.load_table(trees.root)]
    if level.TABLE_PATH in trees.files(base):
        tables.append(level.parse_table(level._git(trees.root, "show", f"{base}:{level.TABLE_PATH}").decode()))
    return tables


def _level_of(trees: level.Trees, base: str, sides: level.Sides) -> tuple[str, bool]:
    """The highest level of any table.

    A change that deletes a file may drop its rule too, so the table of the working tree need not know a deleted file;
    the table of the base must.
    """
    current, *before = _tables(trees, base)
    if before:
        there = trees.files(None)
        named = tuple((rev, [p for p in paths if p in there or current.level(p)]) for rev, paths in sides)
    else:
        named = sides
    found = [level.change_level(trees, current, named, base)]
    found += [level.change_level(trees, table, sides, base) for table in before]
    return level.highest(c.level for c in found), any(c.judge for c in found)


def _planned(trees: level.Trees, scope: Sequence[str]) -> list[str]:
    tracked = trees.files(None)
    paths: set[str] = set()
    for pattern in scope:
        if pattern.startswith("/") or ".." in pattern.split("/"):
            raise CardError(f"refused: {pattern!r} is not a path inside the repository")
        if "*" not in pattern:
            paths.add(pattern)
            continue
        matched = [p for p in tracked if level._glob(pattern).match(p)]
        if not matched:
            raise CardError(f"refused: {pattern!r} matches no file, so its level cannot be estimated")
        paths.update(matched)
    return sorted(paths)


def open_card(
    place: Place,
    task_id: str,
    text: str,
    scope: Sequence[str],
    *,
    parent: str = "",
    max_minutes: int = 0,
    max_thousand_tokens: int = 0,
) -> Card:
    """Record a new card with its estimated level and write the empty draft file."""
    _owner_only("opening or splitting a card")
    path = draft_path(place, task_id)
    if not text.strip() or not scope:
        raise CardError("refused: a card needs a task text and its planned files")
    if any(e["task_id"] == task_id for e in cards(place)):
        raise CardError(f"refused: card {task_id!r} exists")
    if parent:
        load(place, parent)
    trees = level.Trees(place.root)
    base = level._git(place.root, "rev-parse", "HEAD").decode().strip()
    estimate, judge = _level_of(trees, base, ((None, _planned(trees, scope)),))
    _record(
        place,
        task_id,
        "opened",
        by="owner",
        level=estimate,
        judge=judge,
        text=text,
        items=list(scope),
        digest=digest(scope),
        parent=parent,
        base=base,
        max_minutes=max_minutes,
        max_thousand_tokens=max_thousand_tokens,
    )
    if parent:
        _record(place, parent, "split", by="owner", text=task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(json.dumps({name: [] for name in DRAFT_FIELDS}, indent=2) + "\n", encoding="utf-8")
    return load(place, task_id)


def split_card(place: Place, parent: str, task_id: str, text: str, scope: Sequence[str], **caps: int) -> Card:
    _owner_only("opening or splitting a card")
    if not parent:
        raise CardError("refused: a split names its parent card")
    return open_card(place, task_id, text, scope, parent=parent, **caps)


def freeze(place: Place, task_id: str) -> str:
    card = load(place, task_id)
    conditions = read_draft(place, task_id)["conditions"]
    if not conditions:
        raise CardError("refused: there are no acceptance conditions to freeze")
    value = digest(conditions)
    _record(place, task_id, "frozen", by="agent", level=card.level, judge=card.judge, items=conditions, digest=value)
    return value


def record_reading(place: Place, task_id: str, model: str, holes: Sequence[str], frozen: str) -> None:
    """What a second model named when it looked for an input that meets the conditions and breaks the task text.

    `frozen` is the digest of the conditions it was shown, which need not be the last ones.
    """
    if frozen not in {e["digest"] for e in load(place, task_id)._of("frozen")}:
        raise CardError("refused: the reader was shown conditions that were never frozen for this card")
    if not model.strip():
        raise CardError("refused: name the model that read the conditions")
    fields = {"by": "model", "text": model, "digest": frozen}
    try:
        _record(place, task_id, "read", items=list(holes), **fields)
    except ledger.LedgerError as exc:
        if "looks like" not in str(exc):
            raise
        withheld = [f"{len(holes)} hole(s), text withheld by the secret scan"]
        _record(place, task_id, "read", items=withheld, **fields)


def answer_hole(place: Place, task_id: str, number: int, *, condition: int = 0, why_not: str = "") -> None:
    """Close one hole with a condition added for it, or with the reason why it needs none."""
    card = load(place, task_id)
    holes = card.holes()
    if not 1 <= number <= len(holes):
        raise CardError(f"refused: there is no hole {number}")
    if bool(condition) == bool(why_not.strip()):
        raise CardError("refused: give either a condition or the reason why it needs none")
    hole = holes[number - 1]
    if why_not:
        _record(place, task_id, "answered", by="agent", text=why_not, items=[hole])
        return
    frozen = card.frozen["items"] if card.frozen else []
    if not 1 <= condition <= len(frozen):
        raise CardError(f"refused: there is no frozen condition {condition}")
    if card.named_despite(hole, frozen[condition - 1]):
        raise CardError(
            "refused: the reader saw that condition and named the hole all the same; add one or say why not"
        )
    _record(place, task_id, "answered", by="agent", items=[hole, frozen[condition - 1]])


def approve(place: Place, task_id: str, prefix: str, by: str = "owner") -> None:
    """Approve the frozen conditions whose digest starts with `prefix`, the one the approver read."""
    _owner_only("recording an approval")
    card = load(place, task_id)
    drafted = digest(read_draft(place, task_id)["conditions"])
    if card.frozen is None or card.frozen["digest"] != drafted:
        raise CardError("refused: freeze the conditions as they are now first")
    if len(prefix) < 8 or not drafted.startswith(prefix):
        raise CardError("refused: give at least 8 characters of the frozen digest, as show prints it")
    if by == "model":
        if card.approver != "model":
            raise CardError(f"refused: a {_named(card.level, card.judge)} card needs the owner")
        if any(e["event"] in ("approved", "vetoed") for e in card.history):
            raise CardError("refused: after an earlier approval or veto only the owner approves")
    unread = card.reading_problem()
    if unread:
        raise CardError(f"refused: {unread}; see harness_card.py show")
    _record(place, task_id, "approved", by=by, level=card.level, judge=card.judge, digest=drafted)


def veto(place: Place, task_id: str, why: str) -> None:
    _owner_only("a veto")
    load(place, task_id)
    _record(place, task_id, "vetoed", by="owner", text=why)


@dataclass(frozen=True)
class Recomputed:
    changed: tuple[str, ...]
    drift: tuple[str, ...]
    before: str
    after: str
    problem: str | None


def changed_files(trees: level.Trees, base: str) -> tuple[level.Sides, list[str]]:
    """Old and new paths changed since the base, committed or not, without the card files."""
    sides = tuple(
        (rev, [p for p in paths if not (p.startswith(CARD_DIR + "/") and p.endswith(".json"))])
        for rev, paths in level.diff_sides(trees, base, None)
    )
    return sides, sorted({p for _, paths in sides for p in paths})


def recompute(place: Place, task_id: str) -> Recomputed:
    """At submit: the level from the files really changed, and the files outside the card's scope."""
    card = load(place, task_id)
    drafted = digest(read_draft(place, task_id)["conditions"])
    trees = level.Trees(place.root)
    base = card.opened["base"]
    sides, changed = changed_files(trees, base)
    scope = [level._glob(p) for p in card.opened["items"]]
    drift = tuple(p for p in changed if not any(s.match(p) for s in scope))
    found, judge = _level_of(trees, base, sides)
    before = _named(card.level, card.judge)
    _record(place, task_id, "recomputed", level=found, judge=judge, items=changed, digest=digest(changed))
    card = load(place, task_id)
    return Recomputed(tuple(changed), drift, before, _named(card.level, card.judge), card.approval_problem(drafted))


def content_digest(place: Place, task_id: str) -> str:
    """The changed files with their content, so that a later reading is tied to the code that was judged."""
    _, changed = changed_files(level.Trees(place.root), load(place, task_id).opened["base"])
    return digest_of(place.root, changed)


def digest_of(root: Path, changed: Sequence[str]) -> str:
    contents = []
    for path in changed:
        file = root / path
        data = os.readlink(file).encode() if file.is_symlink() else file.read_bytes() if file.is_file() else b""
        mode = "l" if file.is_symlink() else "x" if file.is_file() and os.access(file, os.X_OK) else "-"
        contents += [path, mode + hashlib.sha256(data).hexdigest() if os.path.lexists(file) else "removed"]
    return digest(contents)


def record_submit(place: Place, task_id: str, by: str) -> None:
    card = load(place, task_id)
    code = content_digest(place, task_id)
    _record(place, task_id, "submitted", by=by, level=card.level, judge=card.judge, digest=code)


def record_attack(place: Place, task_id: str, model: str, breaks: Sequence[str], code: str) -> None:
    """A text the secret scan refuses is withheld, so that a break is never lost over its wording."""
    fields = {"by": "model", "text": model, "digest": code}
    try:
        _record(place, task_id, "attacked", items=list(breaks), **fields)
    except ledger.LedgerError as exc:
        if "looks like" not in str(exc):
            raise
        withheld = [f"{len(breaks)} break(s), text withheld by the secret scan"]
        _record(place, task_id, "attacked", items=withheld, **fields)


def check_sorting(place: Place, task_id: str, breaks: Sequence[str], sorting: Sequence[tuple[str, str, str]]) -> None:
    """Refuse a sorting before anything is written: each entry is (limit or counts, who sorted it, why)."""
    found = load(place, task_id)
    if found.judge or found.level in UNSORTED_LEVELS:
        kind = "judge" if found.judge else found.level
        raise CardError(f"refused: every break of a {kind}-class change counts; record it without a sorting")
    if len(sorting) != len(breaks) or any(what not in (LIMIT, COUNTS) for what, _, _ in sorting):
        raise CardError("refused: sort every break as limit or counts")
    if not all(who.strip() and why.strip() for _, who, why in sorting):
        raise CardError("refused: a sorted break names who sorted it and why")
    if any("owner" in who.lower() for _, who, _ in sorting):
        _owner_only("sorting a break as the owner")
    try:
        ledger.scan(list(breaks), "items")
    except ledger.LedgerError as exc:
        raise CardError(f"{exc}; the reader's words cannot be kept whole, so record them without a sorting") from None
    ledger.scan([part for entry in sorting for part in entry], "sorting")


def record_sorting(
    place: Place, task_id: str, breaks: Sequence[str], sorting: Sequence[tuple[str, str, str]], code: str
) -> None:
    items = [f"{what}, sorted by {who}: {why}" for what, who, why in sorting]
    _record(place, task_id, "sorted", by="model", text=digest(breaks), digest=code, items=items)


def submits(card: Card) -> int:
    return len(card._of("submitted"))


def add_finding(place: Place, task_id: str, finding: str, evidence: str) -> None:
    load(place, task_id)
    fields = {"task_id": task_id, "finding": finding, "evidence": evidence}
    ledger.append(place.store, place.archive, "findings", fields)


def add_minutes(place: Place, task_id: str, minutes: int) -> None:
    _owner_only("recording the owner's minutes")
    load(place, task_id)
    ledger.append(place.store, place.archive, "minutes", {"task_id": task_id, "minutes": minutes})


def _attack_line(card: Card) -> str:
    attack = card.attack()
    if attack is None:
        return "not tried"
    if limits := card.attack_limits():
        return f"{attack['text']} found limits only: {'; '.join(limits)}"
    if attack["items"]:
        return f"broken by {attack['text']}: {'; '.join(attack['items'])}"
    return f"{attack['text']} found nothing, which proves nothing"


def render(place: Place, task_id: str) -> str:
    card = load(place, task_id)
    draft = read_draft(place, task_id)
    drafted = digest(draft["conditions"])
    minutes = sum(
        e["minutes"] for e in ledger.entries(place.store, place.archive, "minutes") if e["task_id"] == task_id
    )
    findings = [e for e in ledger.entries(place.store, place.archive, "findings") if e["task_id"] == task_id]
    caps = (card.opened["max_minutes"], card.opened["max_thousand_tokens"])
    lines = [
        f"card: {task_id}" + (f" (split from {card.opened['parent']})" if card.opened["parent"] else ""),
        f"task: {card.opened['text']}",
        f"scope: {', '.join(card.opened['items'])}",
        f"level: {_named(card.level, card.judge)}; approver: {card.approver}",
        f"budget: {caps[0] or 'no'} minute cap, {caps[1] or 'no'} thousand-token cap",
        f"approval: {card.approval_problem(drafted) or 'approved'}",
        f"frozen digest: {card.frozen['digest'] if card.frozen else 'none'}",
        "acceptance conditions (card file):",
        *(f"  {n}. {text}" for n, text in enumerate(draft["conditions"], start=1)),
        f"second model on the conditions: {card.reading_problem() or 'read, every hole has an answer'}",
        *(f"  hole {n}. {hole} -> {card.answer(hole) or 'OPEN'}" for n, hole in enumerate(card.holes(), start=1)),
        "open questions:",
        *(f"  - {text}" for text in draft["open_questions"]),
        "out-of-scope findings:",
        *(f"  - {e['finding']} (evidence: {e['evidence']})" for e in findings),
        f"owner minutes: {minutes}",
        f"submits: {submits(card)}",
        f"second model on the last submitted change: {_attack_line(card)}",
        *(f"  broken in some version by {text}" for text in card.breaks()),
        *(
            f"{e['by']} verdict: {e['verdict']}: {'; '.join(e['reasons'])}"
            for e in ledger.entries(place.store, place.archive, "verdicts")
            if e["task_id"] == task_id
        ),
    ]
    return "\n".join(map(_one_line, lines)) + "\n"


def _one_line(text: str) -> str:
    """Characters that move the cursor or start a line are shown, so that no text can pass for a line of this page."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--store", type=Path, default=ledger.DEFAULT_STORE)
    parser.add_argument("--archive", type=Path, default=ledger.DEFAULT_ARCHIVE)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("open", "split"):
        sub = commands.add_parser(name)
        if name == "split":
            sub.add_argument("parent")
        sub.add_argument("task")
        sub.add_argument("--text", required=True)
        sub.add_argument("--file", action="append", required=True, dest="scope")
        sub.add_argument("--max-minutes", type=int, default=0)
        sub.add_argument("--max-thousand-tokens", type=int, default=0)
    for name in ("freeze", "show", "recompute"):
        commands.add_parser(name).add_argument("task")
    sub = commands.add_parser("answer")
    sub.add_argument("task")
    sub.add_argument("hole", type=int)
    how = sub.add_mutually_exclusive_group(required=True)
    how.add_argument("--condition", type=int, default=0)
    how.add_argument("--why-not", default="")
    sub = commands.add_parser("approve")
    sub.add_argument("task")
    sub.add_argument("--digest", required=True)
    sub.add_argument("--by", choices=("owner", "model"), default="owner")
    sub = commands.add_parser("veto")
    sub.add_argument("task")
    sub.add_argument("--why", required=True)
    sub = commands.add_parser("finding")
    sub.add_argument("task")
    sub.add_argument("--finding", required=True)
    sub.add_argument("--evidence", required=True)
    sub = commands.add_parser("minutes")
    sub.add_argument("task")
    sub.add_argument("minutes", type=int)
    return parser


def _run(args: argparse.Namespace) -> tuple[int, str]:
    place, task = Place(args.root, args.store, args.archive), args.task
    if args.command in ("open", "split"):
        caps = {"max_minutes": args.max_minutes, "max_thousand_tokens": args.max_thousand_tokens}
        if args.command == "open":
            open_card(place, task, args.text, args.scope, **caps)
        else:
            split_card(place, args.parent, task, args.text, args.scope, **caps)
        return 0, render(place, task)
    if args.command == "show":
        return 0, render(place, task)
    if args.command == "freeze":
        return 0, f"frozen {freeze(place, task)}\n"
    if args.command == "answer":
        answer_hole(place, task, args.hole, condition=args.condition, why_not=args.why_not)
        return 0, "answer recorded\n"
    if args.command == "approve":
        approve(place, task, args.digest, args.by)
        return 0, f"approved by {args.by}\n"
    if args.command == "veto":
        veto(place, task, args.why)
        return 0, "vetoed\n"
    if args.command == "finding":
        add_finding(place, task, args.finding, args.evidence)
        return 0, "finding recorded\n"
    if args.command == "minutes":
        add_minutes(place, task, args.minutes)
        return 0, "minutes recorded\n"
    result = recompute(place, task)
    lines = [f"changed files: {len(result.changed)}", f"level: {result.after}"]
    if result.before != result.after:
        lines.append(f"LEVEL ROSE: {result.before} -> {result.after}")
    lines += [f"DRIFT: {path}" for path in result.drift]
    lines.append(f"approval: {result.problem or 'approved'}")
    return int(bool(result.drift or result.problem)), "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        code, out = _run(args)
    except level.UnmatchedError as exc:
        sys.stderr.write(f"harness_card: {exc}\n")
        return 1
    except (CardError, ledger.LedgerError) as exc:
        sys.stderr.write(f"harness_card: {exc}\n")
        return 1
    except level.LevelError as exc:
        sys.stderr.write(f"harness_card: {exc}\n")
        return 2
    except OSError as exc:
        sys.stderr.write(f"harness_card: cannot read or write: {exc.strerror}: {exc.filename}\n")
        return 2
    sys.stdout.write(out)
    return code


if __name__ == "__main__":
    sys.exit(main())
