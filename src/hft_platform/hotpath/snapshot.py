"""Project loop-owned R47 state into a stopped kernel at a recovery boundary."""

from __future__ import annotations

from typing import Any

from hft_platform.hotpath import r47 as K
from hft_platform.hotpath.risk import RK_NET


def seed_strategy(engine: Any, strategy: Any, position_store: Any, ingress: Any) -> None:
    st = engine.state["st"]
    fl = engine.state["fl"]
    g = engine.state["g"]
    engine.books[:] = ingress.books
    engine.imb[:] = ingress.imb
    for symbol, s in engine.symbol_ids.items():
        st[s].fill(0)
        fl[s].fill(0)
        fl[s, K.FL_PE_H] = 1.0
        fl[s, K.FL_MFG_STD] = 1.0
        net = int(position_store.net_qty_for_symbol(symbol, strategy.strategy_id))
        engine.rk[s, RK_NET] = net
        st[s, K.ST_CTX_POS] = net
        st[s, K.ST_POS] = strategy._local_pos.get(symbol, net)
        st[s, K.ST_POS_SET] = int(symbol in strategy._local_pos or net != 0)
        st[s, K.ST_ENABLED] = 1
        st[s, K.ST_PEND_B] = strategy._pending_buy.get(symbol, 0)
        st[s, K.ST_PEND_S] = strategy._pending_sell.get(symbol, 0)
        st[s, K.ST_LAST_BID] = strategy._last_bid.get(symbol, 0) or 0
        st[s, K.ST_LAST_ASK] = strategy._last_ask.get(symbol, 0) or 0
        st[s, K.ST_LAST_Q_NS] = strategy._last_quote_ns.get(symbol, 0)
        st[s, K.ST_TRK_B] = bool(strategy._inflight_buy_oids.get(symbol) or strategy._active_buy_oid.get(symbol))
        st[s, K.ST_TRK_S] = bool(strategy._inflight_sell_oids.get(symbol) or strategy._active_sell_oid.get(symbol))
        feature = strategy._feature_cache.get(symbol)
        if feature is not None:
            st[s, K.ST_FE_HAS_PREV] = 1
            st[s, K.ST_FE_L1B] = int(feature[8])
            st[s, K.ST_FE_L1A] = int(feature[9])
            st[s, K.ST_FE_PPM] = int(feature[10])
        pe = strategy._pe_states.get(symbol)
        engine.state["pe_q"][s].fill(0)
        engine.state["pe_dq"][s].fill(0)
        engine.state["pe_cnt"][s].fill(0)
        if pe is not None:
            st[s, K.ST_PE_QLEN] = pe._qi_len
            st[s, K.ST_PE_DQLEN] = len(pe._pat_deque)
            st[s, K.ST_PE_WARM] = pe._warmup_done
            start = pe._qi_len - len(pe._qi_buf)
            for i, qi in enumerate(pe._qi_buf):
                engine.state["pe_q"][s, (start + i) % K.PE_D] = round(qi * 1_000_000)
            for i, pattern in enumerate(pe._pat_deque):
                engine.state["pe_dq"][s, i] = pattern
            engine.state["pe_cnt"][s] = pe._pattern_counts
            fl[s, K.FL_PE_H] = pe._h
        mfg = strategy._mfg_states.get(symbol)
        if mfg is not None:
            st[s, K.ST_MFG_COUNT] = mfg._update_count
            st[s, K.ST_MFG_WARM] = mfg._warmed_up
            fl[s, K.FL_MFG_EMA] = mfg._signed_flow_ema
            fl[s, K.FL_MFG_STD] = mfg._flow_std_ema
            fl[s, K.FL_MFG_Z] = mfg._capitulation_z
    g[K.G_STATS] = strategy._stats_count
    g[K.G_QIW_B] = strategy._qi_widen_bid
    g[K.G_QIW_S] = strategy._qi_widen_ask
