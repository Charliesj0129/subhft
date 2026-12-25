"""Alpha combinatorial search engine — random, template-sweep, and genetic strategies.

``AlphaSearchEngine`` evaluates expression strings against a feature dict and returns
``SearchResult`` objects ranked by a composite score (Sharpe − 0.25 × pool-correlation).
"""

from __future__ import annotations

import ast
import itertools
import json
import multiprocessing
import random
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
from structlog import get_logger

from hft_platform.alpha.stats import effective_test_count, sharpe_ratio
from research.combinatorial.expression_lang import CompiledExpression, compile_expression

logger = get_logger("search_engine")

# sqrt(252) on a per-row Sharpe: a fixed ranking scale kept so scores stay comparable
# with earlier runs (the 0.25 pool-correlation weight is tuned against it).
_SCREEN_SCALE = 252.0

# Rolling operators whose value is identically constant when both operands are
# the same series, so any candidate containing one is a tautology, not an alpha.
_SELF_DEGENERATE_OPS = frozenset({"ts_corr"})


def has_self_correlation(expression: str) -> bool:
    """True if *expression* correlates a sub-expression with itself.

    ``ts_corr(x, x, w)`` is +1 for every window in which ``x`` varies, so
    ``sign(ts_corr(x, x, w))`` is a permanent long signal whose Sharpe measures
    market drift. The screens reject constant signals (``smma.validate_stationary_signal``),
    but the generator could still spend its trial budget manufacturing them —
    ``_random_expression`` drew the second operand independently of the first.

    Compares operands structurally (via ``ast``) rather than by string equality,
    so ``ts_corr(mid, mid, 50)`` and ``ts_corr(mid, (mid), 50)`` are both caught.
    An unparseable expression is not our concern here — ``compile_expression``
    is the authority on validity — so it returns False and lets that path report.
    """
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id not in _SELF_DEGENERATE_OPS or len(node.args) < 2:
            continue
        if ast.dump(node.args[0]) == ast.dump(node.args[1]):
            return True
    return False


@dataclass(frozen=True)
class SearchResult:
    expression: str
    score: float
    sharpe_oos: float
    correlation_pool_max: float
    passed: bool
    metadata: dict[str, Any]

    @property
    def selection_sharpe(self) -> float:
        """``sharpe_oos`` under its honest name: a screening score on the search's own rows."""
        return self.sharpe_oos

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AlphaSearchEngine:
    def __init__(
        self,
        *,
        features: Mapping[str, Sequence[float]],
        returns: Sequence[float] | None = None,
        pool_signals: Mapping[str, Sequence[float]] | None = None,
        random_seed: int = 42,
        workers: int = 1,
    ) -> None:
        """``workers`` forked processes score a search's expressions; results and their order do not depend on it.

        The workers share the feature arrays with this process. Threads were slower: the work is many short numpy
        calls that contend for the interpreter lock and for the address-space lock.

        With ``pool_signals``, set ``OPENBLAS_NUM_THREADS=1`` before starting: every worker otherwise opens a full
        BLAS thread pool for the correlations, which made 16 workers slower than one. That variable, unlike
        ``workers``, does change the last digits of a correlation.
        """
        if workers < 1:
            raise ValueError(f"workers must be at least 1, got {workers}")
        self._workers = int(workers)
        self.features = {str(k): np.asarray(v, dtype=np.float64).reshape(-1) for k, v in features.items()}
        if not self.features:
            raise ValueError("features must not be empty")
        self.returns = _as_returns(returns)
        self.pool_signals = {
            str(k): np.asarray(v, dtype=np.float64).reshape(-1) for k, v in (pool_signals or {}).items()
        }
        self._rng = random.Random(int(random_seed))
        self._feature_keys = tuple(sorted(self.features))
        self._window_choices = (3, 5, 10, 20, 50, 100)
        self._pool_corr_groups = _build_pool_corr_groups(self.pool_signals)
        self._mutation_failures = 0
        self._trials_evaluated = 0
        self._distinct_trials: set[str] = set()
        # One fixed-length sample per distinct trial, for the effective trial count.
        self._trial_samples: dict[str, np.ndarray] = {}

    def random_search(self, n_trials: int = 1000) -> list[SearchResult]:
        """Generate and evaluate *n_trials* random expressions; return sorted best-first."""
        out = self._evaluate_all([self._random_expression() for _ in range(max(1, int(n_trials)))])
        return sorted(out, key=lambda x: x.score, reverse=True)

    def template_sweep(
        self,
        template: str,
        param_grid: Mapping[str, Sequence[Any]],
    ) -> list[SearchResult]:
        """Evaluate all combinations of *param_grid* substituted into *template*.

        The template uses Python ``str.format`` syntax, e.g. ``"ts_mean(x, {window})"``.
        Returns results sorted best-first.
        """
        keys = sorted(param_grid)
        if not keys:
            return [self.evaluate_expression(template)]

        combos = itertools.product(*(param_grid[k] for k in keys))
        out = self._evaluate_all([template.format(**dict(zip(keys, combo))) for combo in combos])
        return sorted(out, key=lambda x: x.score, reverse=True)

    def genetic_search(
        self,
        *,
        population: int = 100,
        generations: int = 50,
        survival_ratio: float = 0.3,
        mutation_prob: float = 0.7,
    ) -> list[SearchResult]:
        """Evolutionary search: survive top *survival_ratio* each generation, mutate rest.

        Returns the final population sorted best-first.
        """
        pop_size = max(4, int(population))
        keep_n = max(2, int(pop_size * float(survival_ratio)))
        mutate_p = float(mutation_prob)

        population_expr = [self._random_expression() for _ in range(pop_size)]
        results = self._evaluate_all(population_expr)
        results.sort(key=lambda x: x.score, reverse=True)

        for _ in range(max(1, int(generations))):
            survivors = results[:keep_n]
            children: list[str] = []
            while len(children) + len(survivors) < pop_size:
                parent = self._rng.choice(survivors).expression
                child = self._mutate_expression(parent) if self._rng.random() < mutate_p else self._random_expression()
                children.append(child)
            results = survivors + self._evaluate_all(children)
            results.sort(key=lambda x: x.score, reverse=True)
        return results

    def _evaluate_all(self, expressions: Sequence[str]) -> list[SearchResult]:
        """Results in the order of *expressions*, whatever order the workers finish in."""
        if self._workers == 1 or len(expressions) < 2:
            return [self.evaluate_expression(expression) for expression in expressions]
        identities = [self._register(expression)[1] for expression in expressions]
        chunk = max(1, len(expressions) // (8 * self._workers))
        out: list[SearchResult] = []
        with ProcessPoolExecutor(
            min(self._workers, len(expressions)),
            mp_context=multiprocessing.get_context("fork"),
            initializer=_adopt_engine,
            initargs=(self,),
        ) as pool:
            scored = pool.map(_score_in_worker, expressions, chunksize=chunk)
            for identity, (result, sample) in zip(identities, scored, strict=True):
                self._trial_samples.setdefault(identity, sample)
                out.append(result)
        return out

    def evaluate_expression(self, expression: str) -> SearchResult:
        """Compile and evaluate a single *expression* string; return its ``SearchResult``."""
        compiled, identity = self._register(expression)
        result, sample = self._score(expression, compiled)
        self._trial_samples.setdefault(identity, sample)
        return result

    def _register(self, expression: str) -> tuple[CompiledExpression, str]:
        """Compile *expression* and count it as a trial."""
        compiled = compile_expression(expression)
        self._trials_evaluated += 1
        identity = _trial_identity(expression)
        self._distinct_trials.add(identity)
        return compiled, identity

    def _score(self, expression: str, compiled: CompiledExpression) -> tuple[SearchResult, np.ndarray]:
        """Score one expression and sample its signal; reads the engine without changing it."""
        signal = compiled.evaluate(self.features)
        sharpe = _signal_sharpe(signal, self.returns)
        corr = self._pool_corr_max(signal)
        score = float(sharpe - (0.25 * corr))
        passed = bool(sharpe > 0.5 and corr < 0.7)
        result = SearchResult(
            expression=expression,
            score=score,
            sharpe_oos=float(sharpe),
            correlation_pool_max=float(corr),
            passed=passed,
            metadata={
                "variables": list(compiled.variables),
                "depth": compiled.max_depth,
                "returns_used": self.returns is not None,
            },
        )
        return result, _trial_sample(signal)

    def trial_summary(self) -> dict[str, int]:
        """Every expression this engine scored, the count a selection correction needs.

        ``evaluated`` counts each evaluation; ``distinct`` counts semantic identities
        (``canonical_ast.canonical_hash``), so re-scoring a surviving parent is one trial.
        The results a search returns are the best of ``distinct`` trials, not of
        ``len(results)``. ``effective`` is the Li-Ji count (``stats.effective_test_count``)
        over the distinct trials' signals sampled on one fixed grid: near-duplicate
        expressions count as one test, so it is the count Gate C deflates by.
        """
        return {
            "evaluated": self._trials_evaluated,
            "distinct": len(self._distinct_trials),
            "effective": self._effective_trials(),
        }

    def _effective_trials(self) -> int:
        if not self._trial_samples:
            return 0
        return effective_test_count(np.vstack(list(self._trial_samples.values())))

    def save_results(
        self,
        results: Sequence[SearchResult],
        *,
        path: str = "research/combinatorial/results/latest.json",
    ) -> str:
        """Serialise *results* and :meth:`trial_summary` to JSON at *path*; returns the path written."""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {"results": [item.to_dict() for item in results], "trials": self.trial_summary()}
        out.write_text(json.dumps(payload, indent=2, sort_keys=True))
        return str(out)

    def _random_expression(self) -> str:
        field = self._rng.choice(self._feature_keys)
        window = self._rng.choice(self._window_choices)
        family = self._rng.choice(["trend", "mean_revert", "volume", "mix"])
        if family == "trend":
            return f"zscore(ts_delta({field}, {window}), {window})"
        if family == "mean_revert":
            return f"sign(ts_delta({field}, {window}))"
        if family == "volume":
            return f"rank(ts_sum({field}, {window}))"
        other = self._pick_distinct_feature(field)
        if other is None:
            # Only one feature available: a correlation family cannot be built
            # without correlating it with itself, so fall back to a real one.
            return f"zscore(ts_delta({field}, {window}), {window})"
        return f"sign(ts_corr({field}, {other}, {window}))"

    def _pick_distinct_feature(self, field: str) -> str | None:
        """Choose a feature key that is not *field*, or None if none exists."""
        candidates = [k for k in self._feature_keys if k != field]
        if not candidates:
            return None
        return self._rng.choice(candidates)

    def _mutate_expression(self, expression: str) -> str:
        """Swap feature names and integer literals in place; operators and nesting are kept.

        Works on the parsed tree ``compile_expression`` validates, visiting leaves in
        source order. The old token split dropped ``(`` ``)`` ``,`` and rejoined with
        spaces, so nearly every mutant failed to compile and fell back to a random
        expression (#552).
        """
        try:
            tree = ast.parse(expression, mode="eval")
        except SyntaxError as exc:
            self._mutation_failures += 1
            logger.warning("alpha_mutation_failed", expr=expression[:120], reason=str(exc))
            return self._random_expression()
        for node in _mutable_leaves(tree):
            if isinstance(node, ast.Constant):
                if self._rng.random() < 0.5:
                    node.value = self._rng.choice(self._window_choices)
            elif node.id in self.features and self._rng.random() < 0.3:
                node.id = self._rng.choice(self._feature_keys)
        rebuilt = ast.unparse(tree)
        if has_self_correlation(rebuilt):
            # Swapping a feature token can collapse ts_corr(a, b, w) into
            # ts_corr(a, a, w), which is identically +1 on every non-degenerate
            # window — a constant signal that scores as market drift, not alpha.
            self._mutation_failures += 1
            logger.warning("alpha_mutation_degenerate", expr=rebuilt[:120], reason="self_correlation")
            return self._random_expression()
        try:
            compile_expression(rebuilt)
            return rebuilt
        except Exception as exc:
            self._mutation_failures += 1
            logger.warning("alpha_mutation_failed", expr=rebuilt[:120], reason=str(exc))
            return self._random_expression()

    def _pool_corr_max(self, signal: np.ndarray) -> float:
        if not self._pool_corr_groups:
            return 0.0
        sig = np.asarray(signal, dtype=np.float64).reshape(-1)
        if sig.size < 2:
            return 0.0

        out = 0.0
        used_fast_path = False
        for n, group in self._pool_corr_groups.items():
            if n < 2 or sig.size < n:
                continue
            mat = group["centered"]
            norms = group["norms"]
            if mat.size == 0 or norms.size == 0:
                continue
            view = np.nan_to_num(sig[:n], nan=0.0, posinf=0.0, neginf=0.0)
            view_centered = view - float(np.mean(view))
            sig_norm = float(np.linalg.norm(view_centered))
            if sig_norm <= 1e-12:
                continue
            denom = norms * sig_norm
            dots = mat @ view_centered
            corrs = np.zeros_like(dots, dtype=np.float64)
            np.divide(dots, denom, out=corrs, where=denom > 1e-12)
            if corrs.size:
                local_max = float(np.max(np.abs(corrs)))
                if np.isfinite(local_max):
                    out = max(out, local_max)
                    used_fast_path = True

        # Rare path: pool arrays longer than signal (mismatched lengths). Fall back to exact correlation.
        if not used_fast_path or any(n > sig.size for n in self._pool_corr_groups):
            for pool in self.pool_signals.values():
                n = min(sig.size, pool.size)
                if n < 2:
                    continue
                corr = np.corrcoef(sig[:n], pool[:n])[0, 1]
                if np.isfinite(corr):
                    out = max(out, abs(float(corr)))
        return float(out)


_worker_engine: AlphaSearchEngine | None = None


def _adopt_engine(engine: AlphaSearchEngine) -> None:
    """Keep the forked copy of the parent's engine for :func:`_score_in_worker`."""
    global _worker_engine
    _worker_engine = engine


def _score_in_worker(expression: str) -> tuple[SearchResult, np.ndarray]:
    if _worker_engine is None:
        raise RuntimeError("a search worker started without an engine")
    return _worker_engine._score(expression, compile_expression(expression))


_TRIAL_SAMPLE_POINTS = 1024


def _trial_sample(signal: Any) -> np.ndarray:
    """The signal at ``_TRIAL_SAMPLE_POINTS`` evenly spaced positions of its own length.

    Every trial lands on the same number of points, so trials stack into one matrix; a
    length-1 (constant) signal becomes a constant row, which the effective count ignores.
    """
    values = np.asarray(signal, dtype=np.float64).reshape(-1)
    if values.size == 0:
        return np.full(_TRIAL_SAMPLE_POINTS, np.nan, dtype=np.float32)
    positions = np.linspace(0, values.size - 1, _TRIAL_SAMPLE_POINTS).astype(np.int64)
    return values[positions].astype(np.float32)


def _trial_identity(expression: str) -> str:
    """Semantic identity of a compiled expression; the text when canonicalization refuses it."""
    from research.combinatorial.canonical_ast import canonical_hash

    try:
        return canonical_hash(expression)
    except (ValueError, SyntaxError):
        return expression


def _mutable_leaves(tree: ast.Expression) -> list[ast.Constant | ast.Name]:
    """Feature names and non-negative integer literals of *tree*, in source order.

    Operator names (``Call.func``) and the operand of a unary minus are not leaves
    mutation may touch: the first would change the operator, the second a sign.
    """
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            skip.add(id(node.func))
        elif isinstance(node, ast.UnaryOp):
            skip.add(id(node.operand))
    leaves: list[ast.Constant | ast.Name] = []
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Name):
            leaves.append(node)
        elif isinstance(node, ast.Constant) and type(node.value) is int and node.value >= 0:
            leaves.append(node)
    return sorted(leaves, key=lambda leaf: (leaf.lineno, leaf.col_offset))


def _as_returns(values: Sequence[float] | None) -> np.ndarray | None:
    if values is None:
        return None
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size < 2:
        return None
    return np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)


def _signal_sharpe(signal: np.ndarray, returns: np.ndarray | None) -> float:
    """Screening score: ``stats.sharpe_ratio`` of the per-row PnL ``signal * returns``, scaled by sqrt(252).

    One observation is one row of the feature arrays, not a day, so the result is a
    ranking scale, not an annualized Sharpe; ``SearchResult.sharpe_oos`` carries it
    under that name for the existing readers. Without *returns* the PnL is
    ``signal * (next signal - signal)``.
    """
    sig = np.asarray(signal, dtype=np.float64).reshape(-1)
    if sig.size < 3:
        return 0.0
    if returns is None:
        shifted = np.roll(sig, -1)
        shifted[-1] = sig[-1]
        pnl = sig * (shifted - sig)
    else:
        n = min(sig.size, returns.size)
        pnl = sig[:n] * returns[:n]
    return sharpe_ratio(pnl, annualization=_SCREEN_SCALE)


def _build_pool_corr_groups(pool_signals: Mapping[str, np.ndarray]) -> dict[int, dict[str, np.ndarray]]:
    if not pool_signals:
        return {}
    grouped_centered: dict[int, list[np.ndarray]] = defaultdict(list)
    grouped_norms: dict[int, list[float]] = defaultdict(list)

    for pool in pool_signals.values():
        arr = np.asarray(pool, dtype=np.float64).reshape(-1)
        n = int(arr.size)
        if n < 2:
            continue
        clean = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
        centered = clean - float(np.mean(clean))
        norm = float(np.linalg.norm(centered))
        if norm <= 1e-12:
            continue
        grouped_centered[n].append(centered)
        grouped_norms[n].append(norm)

    out: dict[int, dict[str, np.ndarray]] = {}
    for n, rows in grouped_centered.items():
        if not rows:
            continue
        out[n] = {
            "centered": np.ascontiguousarray(np.vstack(rows), dtype=np.float64),
            "norms": np.asarray(grouped_norms[n], dtype=np.float64),
        }
    return out
