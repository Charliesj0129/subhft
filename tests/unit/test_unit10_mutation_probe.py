"""The bounded mutation probe must really change the selected comparison."""

import pytest

from scripts.roadmap.unit10_mutation_probe import mutate, mutations


def test_mutation_probe_flips_only_the_selected_comparison() -> None:
    source = (
        "class PriceBandValidator:\n"
        "    def check(self, price):\n"
        "        return price <= 0\n"
        "class MaxNotionalValidator:\n"
        "    def check(self, amount):\n"
        "        return amount > 10\n"
    )
    targets = mutations(source)
    assert targets == [("MaxNotionalValidator", 6, 15, 0), ("PriceBandValidator", 3, 15, 0)]
    namespace: dict = {}
    exec(compile(mutate(source, targets[1]), "<mutation-test>", "exec"), namespace)
    assert namespace["PriceBandValidator"]().check(0) is False
    assert namespace["PriceBandValidator"]().check(1) is True
    assert namespace["MaxNotionalValidator"]().check(11) is True


def test_mutation_probe_rejects_missing_target() -> None:
    source = "class PriceBandValidator:\n    def check(self, x):\n        return x < 1\n"
    with pytest.raises(ValueError, match="exactly one"):
        mutate(source, ("PriceBandValidator", 99, 0, 0))


def test_mutation_probe_distinguishes_comparisons_on_the_same_line() -> None:
    source = "class PriceBandValidator:\n    def check(self, x):\n        return x > 0 and x < 10\n"
    targets = mutations(source)
    assert len(targets) == 2
    assert targets[0] != targets[1]
    namespace: dict = {}
    exec(compile(mutate(source, targets[0]), "<mutation-test>", "exec"), namespace)
    assert namespace["PriceBandValidator"]().check(5) is False
    assert namespace["PriceBandValidator"]().check(-1) is True


@pytest.mark.parametrize(
    ("test_code", "expected"),
    [
        ("def test_case():\n    assert False\n", 10),
        ("def setup_function():\n    raise RuntimeError('setup failed')\ndef test_case():\n    pass\n", 2),
        ("def teardown_function():\n    raise RuntimeError('teardown failed')\ndef test_case():\n    pass\n", 2),
        (
            "def teardown_function():\n    raise RuntimeError('teardown failed')\ndef test_case():\n    assert False\n",
            2,
        ),
        ("raise RuntimeError('collection failed')\n", 2),
        ("import pytest\n@pytest.mark.skip(reason='missing dependency')\ndef test_case():\n    pass\n", 2),
    ],
)
def test_mutation_probe_counts_only_test_call_failures_as_kills(tmp_path, test_code: str, expected: int) -> None:
    import subprocess
    import sys

    test_file = tmp_path / "test_case.py"
    test_file.write_text(test_code, encoding="utf-8")
    runner = (
        "from scripts.roadmap import unit10_mutation_probe as probe; "
        "import sys; probe.TESTS = (sys.argv[1],); raise SystemExit(probe.child(None))"
    )
    result = subprocess.run([sys.executable, "-c", runner, str(test_file)], capture_output=True, text=True, check=False)
    assert result.returncode == expected, result.stdout + result.stderr
