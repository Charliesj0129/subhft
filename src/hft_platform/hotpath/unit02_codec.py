"""Fixed-width packed event row copies for little-endian hosts.

Callers must supply contiguous int64 arrays of at least EVENT_WIDTH elements.
The byte order of the resulting memory matches ingest._ROW only on little-endian
hosts. These kernels are not connected to a production service.
"""

from numba import njit

from hft_platform.hotpath.layout import EVENT_WIDTH


@njit(cache=True, nogil=True)
def encode_row(source, encoded):
    for i in range(EVENT_WIDTH):
        encoded[i] = source[i]


@njit(cache=True, nogil=True)
def decode_row(encoded, decoded):
    for i in range(EVENT_WIDTH):
        decoded[i] = encoded[i]
