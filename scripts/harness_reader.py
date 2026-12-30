"""Have a second model read a card: its conditions before approval, its change after the judge accepted it.

The judge calls no model. This program writes the question and the files for a reader that knows nothing else, and
records what comes back. The reader is another model or session than the one that wrote the conditions or the change.
What each reading decides is in docs/agent-harness/second-reader.md.

Usage: harness_reader.py conditions TASK --out DIR                       write the question on the frozen conditions
       harness_reader.py change TASK --out DIR                           write the question on the accepted change
       harness_reader.py record TASK --model NAME --from DIR             DIR/answer.json is the reader's JSON list
                         [--sorted FILE]                                 which breaks count and which are limits

FILE is a JSON list with one entry per break, in the reader's order: {"input": as the reader wrote it, "sorted":
"counts" or "limit", "by": who sorted it, "why": the reason}. Without it every break counts. The reader's words are
recorded whole either way. Money, data and judge-class cards take no sorting, and whoever wrote the change does not sort.
DIR/asked.json, written with the question, ties the answer to the conditions or the code that the reader was shown.

Options before the command: --root WORKTREE, --store DIR, --archive DIR.

Exit 0 done, also when every break is a limit; 1 refused; 2 bad arguments, git or file error; 3 recorded, and the change went back to unverified.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from scripts import harness_card as card  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_ledger as ledger  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_level as level  # noqa: E402 - needs ROOT on sys.path
from scripts import harness_submit as submit  # noqa: E402 - needs ROOT on sys.path

HOLE_FIELDS = ("input", "breaks")
BREAK_FIELDS = ("input", "expected", "seen", "how")
SORTING_FIELDS = ("input", "sorted", "by", "why")
CONDITIONS_QUESTION = """A task will change a program. Read the task text, the acceptance conditions and the program as it is now.
Could a change meet every condition and still break the task text? Name each input for which it could, the likeliest
first, at most three: what the data are, and what the program would then do wrong. A condition only counts for what
it says; do not assume that a test checks more. If the conditions cover the task text, say so with an empty list.
Read only the files of this folder.

Task text: {text}

Acceptance conditions:
{conditions}

The program as it is now, under before/: {files}

Answer with one JSON list and nothing else, [] if you found nothing:
[{{"input": "the data or situation", "breaks": "what the program does wrong and why every condition still holds"}}]
"""
CHANGE_QUESTION = """A change claims to do what the task text says. Try to break it: find an input for which the changed
program does not do what the task text says, or does something wrong that the program did not do before. The tests of
the change pass; do not trust them, and do not report a missing test. Run the program or its functions on inputs of
your own. Report only what you saw happen. Holidays, empty results, missing files, failed queries and the second run
in a row are worth a try. Read and write only in this folder; before/ is the old state, after/ the changed one.

Task text: {text}

Acceptance conditions:
{conditions}

Changed files: {files}

Answer with one JSON list and nothing else, [] if you could not break it:
[{{"input": "...", "expected": "by the task text", "seen": "what happened", "how": "the command or code that shows it"}}]
"""


ASKED, ANSWER = "asked.json", "answer.json"
CONDITIONS, CHANGE = "conditions", "change"


class ReaderError(Exception):
    """A question that cannot be asked, or an answer that cannot be recorded."""


def _new_folder(out: Path) -> None:
    try:
        out.mkdir(parents=True)
    except FileExistsError:
        raise ReaderError(f"refused: {out} exists; name a new folder") from None


def _write_question(out: Path, what: str, task_id: str, digest: str, question: str) -> Path:
    asked = {"what": what, "task": task_id, "digest": digest}
    (out / ASKED).write_text(json.dumps(asked) + "\n", encoding="utf-8")
    path = out / "question.txt"
    path.write_text(question, encoding="utf-8")
    return path


def _asked(folder: Path, task_id: str) -> tuple[str, str]:
    """What the reader of this folder was asked about, and the digest of what it was shown."""
    try:
        asked = json.loads((folder / ASKED).read_text(encoding="utf-8"))
        what, task, digest = asked["what"], asked["task"], asked["digest"]
    except (ValueError, KeyError, TypeError):
        raise ReaderError(f"refused: {folder / ASKED} is not what this program wrote") from None
    if task != task_id or what not in (CONDITIONS, CHANGE) or not digest:
        raise ReaderError(f"refused: {folder} holds no question on card {task_id}")
    return what, digest


def _numbered(items: Sequence[str]) -> str:
    return "\n".join(f"{n}. {text}" for n, text in enumerate(items, start=1))


def ask_conditions(place: card.Place, task_id: str, out: Path) -> Path:
    """The question before approval, with the planned files as they are at the base; nothing of a change is shown."""
    found = card.load(place, task_id)
    if found.frozen is None:
        raise ReaderError("refused: freeze the conditions first")
    trees, base = level.Trees(place.root), found.opened["base"]
    planned = [level._glob(p) for p in found.opened["items"]]
    there = trees.files(base)
    files = [p for p in sorted(there) if any(g.match(p) for g in planned)]
    for name in found.opened["items"]:
        if posixpath.normpath(name) != name or any(p.startswith(name + "/") for p in there):
            raise ReaderError(f"refused: {name!r} is a folder or not a path as git names it, so nothing would be shown")
    _new_folder(out)
    for path in files:
        target = out / "before" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(level._git(place.root, "show", f"{base}:{path}"))
    question = CONDITIONS_QUESTION.format(
        text=found.opened["text"],
        conditions=_numbered(found.frozen["items"]),
        files=", ".join(files) or "none, the change adds it",
    )
    return _write_question(out, CONDITIONS, task_id, found.frozen["digest"], question)


def _accepted(place: card.Place, task_id: str) -> tuple[card.Card, str]:
    """The card and the digest of its code, if the judge accepted exactly that code at the last submit."""
    found = card.load(place, task_id)
    if not submit.accepts_last_submit(place, task_id):
        raise ReaderError("refused: the judge has not accepted the last submit of this card")
    judged, code = found._of("submitted")[-1]["digest"], card.content_digest(place, task_id)
    if judged and judged != code:
        raise ReaderError("refused: the code changed after the submit; submit it again first")
    return found, code


def ask_change(place: card.Place, task_id: str, out: Path) -> Path:
    """The question after the judge accepted, with the whole repository before and after the change."""
    found, code = _accepted(place, task_id)
    base = found.opened["base"]
    _, changed = card.changed_files(level.Trees(place.root), base)
    _new_folder(out)
    with submit.checkouts(place.root, base, changed) as trees:
        if card.digest_of(trees.after, changed) != code:
            raise ReaderError("refused: the files changed while they were copied, or git no longer tracks one of them")
        for name, tree in (("before", trees.before), ("after", trees.after)):
            shutil.copytree(tree, out / name, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    question = CHANGE_QUESTION.format(
        text=found.opened["text"],
        conditions=_numbered(found.frozen["items"] if found.frozen else []),
        files=", ".join(changed),
    )
    return _write_question(out, CHANGE, task_id, code, question)


def _entries(path: Path, fields: Sequence[str]) -> list[dict[str, str]]:
    """The entries of a JSON list, white space folded; anything but the asked form is refused, never read as empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise ReaderError(f"refused: {path} is not JSON") from None
    if not isinstance(data, list):
        raise ReaderError(f"refused: {path} is not a list")
    for entry in data:
        if not isinstance(entry, dict) or set(entry) != set(fields):
            raise ReaderError(f"refused: each entry of {path} holds {', '.join(fields)}")
        if not all(isinstance(v, str) and v.strip() for v in entry.values()):
            raise ReaderError(f"refused: an entry of {path} has an empty field")
    return [{name: " ".join(entry[name].split()) for name in fields} for entry in data]


def read_answer(path: Path, fields: Sequence[str]) -> list[str]:
    """The reader's list as one line of text per entry."""
    return ["; ".join(f"{name}: {text}" for name, text in entry.items()) for entry in _entries(path, fields)]


def read_sorting(path: Path, answer: Path) -> list[tuple[str, str, str]]:
    """How each break of this answer was sorted; a list that does not name the same inputs in order is refused."""
    entries = _entries(path, SORTING_FIELDS)
    if [e["input"] for e in entries] != [e["input"] for e in _entries(answer, BREAK_FIELDS)]:
        raise ReaderError(f"refused: {path} does not hold the inputs of {answer}, each one in its order")
    return [(e["sorted"], e["by"], e["why"]) for e in entries]


def record(
    place: card.Place, task_id: str, model: str, folder: Path, sorting: Path | None = None
) -> tuple[str, int, int]:
    """Record the answer in this folder: which question it was, how many holes or breaks it names, how many count.

    A change with a break that counts goes back to unverified; finding nothing is recorded and proves nothing. The
    breaks are written first, then the sorting, then the verdict: a record that stopped in between can be repeated,
    and until a sorting is written every break counts.
    """
    what, digest = _asked(folder, task_id)
    if not model.strip():
        raise ReaderError("refused: name the model that answered")
    if what == CONDITIONS:
        if sorting is not None:
            raise ReaderError("refused: only breaks are sorted; a hole needs a condition or a reason")
        holes = read_answer(folder / ANSWER, HOLE_FIELDS)
        card.record_reading(place, task_id, model, holes, digest)
        return what, len(holes), len(holes)
    breaks = read_answer(folder / ANSWER, BREAK_FIELDS)
    said = [] if sorting is None else read_sorting(sorting, folder / ANSWER)
    if sorting is not None:
        card.check_sorting(place, task_id, breaks, said)
    if not submit.accepts_last_submit(place, task_id):
        raise ReaderError("refused: the judge has not accepted the last submit of this card")
    judged = card.load(place, task_id)._of("submitted")[-1]["digest"] or card.content_digest(place, task_id)
    if judged != digest:
        raise ReaderError("refused: the reader was shown other code than the last submit holds; ask again")
    card.record_attack(place, task_id, model, breaks, digest)
    if said:
        card.record_sorting(place, task_id, breaks, said, digest)
    counting = (
        breaks if sorting is None else [b for b, (kind, _, _) in zip(breaks, said, strict=True) if kind != card.LIMIT]
    )
    if counting:
        broke = f"a second model ({model}) broke the accepted change"
        reasons = [f"{broke}: {text}" for text in counting]
        withheld = f"{broke}, text withheld by the secret scan"
        submit._record_verdict(place, task_id, "judge", submit.UNVERIFIED, reasons, withheld)
    return what, len(breaks), len(counting)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--store", type=Path, default=ledger.DEFAULT_STORE)
    parser.add_argument("--archive", type=Path, default=ledger.DEFAULT_ARCHIVE)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in (CONDITIONS, CHANGE):
        sub = commands.add_parser(name)
        sub.add_argument("task")
        sub.add_argument("--out", type=Path, required=True)
    sub = commands.add_parser("record")
    sub.add_argument("task")
    sub.add_argument("--model", required=True)
    sub.add_argument("--from", type=Path, required=True, dest="folder")
    sub.add_argument("--sorted", type=Path, dest="sorting", help="JSON list: which breaks count, which are limits")
    return parser


def _run(args: argparse.Namespace) -> tuple[int, str]:
    place = card.Place(args.root.resolve(), args.store, args.archive)
    if args.command == "record":
        what, found, counting = record(place, args.task, args.model, args.folder, args.sorting)
        if what == CONDITIONS:
            return 0, f"recorded {found} hole(s)\n"
        if counting:
            return 3, f"recorded {found} break(s), {counting} of them count; {args.task} is unverified again\n"
        if found:
            return 0, f"recorded {found} break(s), all limits; the verdict stands, the strict count says not passed\n"
        return 0, "recorded: nothing found, which proves nothing\n"
    ask = ask_conditions if args.command == CONDITIONS else ask_change
    return 0, f"{ask(place, args.task, args.out.resolve())}\n"


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        code, out = _run(args)
    except (ReaderError, submit.JudgeError, card.CardError, ledger.LedgerError, level.UnmatchedError) as exc:
        sys.stderr.write(f"harness_reader: {exc}\n")
        return 1
    except (level.LevelError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"harness_reader: {exc}\n")
        return 2
    except OSError as exc:
        sys.stderr.write(f"harness_reader: cannot read or write: {exc.strerror}: {exc.filename}\n")
        return 2
    sys.stdout.write(out)
    return code


if __name__ == "__main__":
    sys.exit(main())
