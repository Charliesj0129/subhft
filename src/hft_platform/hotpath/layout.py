"""Field offsets of the packed int64 records that cross the hot-path rings.

Every record is one row of an int64 array, so a slot is 32 x 8 = 256 bytes,
four cache lines, and the kernel reads it with no Python object in sight.
Prices are scaled integers (x10000 for TAIFEX futures, Precision Law).

Command rows carry three raw TSC stamps for the admission windows:
CMD_T0_TSC is read at the top of the per-intent loop in kernel.emit_intents,
before risk (0 when the writer is not an intent loop); CMD_DONE_TSC is read
just before the row is published; CMD_TAKE_TSC is written by the consumer
into its own copy of the row (kernel.take_cmd), never into the ring slot, so
the producer's cache lines stay producer-owned.

Order-window stamps (raw TSC, 0 = the stage was not stamped):
  EV_CB_TSC        event word: the broker callback's stamp, passed to
                   QuotePacker (cb_tsc), before the ring commit
  CMD_CB_TSC       producer: EV_CB_TSC carried from the event row
  CMD_R47_T0/T1    producer: read around the kernel R47 on_stats call
  CMD_VERDICT_TSC  consumer: take_checked, after the HALT/deadline checks, nogil
  CMD_GIL_TSC      consumer: after take_checked returns and the GIL is held
  CMD_SDK_TSC      consumer: where the SDK place_order call is (or would be) made
The producer writes words up to CMD_R47_T1 into the slot (0 when not
stamped). CMD_TAKE_TSC and the consumer words CMD_VERDICT_TSC..CMD_SDK_TSC
are written into the consumer's copy only, so the ring slot keeps them at
zero. CMD_VIEW_WIDTH bounds the fields HotPathEngine.take_commands exposes.
"""

from __future__ import annotations

EVENT_WIDTH = 32
MAX_LEVELS = 5

EV_SEQ = 0
EV_KIND = 1
EV_SYM = 2
EV_EXCH_TS = 3
EV_INGEST_TSC = 4
EV_N_BID = 5
EV_N_ASK = 6
EV_BID_PX = 7
EV_BID_QTY = EV_BID_PX + MAX_LEVELS
EV_ASK_PX = EV_BID_QTY + MAX_LEVELS
EV_ASK_QTY = EV_ASK_PX + MAX_LEVELS
EV_LAST_PX = EV_ASK_QTY + MAX_LEVELS
EV_LAST_QTY = EV_LAST_PX + 1
EV_LOCAL_TS = EV_LAST_QTY + 1
EV_CB_TSC = EV_LOCAL_TS + 1
EV_SOURCE_SEQ = 31
DECISION_WIDTH = 6

KIND_TICK = 1
KIND_BIDASK = 2

BOOK_EXCH_TS = 0
BOOK_N_BID = 1
BOOK_N_ASK = 2
BOOK_BEST_BID = 3
BOOK_BEST_ASK = 4
BOOK_BID_DEPTH = 5
BOOK_ASK_DEPTH = 6
BOOK_MID_X2 = 7
BOOK_SPREAD = 8
BOOK_LAST_PX = 9
BOOK_LAST_QTY = 10
BOOK_VERSION = 11
BOOK_BID_PX = 12
BOOK_BID_QTY = BOOK_BID_PX + MAX_LEVELS
BOOK_ASK_PX = BOOK_BID_QTY + MAX_LEVELS
BOOK_ASK_QTY = BOOK_ASK_PX + MAX_LEVELS
BOOK_WIDTH = BOOK_ASK_QTY + MAX_LEVELS

CMD_WIDTH = 32
CMD_KIND = 0
CMD_SYM = 1
CMD_SIDE = 2
CMD_PRICE = 3
CMD_QTY = 4
CMD_INTENT_ID = 5
CMD_CMD_ID = 6
CMD_CREATED_NS = 7
CMD_DEADLINE_MONO = 8
CMD_SG_STATE = 9
CMD_DECISION_PRICE = 10
CMD_INGEST_TSC = 11
CMD_REASON = 12
CMD_AUX0 = 13
CMD_AUX1 = 14
CMD_DONE_TSC = 15
CMD_T0_TSC = 16
CMD_TAKE_TSC = 17
CMD_VIEW_WIDTH = CMD_TAKE_TSC + 1
CMD_CB_TSC = 18
CMD_R47_T0 = 19
CMD_R47_T1 = 20
CMD_VERDICT_TSC = 21
CMD_GIL_TSC = 22
CMD_SDK_TSC = 23
CMD_DISPATCH_EPOCH = 24

OP_NEW = 1
OP_CANCEL_SIDE = 2
OP_CANCEL_SIDE_STALE = 3
OP_SLOW_INTENT = 4
OP_REJECT = 5

FB_WIDTH = 16
FB_AFTER_EVENT = 8
FB_KIND = 0
FB_SYM = 1
FB_SIDE = 2
FB_QTY = 3
FB_REMAINING = 4
FB_FLAGS = 5
FB_V0 = 6
FB_V1 = 7

FBK_FILL = 1
FBK_TERMINAL = 2
FBK_RISK_FEEDBACK = 3
FBK_GAP = 4
FBK_CTX_POS = 5
FBK_TRACKED = 6
FBK_SYMBOL_ENABLE = 7
FBK_NET_POS = 8
FBK_FEATURE_FLAGS = 9
FBK_R47_POSITION = 10
FBK_R47_PENDING = 11
FBK_R47_QUOTES = 12
FBK_R47_CLOCK = 13
QUALITY_GAP = 1
QUALITY_STATE_RESET = 2

FBF_SKIP_DECREMENT = 1
FBF_WAS_APPROVED = 2
FBF_SIDE_NONE = 4

SIDE_BUY = 0
SIDE_SELL = 1
