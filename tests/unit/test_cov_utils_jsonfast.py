"""dumps_sorted reports unencodable input as TypeError, like dumps."""

from __future__ import annotations

import pytest

from hft_platform.utils import jsonfast


def _cyclic_list() -> list:
    cyclic: list = []
    cyclic.append(cyclic)
    return cyclic


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("a" + chr(0xD800), id="lone-surrogate"),
        pytest.param(_cyclic_list(), id="cyclic"),
    ],
)
def test_dumps_sorted_converts_encoder_failures_to_type_error(payload):
    with pytest.raises(TypeError):
        jsonfast.dumps_sorted({"payload": payload})
