"""scripts/verify_reproducible_build.py builds twice, compares by digest, and removes only what it created."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "verify_reproducible_build.py"
EPOCH = 1_797_497_424
SHA = "7c986dc3cf47ffbe14563a93d393de3e66be60fc"


def _load_module():
    spec = importlib.util.spec_from_file_location("verify_reproducible_build", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


vrb = _load_module()
SPEC = vrb.BuildSpec(sha=SHA, epoch=EPOCH)


def _done(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, "")


def _tar_bytes(members: dict[str, tuple[bytes, int, int]]) -> bytes:
    """name -> (content, mtime, mode) as an uncompressed tar."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, (content, mtime, mode) in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mtime = mtime
            info.mode = mode
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _write_saved_image(path: Path, layers: list[dict[str, tuple[bytes, int, int]]], env: str = "A=1") -> None:
    """A docker-archive tar: manifest.json, the config blob and one blob per layer."""
    blobs = {f"blobs/sha256/layer{i}": _tar_bytes(layer) for i, layer in enumerate(layers)}
    config = json.dumps({"config": {"Env": [env], "User": "hftuser"}, "created": "2026-12-17T08:50:24Z"}).encode()
    manifest = json.dumps([{"Config": "blobs/sha256/config", "Layers": list(blobs)}]).encode()
    with tarfile.open(path, "w") as archive:
        for name, content in {"manifest.json": manifest, "blobs/sha256/config": config, **blobs}.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))


class FakeDocker:
    """Answers the docker commands the script issues and runs git for real."""

    def __init__(
        self, images: list[tuple[str, list[str]]], saved: dict[str, list[dict]] | None = None, progress: str = ""
    ):
        self.images = images
        self.saved = saved or {}
        self.progress = progress
        self.commands: list[list[str]] = []
        self.by_tag: dict[str, tuple[str, list[str]]] = {}

    def __call__(self, cmd, *, check: bool = True, log: Path | None = None) -> subprocess.CompletedProcess[str]:
        cmd = list(cmd)
        if cmd[0] == "git":
            return vrb.run_command(cmd, check=check)
        self.commands.append(cmd)
        if log is not None:
            log.write_text(self.progress)
        if cmd[1:3] == ["buildx", "build"]:
            output = cmd[cmd.index("--output") + 1]
            tag = output.split("name=")[1].split(",")[0]
            self.by_tag[tag] = self.images[len(self.by_tag)]
            return _done(self.progress)
        if cmd[1:3] == ["image", "inspect"]:
            image_id, layers = self.by_tag[cmd[-1]]
            return _done(f"{image_id} {json.dumps(layers)}")
        if cmd[1] == "save":
            index = list(self.by_tag).index(cmd[-1])
            _write_saved_image(Path(cmd[cmd.index("--output") + 1]), self.saved[str(index)], env=f"A={index}")
        return _done("29.1.3")

    def verbs(self) -> list[str]:
        return [" ".join(c[1:3]) for c in self.commands]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    env = {**os.environ, "GIT_AUTHOR_DATE": f"@{EPOCH} +0000", "GIT_COMMITTER_DATE": f"@{EPOCH} +0000"}
    (path / "run.sh").write_text("echo hi\n")
    (path / "run.sh").chmod(0o755)
    (path / "data.txt").write_text("data\n")
    for cmd in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "add", "."],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"],
    ):
        subprocess.run(cmd, cwd=path, env=env, check=True, capture_output=True)
    return path


def test_build_command_fixes_every_reproducibility_input():
    tag = "reprocheck-ab12cd34:a"
    cmd = vrb.build_command(["docker"], "reprocheck-ab12cd34", Path("/ctx"), tag, SPEC)
    assert "--no-cache" in cmd
    assert cmd[cmd.index("--builder") + 1] == "reprocheck-ab12cd34"
    assert f"SOURCE_DATE_EPOCH={EPOCH}" in cmd
    assert f"GIT_SHA={SHA}" in cmd
    assert "BUILD_TS=2026-12-17T08:50:24Z" in cmd
    assert cmd[cmd.index("--output") + 1] == f"type=docker,name={tag},rewrite-timestamp=true"
    assert cmd[-1] == "/ctx"


@pytest.mark.parametrize("name", ["hft-platform:latest", "reprocheck", "other-reprocheck-1:a", ""])
def test_nothing_without_the_throwaway_prefix_is_built_or_removed(name):
    with pytest.raises(vrb.VerifyError):
        vrb.build_command(["docker"], "reprocheck-1", Path("/ctx"), name, SPEC)
    with pytest.raises(vrb.VerifyError):
        vrb.remove_images(["docker"], FakeDocker([]), [name])
    with pytest.raises(vrb.VerifyError):
        vrb.remove_builder(["docker"], FakeDocker([]), name)


def test_remove_images_removes_exactly_the_tags_it_is_given():
    fake = FakeDocker([])
    removed = vrb.remove_images(["docker"], fake, ["reprocheck-1:a", "reprocheck-1:b"])
    assert removed == ["reprocheck-1:a", "reprocheck-1:b"]
    assert fake.commands == [["docker", "image", "rm", "reprocheck-1:a"], ["docker", "image", "rm", "reprocheck-1:b"]]


CACHED_LOG = """#3 docker-image://docker.io/docker/dockerfile:1.7@sha256:aa
#3 CACHED
#6 [stage-1  1/16] FROM docker.io/library/python:3.12-slim-bookworm@sha256:bb
#6 CACHED
#7 [stage-1  2/16] WORKDIR /app
#7 CACHED
#9 [stage-1 12/16] RUN apt-get update
#9 CACHED
#12 [builder 4/8] COPY pyproject.toml uv.lock ./
#12 CACHED
#10 [internal] load build context
#10 CACHED
#11 [stage-1 13/16] COPY src/ ./src/
#11 DONE 0.1s
"""


def test_only_a_cached_run_or_copy_step_counts_as_cached():
    assert vrb.cached_steps(CACHED_LOG) == [
        "[stage-1 12/16] RUN apt-get update",
        "[builder 4/8] COPY pyproject.toml uv.lock ./",
    ]
    assert vrb.cached_steps("#1 [stage-1 2/3] RUN true\n#1 DONE 1s\n") == []


def test_a_build_that_reuses_a_cached_step_is_rejected_as_not_independent(tmp_path):
    fake = FakeDocker([("sha256:1", [])], progress=CACHED_LOG)
    with pytest.raises(vrb.VerifyError, match="not independent"):
        vrb.build_image(["docker"], "reprocheck-1", fake, Path("/ctx"), "reprocheck-1:a", SPEC, tmp_path / "build.log")


def test_comparison_names_the_layers_that_differ():
    one = vrb.ImageRecord("t:a", "sha256:1", ("l0", "l1", "l2"))
    same = vrb.ImageRecord("t:b", "sha256:1", ("l0", "l1", "l2"))
    other = vrb.ImageRecord("t:b", "sha256:2", ("l0", "x1", "l2", "l3"))
    assert vrb.compare_records(one, same) == vrb.Comparison(True, ())
    assert vrb.compare_records(one, other) == vrb.Comparison(False, (1, 3))


def test_a_config_only_difference_is_not_identical_even_with_equal_layers():
    one = vrb.ImageRecord("t:a", "sha256:1", ("l0",))
    other = vrb.ImageRecord("t:b", "sha256:2", ("l0",))
    assert vrb.compare_records(one, other) == vrb.Comparison(False, ())


def test_entries_differ_by_mode_content_mtime_and_presence(tmp_path):
    first = tmp_path / "first.tar"
    second = tmp_path / "second.tar"
    first.write_bytes(
        _tar_bytes({"a": (b"1", 10, 0o644), "b": (b"2", 10, 0o644), "c": (b"3", 10, 0o644), "gone": (b"4", 10, 0o644)})
    )
    second.write_bytes(
        _tar_bytes({"a": (b"1", 11, 0o644), "b": (b"X", 10, 0o644), "c": (b"3", 10, 0o755), "new": (b"5", 10, 0o644)})
    )
    with tarfile.open(first) as one, tarfile.open(second) as two:
        found = dict(vrb.diff_entries(vrb.read_entries(one), vrb.read_entries(two)))
    assert found == {
        "a": "differs: mtime",
        "b": "differs: digest",
        "c": "differs: mode",
        "gone": "only in first build",
        "new": "only in second build",
    }


def test_identical_layers_have_no_differing_paths(tmp_path):
    layer = _tar_bytes({"a": (b"1", 10, 0o644)})
    path = tmp_path / "x.tar"
    path.write_bytes(layer)
    with tarfile.open(path) as one, tarfile.open(path) as two:
        assert vrb.diff_entries(vrb.read_entries(one), vrb.read_entries(two)) == []


def test_config_differences_never_print_environment_values():
    lines = vrb.config_differences(
        {"config": {"Env": ["TOKEN=one"], "User": "a"}}, {"config": {"Env": ["TOKEN=two"], "User": "b"}}
    )
    assert "config.Env: differs" in lines
    assert any(line.startswith("config.User:") for line in lines)
    assert not any("one" in line or "two" in line for line in lines if line.startswith("config.Env"))


def test_export_keeps_modes_and_commit_time_whatever_the_umask(repo, tmp_path):
    sha = vrb.run_command(["git", "-C", str(repo), "rev-parse", "HEAD"]).stdout.strip()
    previous = os.umask(0o077)
    try:
        vrb.export_revision(repo, sha, tmp_path / "out")
    finally:
        os.umask(previous)
    assert (tmp_path / "out" / "run.sh").stat().st_mode & 0o777 == 0o755
    assert (tmp_path / "out" / "data.txt").stat().st_mode & 0o777 == 0o644
    assert int((tmp_path / "out" / "data.txt").stat().st_mtime) == EPOCH


def test_resolve_spec_uses_the_commit_time_unless_told_otherwise(repo):
    spec = vrb.resolve_spec(vrb.run_command, repo, "HEAD", None)
    assert spec.epoch == EPOCH and len(spec.sha) == 40
    assert vrb.resolve_spec(vrb.run_command, repo, "HEAD", 5).epoch == 5


def _verify(repo: Path, tmp_path: Path, fake: FakeDocker, keep: bool = False):
    return vrb.verify(
        repo=repo,
        revision="HEAD",
        epoch=None,
        docker=["docker"],
        runner=fake,
        workdir=tmp_path / "work",
        builder=None,
        keep_images=keep,
    )


def test_identical_builds_are_reported_reproducible_and_only_throwaway_names_are_touched(repo, tmp_path):
    (tmp_path / "work").mkdir()
    fake = FakeDocker([("sha256:aa", ["l0", "l1"]), ("sha256:aa", ["l0", "l1"])])
    report = _verify(repo, tmp_path, fake)
    assert report.comparison.identical
    assert "REPRODUCIBLE" in report.lines(10)[-1]
    builds = [c for c in fake.commands if c[1:3] == ["buildx", "build"]]
    assert len(builds) == 2
    contexts = {c[-1] for c in builds}
    assert len(contexts) == 2
    touched = [c[-1] for c in fake.commands if c[1:3] in (["image", "rm"], ["buildx", "rm"]) or c[2:3] == ["rm"]]
    assert touched and all(name.startswith("reprocheck-") for name in touched)
    assert fake.verbs().index("buildx create") < fake.verbs().index("buildx build")


def test_images_are_removed_even_when_the_second_build_fails(repo, tmp_path):
    (tmp_path / "work").mkdir()

    class Failing(FakeDocker):
        def __call__(self, cmd, **kwargs):
            if list(cmd)[1:3] == ["buildx", "build"] and len(self.by_tag) == 1:
                raise vrb.VerifyError("boom")
            return super().__call__(cmd, **kwargs)

    fake = Failing([("sha256:aa", []), ("sha256:aa", [])])
    with pytest.raises(vrb.VerifyError, match="boom"):
        _verify(repo, tmp_path, fake)
    assert "image rm" in fake.verbs() and "buildx rm" in fake.verbs()


def test_keep_images_leaves_the_tags_but_still_removes_the_builder(repo, tmp_path):
    (tmp_path / "work").mkdir()
    fake = FakeDocker([("sha256:aa", []), ("sha256:aa", [])])
    _verify(repo, tmp_path, fake, keep=True)
    assert "image rm" not in fake.verbs()
    assert "buildx rm" in fake.verbs()


def test_differing_builds_list_the_exact_paths_and_config_keys(repo, tmp_path):
    (tmp_path / "work").mkdir()
    base = {"etc/passwd": (b"root\n", 5, 0o644)}
    saved = {
        "0": [base, {"app/REVISION": (b"x", 100, 0o644), "app/same": (b"s", 1, 0o644)}],
        "1": [base, {"app/REVISION": (b"x", 200, 0o644), "app/same": (b"s", 1, 0o644)}],
    }
    fake = FakeDocker([("sha256:aa", ["l0", "l1"]), ("sha256:bb", ["l0", "l1x"])], saved=saved)
    report = _verify(repo, tmp_path, fake)
    assert not report.comparison.identical
    assert report.layer_paths == {1: [("app/REVISION", "differs: mtime")]}
    assert "config.Env[0]: differs" in report.config_lines or "config.Env: differs" in report.config_lines
    text = "\n".join(report.lines(10))
    assert "NOT REPRODUCIBLE" in text and "app/REVISION: differs: mtime" in text
    assert report.as_json()["differing_layers"] == [1]


def test_main_exit_status_follows_the_comparison(monkeypatch, tmp_path, capsys):
    def fake_verify(**_):
        first = vrb.ImageRecord("a", "sha256:1", ("l",))
        second = vrb.ImageRecord("b", "sha256:1", ("l",))
        return vrb.Report(SPEC, first, second, vrb.compare_records(first, second), {}, [])

    monkeypatch.setattr(vrb, "verify", fake_verify)
    out = tmp_path / "report.json"
    assert vrb.main(["--json", str(out)], runner=FakeDocker([])) == vrb.EXIT_OK
    assert json.loads(out.read_text())["identical"] is True
    assert "REPRODUCIBLE" in capsys.readouterr().out

    def differing(**_):
        first = vrb.ImageRecord("a", "sha256:1", ("l",))
        second = vrb.ImageRecord("b", "sha256:2", ("m",))
        return vrb.Report(SPEC, first, second, vrb.compare_records(first, second), {0: [("p", "differs: mtime")]}, [])

    monkeypatch.setattr(vrb, "verify", differing)
    assert vrb.main([], runner=FakeDocker([])) == vrb.EXIT_DIFFER


def test_main_without_a_docker_daemon_is_a_usage_error(capsys):
    def no_daemon(cmd, **_):
        raise vrb.VerifyError("docker info exited 1")

    assert vrb.main([], runner=no_daemon) == vrb.EXIT_USAGE
    assert "docker info" in capsys.readouterr().err


def test_run_command_streams_to_the_log_and_returns_its_text(tmp_path):
    log = tmp_path / "build.log"
    done = vrb.run_command([sys.executable, "-c", "import sys; print('out'); sys.stderr.write('err\\n')"], log=log)
    assert sorted(log.read_text().split()) == ["err", "out"]
    assert done.stdout == log.read_text()


def test_run_command_failure_names_the_command_and_its_tail():
    with pytest.raises(vrb.VerifyError, match="exited 3"):
        vrb.run_command([sys.executable, "-c", "import sys; sys.exit(3)"])


def test_workspace_keeps_a_named_directory_and_removes_a_temporary_one(tmp_path):
    with vrb.workspace(tmp_path / "keep") as kept:
        assert Path(kept).is_dir()
    assert (tmp_path / "keep").is_dir()
    with vrb.workspace(None) as temporary:
        temporary_path = Path(temporary)
        assert temporary_path.is_dir()
    assert not temporary_path.exists()
