"""IPC primitives for cross-process communication."""

from pathlib import Path

# Linux POSIX shared memory mount. Journal rings use O_EXCL and mode 0600,
# and snapshot publishers use mkstemp for atomic replacement.
SHM_ROOT = Path("/dev/shm")  # nosec B108
