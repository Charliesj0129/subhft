import numpy as np
import pytest

from hft_platform.hotpath import layout as lyt
from hft_platform.hotpath.unit02_schema import valid_packed_event


def valid_tick():
    row = np.zeros(lyt.EVENT_WIDTH, dtype=np.int64)
    row[lyt.EV_KIND] = lyt.KIND_TICK
    row[lyt.EV_LAST_PX] = 1_001_500
    row[lyt.EV_LAST_QTY] = 2
    return row


def test_packed_schema_accepts_tick_scaled_integers():
    assert valid_packed_event(valid_tick())


@pytest.mark.parametrize("field,value", [(lyt.EV_KIND, 99), (lyt.EV_LAST_PX, 0), (lyt.EV_LAST_QTY, -1)])
def test_packed_schema_rejects_invalid_tick(field, value):
    row = valid_tick()
    row[field] = value
    assert not valid_packed_event(row)


def test_packed_schema_checks_both_book_sides():
    row = valid_tick()
    row[lyt.EV_KIND] = lyt.KIND_BIDASK
    row[lyt.EV_N_BID] = 1
    row[lyt.EV_N_ASK] = 1
    row[lyt.EV_BID_PX] = 1_000_000
    row[lyt.EV_ASK_PX] = 1_010_000
    assert valid_packed_event(row)
    row[lyt.EV_ASK_QTY] = -1
    assert not valid_packed_event(row)


def test_packed_schema_rejects_wrong_width():
    assert not valid_packed_event(np.zeros(lyt.EVENT_WIDTH - 1, dtype=np.int64))
