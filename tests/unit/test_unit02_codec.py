import struct
import sys

import numpy as np
import pytest

from hft_platform.hotpath.layout import EVENT_WIDTH
from hft_platform.hotpath.unit02_codec import decode_row, encode_row


@pytest.mark.skipif(sys.byteorder != "little", reason="packed event ABI is little-endian")
def test_packed_codec_matches_independent_little_endian_bytes():
    rng = np.random.default_rng(2)
    for _ in range(64):
        values = rng.integers(-(1 << 63), (1 << 63) - 1, size=EVENT_WIDTH, dtype=np.int64)
        encoded = np.empty_like(values)
        decoded = np.empty_like(values)
        encode_row(values, encoded)
        expected = struct.pack(f"<{EVENT_WIDTH}q", *values)
        assert encoded.tobytes() == expected
        decode_row(np.frombuffer(expected, dtype="<i8"), decoded)
        assert tuple(decoded) == struct.unpack(f"<{EVENT_WIDTH}q", expected)
