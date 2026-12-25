"""Recover from damaged and interrupted segments with the real WAL loader.

Two campaigns, never added together:

``cases`` runs deterministic in-process cases. Each puts one segment file in the state a
crash can leave, then calls the loader's own ``process_single_file``: claim, read,
verify, decode, deduplicate, insert, marker, quarantine or archive. The files may live
in memory so that ten million cases finish; this checks recovery decisions, not durability.

``kills`` sends SIGKILL to real processes on a real filesystem at random moments: a
writer that acknowledges each durable segment through a pipe, and a loader that is
replaying what the writer left. It covers process death, not power loss.

The stand-in ClickHouse stores a block once per deduplication token, as the engine does
with the repository's window setting (``t3_wal_clickhouse_parity.py`` checks that).
Every case must end with each committed row stored exactly once, or, for a damaged
file, with nothing stored and the damaged bytes preserved in quarantine. Stale bytes
that replace the whole file with another complete segment are that segment, not damage:
its rows must be stored exactly once.
"""

import argparse
import hashlib
import os
import random
import shutil
import signal
import struct
import tempfile
import time
from collections import Counter
from functools import partial
from multiprocessing import get_context
from pathlib import Path

from t3_wal_data import block_mismatches, emit, market_columns, quiet_logs

from hft_platform.recorder.loader import WALLoaderService
from hft_platform.recorder.wal import WALBatchWriter
from hft_platform.recorder.wal_segment import MarketColumns, columns_from_rows, encode_segment, rows_from_columns

DAMAGE = ("truncated", "zero_tail", "stale_tail", "bit_flip", "lost_range", "extended")
SHAPES = ("incremental", "redrawn")
INTERRUPTED = (
    "unpublished_temporary",
    "published_temporary_left",
    "before_insert",
    "insert_response_lost",
    "before_marker",
    "after_marker",
    "archived_not_unlinked",
)


def recorder_batch(rows: int, seed: int, shape: str) -> MarketColumns:
    """Columns as the service builds them from rows, naming only the instruments present."""
    return columns_from_rows(rows_from_columns(market_columns(rows, seed, shape)))


class Killed(BaseException):
    """Stands for the process dying at this call."""


class StandInClickHouse:
    def __init__(self) -> None:
        self.blocks: dict[str, bytes] = {}
        self.markers: set[str] = set()
        self.die_at = ""

    def _reach(self, point: str) -> None:
        if self.die_at == point:
            self.die_at = ""
            raise Killed(point)

    def command(self, _query, parameters):
        return int(parameters["hash"] in self.markers)

    def raw_insert(self, _table, _names, payload, fmt, settings):
        self._reach("before_insert")
        self.blocks.setdefault(settings["insert_deduplication_token"], bytes(payload))
        self._reach("insert_response_lost")

    def insert(self, _table, data, column_names):
        self._reach("before_marker")
        self.markers.add(data[0][1])
        self._reach("after_marker")


def damaged(kind: str, image: bytes, stale: bytes, rng: random.Random) -> bytes:
    at = rng.randrange(len(image))
    if kind == "truncated":
        return image[:at]
    if kind == "zero_tail":
        return image[:at] + bytes(len(image) - at)
    if kind == "stale_tail":
        return image[:at] + stale[at : len(image)].ljust(len(image) - at, b"\0")
    if kind == "bit_flip":
        return image[:at] + bytes((image[at] ^ (1 << rng.randrange(8)),)) + image[at + 1 :]
    if kind == "lost_range":
        size = rng.choice((16, 64, 512))
        start = at - at % size
        return (image[:start] + bytes(size) + image[start + size :])[: len(image)]
    return image + stale[: 1 + at % 64]


def run_cases(job: tuple[str, int, int, int]) -> Counter:
    directory, seed, first, count = job
    quiet_logs()
    os.environ["HFT_WAL_USE_MANIFEST"] = "0"
    rng = random.Random(f"{seed}:{first}")
    tally: Counter = Counter()
    root = Path(tempfile.mkdtemp(dir=directory, prefix="t3-cases-"))
    archive, corrupt = root / "archive", root / "corrupt"
    archive.mkdir()
    corrupt.mkdir()
    try:
        images = []
        for index in range(32):
            columns = recorder_batch(rng.randrange(1, 60), rng.randrange(2**31), rng.choice(SHAPES))
            images.append((columns, b"".join(encode_segment(columns, f"{seed}:{first}:{index}"))))
        verified: dict[tuple[int, str], bool] = {}
        for case in range(first, first + count):
            pick = rng.randrange(32)
            columns, image = images[pick]
            name = f"batch_{10**18 + case}_{pick}.walb"
            path = root / name
            client = StandInClickHouse()
            loader = WALLoaderService(str(root), str(archive))
            loader._insert_max_retries = 1
            loader.ch_client = client
            kind = rng.choice(DAMAGE) if case % 10 < 7 else rng.choice(INTERRUPTED)
            content = damaged(kind, image, images[pick - 1][1], rng) if kind in DAMAGE else image
            if kind == "stale_tail" and content == images[pick - 1][1]:
                pick -= 1
                columns, image = images[pick]
                tally["replaced_by_another_whole_segment"] += 1
            whole = content == image
            expected = int(whole)
            if kind == "unpublished_temporary":
                path = root / "tmp_unpublished.tmp"
                expected = 0
            path.write_bytes(content)
            if kind == "published_temporary_left":
                os.link(path, root / "tmp_left.tmp")
            elif kind == "archived_not_unlinked":
                client.markers.add(hashlib.sha256(image[:-32]).hexdigest())
                client.blocks["earlier"] = b""
                os.link(path, archive / name)
            elif kind in INTERRUPTED and kind != "unpublished_temporary":
                client.die_at = kind
                try:
                    loader._process_single_file(str(path), force=True)
                    tally["failed"] += 1
                except Killed:
                    loader = WALLoaderService(str(root), str(archive))
                    loader.ch_client = client
            for pending in loader._get_new_files():
                loader._process_single_file(pending, force=True)
            stored = list(client.blocks.values())
            good = len(stored) == expected
            for payload in stored:
                key = (pick, hashlib.blake2b(payload).hexdigest())
                if payload and key not in verified:
                    verified[key] = block_mismatches(payload, columns) == 0
                good &= not payload or verified[key]
            quarantined = [entry.read_bytes() for entry in corrupt.iterdir()]
            archived = [entry.read_bytes() for entry in archive.iterdir()]
            good &= quarantined == ([] if whole else [content]) and archived == ([image] if expected else [])
            good &= not (root / name).exists()
            tally["cases"] += 1
            tally[kind] += 1
            tally["failed"] += not good
            tally["damage_left_file_unchanged"] += kind in DAMAGE and whole
            for directory in (archive, corrupt):
                for entry in directory.iterdir():
                    entry.unlink()
            for entry in root.glob("tmp*"):
                entry.unlink()
    finally:
        shutil.rmtree(root)
    return tally


class DiskClickHouse:
    """Survives the loader's death: one exclusively created file per token and marker."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _create(self, name: str, content: bytes) -> None:
        temporary = self.directory / f"{os.getpid()}.partial"
        temporary.write_bytes(content)
        try:
            os.link(temporary, self.directory / name)
        except FileExistsError:
            pass
        temporary.unlink()

    def command(self, _query, parameters):
        return int((self.directory / f"{parameters['hash']}.marker").exists())

    def raw_insert(self, _table, _names, payload, fmt, settings):
        self._create(settings["insert_deduplication_token"].split(":")[1] + ".block", bytes(payload))

    def insert(self, _table, data, column_names):
        self._create(f"{data[0][1]}.marker", b"")


def write_until_killed(root: Path, sources: list, pipe: int) -> None:
    """Acknowledge each segment only after the writer has returned from both fsyncs."""
    writer = WALBatchWriter(str(root))
    for index, columns in enumerate(sources):
        writer._publish_segment(columns, {}, {})
        os.write(pipe, struct.pack("<I", index))
    signal.pause()


def make_loader(root: Path, engine: Path) -> WALLoaderService:
    loader = WALLoaderService(str(root), str(root / "archive"))
    loader._loader_concurrency = 1
    loader.ch_client = DiskClickHouse(engine)
    return loader


def fork_and_kill(action, delay: float) -> bool:
    pid = os.fork()
    if pid == 0:
        try:
            action()
            os._exit(0)
        except BaseException:
            os._exit(3)
    time.sleep(delay)
    os.kill(pid, signal.SIGKILL)
    _, status = os.waitpid(pid, 0)
    if os.WIFEXITED(status) and os.WEXITSTATUS(status):
        raise RuntimeError("the child failed by itself")
    return os.WIFSIGNALED(status)


def run_kills(directory: str, trials: int, seed: int) -> Counter:
    rng = random.Random(seed)
    tally: Counter = Counter()
    os.environ["HFT_WAL_BINARY_MARKET_DATA"] = "1"
    sources = [recorder_batch(rng.randrange(200, 3000), index * 1_000_003, SHAPES[index % 2]) for index in range(24)]
    by_first_sequence = {int(columns.seq_no[0]): columns for columns in sources}
    run_cases((directory, seed, 0, 20))
    for _ in range(trials):
        root = Path(tempfile.mkdtemp(dir=directory, prefix="t3-kill-"))
        try:
            (root / "archive").mkdir()
            engine = root / "engine"
            engine.mkdir()
            reader, pipe = os.pipe()
            killed = fork_and_kill(partial(write_until_killed, root, sources, pipe), rng.uniform(0.002, 0.5))
            tally["writer_kills"] += killed
            os.close(pipe)
            with os.fdopen(reader, "rb") as stream:
                acknowledged = len(stream.read()) // 4
            published = len(list(root.glob("batch_*.walb")))
            tally["writer_killed_before_last_segment"] += published < len(sources)
            tally["temporary_files_left"] += len(list(root.glob("tmp*.tmp")))
            for _ in range(2):
                loader = make_loader(root, engine)
                killed = fork_and_kill(partial(loader.process_files, True), rng.uniform(0.001, 0.12))
                tally["loader_kills"] += killed
            loader = make_loader(root, engine)
            loader._load_manifest()
            loader._claim_registry.recover_stale_claims()
            loader.process_files(force=True)
            stored: Counter = Counter()
            for block in engine.glob("*.block"):
                payload = block.read_bytes()
                matches = [
                    first for first, source in by_first_sequence.items() if not block_mismatches(payload, source)
                ]
                tally["corrupt_blocks"] += len(matches) != 1
                stored.update(matches)
            first_sequences = list(by_first_sequence)
            tally["acknowledged_segments"] += acknowledged
            tally["acknowledged_lost"] += sum(not stored[first] for first in first_sequences[:acknowledged])
            tally["duplicates"] += sum(count - 1 for count in stored.values())
            tally["published_lost"] += abs(sum(stored.values()) - published)
            tally["quarantined"] += len(list((root / "corrupt").glob("*"))) if (root / "corrupt").is_dir() else 0
            tally["not_drained"] += len(list(root.glob("batch_*.walb")))
            tally["trials"] += 1
        finally:
            shutil.rmtree(root)
    failures = ("corrupt_blocks", "acknowledged_lost", "duplicates", "published_lost", "quarantined", "not_drained")
    tally["failed"] = sum(tally[name] for name in failures)
    return tally


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("campaign", choices=("cases", "kills"))
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--directory", required=True, help="a disk for kills; memory is enough for cases")
    args = parser.parse_args()
    quiet_logs()
    start = time.monotonic()
    tally: Counter = Counter()
    if args.campaign == "kills":
        tally = run_kills(args.directory, args.count, args.seed)
    else:
        step = 5000
        jobs = [
            (args.directory, args.seed, first, min(step, args.count - first)) for first in range(0, args.count, step)
        ]
        with get_context("spawn").Pool(args.workers) as pool:
            for part in pool.imap_unordered(run_cases, jobs):
                tally.update(part)
    emit(
        campaign=args.campaign,
        seed=args.seed,
        seconds=round(time.monotonic() - start, 1),
        **dict(sorted(tally.items())),
    )
    if tally["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
