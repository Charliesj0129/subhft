"""Position checkpoint writer — periodic async serialization of PositionStore.

Atomic write (temp file + os.rename) with SHA-256 integrity hash.
Env vars:
    HFT_POSITION_CHECKPOINT_PATH  — default: .state/position_checkpoint.json
    HFT_CHECKPOINT_INTERVAL_S     — default: 60
"""

from __future__ import annotations

import asyncio
import glob as glob_mod
import hashlib
import os
import tempfile
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional
from zoneinfo import ZoneInfo

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.core.timebase import now_ns
from hft_platform.execution.fill_identity import AppliedFills
from hft_platform.utils import jsonfast

if TYPE_CHECKING:
    from hft_platform.execution.positions import PositionStore

# The SHA-256 integrity hash is computed over these bytes, so the encoder must be
# a pure function of the value (sorted keys, compact) and byte-identical to what
# earlier builds wrote; see hft_platform.utils.jsonfast for the one float caveat.
_dumps = jsonfast.dumps_sorted
_loads = jsonfast.loads

logger = get_logger("execution.checkpoint")

_TZ_TPE = ZoneInfo("Asia/Taipei")
DEFAULT_POSITION_CHECKPOINT_PATH = ".state/position_checkpoint.json"


def checkpoint_identity(*, broker_id: str, account_id: str, order_mode: str) -> Dict[str, str]:
    """Who a checkpoint belongs to: broker, account and order venue.

    The checkpoint lives at one fixed path that sim and live share, so a sim
    run's positions and PnL aggregates used to restore into a live store with
    nothing to tell them apart. The venue is ``live`` or ``paper``: ``sim`` and
    ``disabled`` both place nothing on the real account, so switching between
    them keeps the book. The account is stored as a digest so the file and the
    mismatch log never carry the account number.
    """
    mode = (order_mode or "").strip().lower()
    venue = "live" if mode in ("live", "real") else "paper"
    account_digest = hashlib.sha256(str(account_id or "").encode("utf-8")).hexdigest()[:16]
    return {"broker": str(broker_id or "").lower(), "account": account_digest, "venue": venue}


def checkpoint_identity_mismatch(data: Dict[str, Any], expected: Optional[Dict[str, str]]) -> list[str]:
    """Identity fields on which *data* differs from *expected*; empty when it may be restored.

    A checkpoint written before identities existed has no ``identity`` and is
    accepted once: the next write stamps it. No *expected* identity means the
    caller cannot vouch for one, which also accepts.
    """
    if not expected:
        return []
    stored = data.get("identity")
    if not isinstance(stored, dict):
        return []
    return sorted(k for k, v in expected.items() if stored.get(k) != v)


def checkpoint_applied_fills(data: Dict[str, Any]) -> Optional[AppliedFills]:
    """Which deals the checkpoint's positions contain; None when it does not say so in full."""
    record = data.get("applied_fills")
    if (
        not isinstance(record, dict)
        or type(record.get("cut_ns")) is not int
        or not isinstance(record.get("fills"), list)
    ):
        return None
    fills: Dict[str, int] = {}
    for row in record["fills"]:
        if not isinstance(row, list) or len(row) != 2 or not isinstance(row[0], str) or type(row[1]) is not int:
            return None
        fills[row[0]] = row[1]
    return AppliedFills(record["cut_ns"], fills)


def _taifex_trading_date() -> str:
    """Return TAIFEX trading date (YYYYMMDD).

    Futures night session (15:00-05:00) belongs to the PREVIOUS calendar date.
    If current Taipei time is between 00:00 and 05:00, use D-1.
    """
    now = datetime.fromtimestamp(timebase.now_s(), tz=_TZ_TPE)
    if now.hour < 5:
        now = now - timedelta(days=1)
    return now.strftime("%Y%m%d")


class PositionCheckpointWriter:
    """Periodically serialize PositionStore to JSON with atomic write + SHA-256."""

    __slots__ = (
        "_store",
        "_path",
        "_interval_s",
        "_trading_date_provider",
        "identity",
        "running",
    )

    def __init__(
        self,
        store: PositionStore,
        path: Optional[str] = None,
        interval_s: Optional[float] = None,
        trading_date_provider: Optional[Callable[[], str]] = None,
    ) -> None:
        self._store = store
        self._path = path or os.getenv(
            "HFT_POSITION_CHECKPOINT_PATH",
            DEFAULT_POSITION_CHECKPOINT_PATH,
        )
        self._interval_s = float(interval_s if interval_s is not None else os.getenv("HFT_CHECKPOINT_INTERVAL_S", "60"))  # type: ignore[arg-type]
        self._trading_date_provider: Callable[[], str] = trading_date_provider or _taifex_trading_date
        #: ``checkpoint_identity()`` of the running engine, set by bootstrap once
        #: the account is known. Written into every checkpoint when set.
        self.identity: Optional[Dict[str, str]] = None
        self.running = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Run the periodic checkpoint loop until ``self.running`` is cleared."""
        self.running = True
        logger.info(
            "checkpoint_writer_started",
            path=self._path,
            interval_s=self._interval_s,
        )
        loop = asyncio.get_running_loop()
        try:
            while self.running:
                await asyncio.sleep(self._interval_s)
                if not self.running:
                    break
                try:
                    await loop.run_in_executor(None, self.write_checkpoint)
                except Exception:
                    logger.exception("checkpoint_write_failed")
        finally:
            self.running = False

    def write_checkpoint(self) -> str:
        """Serialize current positions to disk atomically.

        Returns the path written.

        Acquires _fill_lock via snapshot_checkpoint_state() to copy positions,
        recovery positions and portfolio aggregates at the same fill boundary.

        Both views come out of ONE lock acquisition. Taking them separately --
        ``snapshot_positions()`` under the lock, then reading
        ``_store._recovery_positions`` bare, as this used to -- has two failure
        modes, and the silent one is the worse:

        * ``_seed_from_recovery`` pops a recovery entry into ``positions``
          inside its own critical section. Between the two reads, a key popped
          from recovery and added to positions is in *neither* snapshot, so the
          position vanishes from the checkpoint with a valid sha256 and no
          error. The restart after that reads a checkpoint that is simply
          missing a position.
        * Iterating the live dict while another thread pops raises
          ``RuntimeError: dictionary changed size during iteration``, which the
          caller swallows as ``checkpoint_write_failed`` -- durable state then
          ages up to a full write interval.

        The aggregate values must be captured under that same lock: a fill
        between the position copy and an unlocked aggregate read otherwise
        produces an internally inconsistent checkpoint.
        """
        applied: Optional[AppliedFills] = None
        if callable(getattr(type(self._store), "snapshot_for_checkpoint", None)):
            state, applied = self._store.snapshot_for_checkpoint()
        else:
            state = self._store.snapshot_checkpoint_state()
        snapshot, recovery, peak_equity, total_realized_pnl = state

        positions_payload: Dict[str, Any] = {}
        for key, pos in snapshot.items():
            entry: Dict[str, Any] = {
                "symbol": pos.symbol,
                "net_qty": pos.net_qty,
                "avg_price_scaled": pos.avg_price_scaled,
                "realized_pnl_scaled": pos.realized_pnl_scaled,
                "fees_scaled": pos.fees_scaled,  # M1: include accumulated fees
            }
            if pos.avg_price_scaled < 0:
                entry["unknown_basis"] = True
            positions_payload[key] = entry

        # M4: Also persist pending recovery positions that haven't been merged
        # into live positions yet (no fills received since restart). Without this,
        # a restart-without-fills followed by checkpoint would erase recovery data.
        for rkey, rdata in recovery.items():
            if rkey in positions_payload:
                raise ValueError("recovery position key collision with live position; checkpoint not written")
            avg_price = rdata.get("avg_price_scaled", 0)
            positions_payload[rkey] = {
                "symbol": rdata.get("symbol", rkey.split(":")[-1]),
                "net_qty": rdata["net_qty"],
                "avg_price_scaled": avg_price,
                "realized_pnl_scaled": rdata.get("realized_pnl_scaled", 0),
                "fees_scaled": rdata.get("fees_scaled", 0),
                "unknown_basis": avg_price < 0,
            }

        body_obj = {
            "trading_date": self._trading_date_provider(),
            "timestamp_ns": now_ns(),
            # M2: persist portfolio aggregates so StormGuard drawdown survives crash recovery
            "peak_equity_scaled": peak_equity,
            "total_realized_pnl_scaled": total_realized_pnl,
            "positions": positions_payload,
        }
        if self.identity:
            body_obj["identity"] = dict(self.identity)
        if applied is not None:
            body_obj["applied_fills"] = {
                "cut_ns": applied.cut_ns,
                "fills": [list(row) for row in applied.fills.items()],
            }
        body_bytes = _dumps(body_obj)
        sha = hashlib.sha256(body_bytes).hexdigest()

        # Rebuild with hash included
        body_obj["sha256"] = sha
        final_bytes = _dumps(body_obj)

        # Ensure parent directory exists
        parent = os.path.dirname(self._path)  # type: ignore[type-var]
        if parent:
            os.makedirs(parent, exist_ok=True)

        # Atomic write: write to temp then rename.
        #
        # Bug b5ee9c76 (2026-04-25) regressed this path by introducing a
        # raw ``os.close(fd)`` followed by a ``finally``-block ``_is_closed``
        # probe + second ``os.close(fd)``. Between the two ``close`` calls
        # the kernel reused the freed fd integer for the WAL batch-timer
        # daemon thread's brand-new ``tempfile.mkstemp`` fd, and the
        # second ``os.close`` ripped that fd out from under the WAL
        # writer — surfacing as ``[Errno 9] Bad file descriptor`` on its
        # next ``write/flush/fsync``. Switching to ``with os.fdopen(fd, "wb")``
        # mirrors the 7 sibling sites (``fill_dlq``, ``gateway/dedup``,
        # ``router``, ``canary``, ``recorder/_loader_*``) and guarantees fd
        # ownership transfers cleanly to the file object: it is closed
        # exactly once, on both the success and exception paths.
        fd, tmp_path = tempfile.mkstemp(
            dir=parent or ".",
            prefix=".ckpt_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(final_bytes)
                f.flush()
                # Durability: fsync MUST happen before close+rename so the
                # data is on stable storage prior to the atomic rename.
                os.fsync(f.fileno())
            os.rename(tmp_path, self._path)  # type: ignore[arg-type]
        except BaseException:
            # ``with`` already closed the fd. Only the temp path may still
            # be on disk if rename failed or the write/fsync raised.
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise

        logger.info(
            "checkpoint_written",
            path=self._path,
            positions=len(positions_payload),
            sha256=sha,
        )
        return self._path  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Static loader
    # ------------------------------------------------------------------

    @staticmethod
    def load_checkpoint(path: str) -> Optional[Dict[str, Any]]:
        """Load and verify a checkpoint file.

        Also cleans up stale ``.ckpt_*.tmp`` files left by hard crashes
        (SIGKILL / power loss between fsync and rename).

        Returns the parsed dict if valid, or ``None`` on missing / corrupt file.
        """
        # Clean stale tmp files from previous crashed writes
        parent = os.path.dirname(path) or "."
        for tmp in glob_mod.glob(os.path.join(parent, ".ckpt_*.tmp")):
            try:
                os.unlink(tmp)
                logger.info("checkpoint_stale_tmp_cleaned", path=tmp)
            except OSError:
                pass

        if not os.path.exists(path):
            return None

        try:
            with open(path, "rb") as fh:
                raw = fh.read()
            data = _loads(raw)
        except Exception:
            logger.warning("checkpoint_load_failed", path=path)
            return None

        stored_sha = data.pop("sha256", None)
        if stored_sha is None:
            logger.warning("checkpoint_missing_sha256", path=path)
            return None

        verify_bytes = _dumps(data)
        computed_sha = hashlib.sha256(verify_bytes).hexdigest()
        if computed_sha != stored_sha:
            logger.warning(
                "checkpoint_sha256_mismatch",
                path=path,
                expected=stored_sha,
                computed=computed_sha,
            )
            return None

        data["sha256"] = stored_sha
        return data

    @staticmethod
    def clear_checkpoint(path: str | None = None) -> bool:
        """Remove checkpoint file for graceful position reset.

        Returns True if file was deleted, False if it didn't exist.
        Logs the operation for audit trail.
        """
        resolved_path = (
            path
            if path
            else os.getenv(
                "HFT_POSITION_CHECKPOINT_PATH",
                DEFAULT_POSITION_CHECKPOINT_PATH,
            )
        )
        assert resolved_path is not None  # always has a default
        if os.path.exists(resolved_path):
            os.unlink(resolved_path)
            logger.warning(
                "checkpoint_cleared",
                path=resolved_path,
                msg="Position checkpoint deleted via programmatic reset",
            )
            return True
        logger.info("checkpoint_clear_no_file", path=resolved_path)
        return False
