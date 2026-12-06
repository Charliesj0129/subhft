"""Per-symbol limiter must not admit symbols it cannot track."""

from hft_platform.core.rate_limiter import PerSymbolRateLimiter, PerSymbolRateResult


def test_per_symbol_rate_limit_rejects_untracked_symbol_at_capacity() -> None:
    limiter = PerSymbolRateLimiter(soft_limit=1, hard_limit=2, window_s=10, max_symbols=1)
    limiter.record("FIRST")
    assert limiter.check("FIRST") == PerSymbolRateResult.SOFT
    assert limiter.check("SECOND") == PerSymbolRateResult.HARD
