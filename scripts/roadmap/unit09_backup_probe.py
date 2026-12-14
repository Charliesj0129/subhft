"""Check local WAL backup and restore bytes, not the production backup system."""

import argparse
import hashlib
import shutil
import tempfile
from pathlib import Path

from hft_platform.recorder.wal import WALBatchWriter


def hashes(directory: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.glob("*.jsonl")}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", default="/tmp")
    parser.add_argument("--rows", type=int, default=100_000)
    args = parser.parse_args()
    if args.rows < 1:
        parser.error("--rows must be positive")
    with tempfile.TemporaryDirectory(dir=args.directory, prefix="unit09-backup-") as directory:
        root = Path(directory)
        source, backup, restored = (root / name for name in ("source", "backup", "restored"))
        source.mkdir()
        backup.mkdir()
        restored.mkdir()
        writer = WALBatchWriter(str(source))
        writer._timer_running = False
        writer._timer_thread.join(timeout=2)
        if writer._timer_thread.is_alive():
            raise RuntimeError("timer did not stop")
        writer._metrics = None
        writer._file_max_bytes = 64 * 1024
        writer._write_batch_sync({"orders": [{"sequence": i, "price_scaled": 10_000 + i} for i in range(args.rows)]}, 0)
        original = hashes(source)
        for path in source.glob("*.jsonl"):
            shutil.copyfile(path, backup / path.name)
        for path in backup.glob("*.jsonl"):
            shutil.copyfile(path, restored / path.name)
        copied, recovered = hashes(backup), hashes(restored)
        mismatches = sum(
            original.get(name) != copied.get(name) or original.get(name) != recovered.get(name) for name in original
        )
        mismatches += len(set(copied) ^ set(original)) + len(set(recovered) ^ set(original))
        print(f"rows={args.rows} files={len(original)} hash_mismatches={mismatches}")
        if not original or mismatches:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
