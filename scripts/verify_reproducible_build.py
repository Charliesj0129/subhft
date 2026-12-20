#!/usr/bin/env python3
"""Build the platform image twice, independently, and compare the two results.

The builds run one after the other on a throwaway docker-container buildx builder (the
default docker driver ignores `rewrite-timestamp`). Each gets its own `git archive`
export of one revision, so file modes and mtimes do not depend on a working tree or a
umask, `--no-cache`, SOURCE_DATE_EPOCH set to the commit time and
`rewrite-timestamp=true`, and is loaded under a throwaway tag. A build that reports a
cached step fails the run, because it would not be independent. The images are compared
by image ID, the sha256 of the config, which lists the content digest of every layer.
When they differ, the layers that differ are unpacked and the exact paths are listed.
Only the throwaway tags and builder this run created are removed afterwards.

Exit 0 images identical, 1 images differ, 2 usage or environment error.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import re
import secrets
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

ROOT = Path(__file__).resolve().parent.parent
TAG_PREFIX = "reprocheck-"
EXIT_OK, EXIT_DIFFER, EXIT_USAGE = 0, 1, 2
CHUNK_BYTES = 1 << 20
DEFAULT_MAX_PATHS = 200
FAILURE_TAIL_LINES = 40
SECRET_BEARING_PREFIXES = ("config.Env", "container_config.Env")
STEP_HEADER = re.compile(r"^#(\d+) \[(?!internal\])([^\]]+)\] (RUN|COPY|ADD) (.+)$")
STEP_CACHED = re.compile(r"^#(\d+) CACHED$")

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class VerifyError(Exception):
    """An environment or input problem, reported with exit status 2."""


def run_command(cmd: Sequence[str], *, check: bool = True, log: Path | None = None) -> subprocess.CompletedProcess[str]:
    if log is None:
        proc = subprocess.run(list(cmd), capture_output=True, text=True, check=False)
    else:
        with log.open("w", encoding="utf-8") as sink:
            done = subprocess.run(list(cmd), stdout=sink, stderr=subprocess.STDOUT, check=False)
        proc = subprocess.CompletedProcess(done.args, done.returncode, log.read_text(encoding="utf-8"), "")
    if check and proc.returncode != 0:
        tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-FAILURE_TAIL_LINES:])
        raise VerifyError(f"{' '.join(cmd[:4])} exited {proc.returncode}:\n{tail}")
    return proc


@dataclass(frozen=True)
class BuildSpec:
    sha: str
    epoch: int

    @property
    def build_ts(self) -> str:
        return datetime.fromtimestamp(self.epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_spec(runner: Runner, repo: Path, revision: str, epoch: int | None) -> BuildSpec:
    sha = runner(["git", "-C", str(repo), "rev-parse", "--verify", f"{revision}^{{commit}}"]).stdout.strip()
    if epoch is None:
        epoch = int(runner(["git", "-C", str(repo), "log", "-1", "--format=%ct", sha]).stdout.strip())
    return BuildSpec(sha=sha, epoch=epoch)


def export_revision(repo: Path, sha: str, dest: Path) -> None:
    dest.mkdir(parents=True)
    with subprocess.Popen(
        ["git", "-c", "tar.umask=0022", "-C", str(repo), "archive", "--format=tar", sha], stdout=subprocess.PIPE
    ) as archive:
        unpack = subprocess.run(["tar", "-xp", "-C", str(dest)], stdin=archive.stdout, capture_output=True, check=False)
        archive.wait()
    if archive.returncode != 0 or unpack.returncode != 0:
        raise VerifyError(f"exporting {sha} failed: {unpack.stderr.decode(errors='replace').strip()}")


def throwaway_name(token: str, label: str | None = None) -> str:
    return f"{TAG_PREFIX}{token}" + (f":{label}" if label else "")


def assert_throwaway(name: str) -> None:
    if not name.startswith(TAG_PREFIX):
        raise VerifyError(f"refusing to touch {name!r}: not a {TAG_PREFIX}* throwaway name")


def create_builder(docker: Sequence[str], runner: Runner, name: str) -> None:
    assert_throwaway(name)
    runner([*docker, "buildx", "create", "--name", name, "--driver", "docker-container"])


def remove_builder(docker: Sequence[str], runner: Runner, name: str) -> bool:
    assert_throwaway(name)
    return runner([*docker, "buildx", "rm", "--force", name], check=False).returncode == 0


def build_command(docker: Sequence[str], builder: str, context: Path, tag: str, spec: BuildSpec) -> list[str]:
    assert_throwaway(tag)
    return [
        *docker,
        "buildx",
        "build",
        "--builder",
        builder,
        "--no-cache",
        "--progress=plain",
        "--provenance=false",
        "--sbom=false",
        "--build-arg",
        f"SOURCE_DATE_EPOCH={spec.epoch}",
        "--build-arg",
        f"GIT_SHA={spec.sha}",
        "--build-arg",
        f"BUILD_TS={spec.build_ts}",
        "--output",
        f"type=docker,name={tag},rewrite-timestamp=true",
        str(context),
    ]


def cached_steps(progress: str) -> list[str]:
    """RUN, COPY and ADD steps the progress log reports as CACHED; WORKDIR and FROM are not content."""
    names: dict[str, str] = {}
    cached: list[str] = []
    for line in progress.splitlines():
        header = STEP_HEADER.match(line)
        if header:
            names[header.group(1)] = f"[{header.group(2)}] {header.group(3)} {header.group(4)}"
            continue
        hit = STEP_CACHED.match(line)
        if hit and hit.group(1) in names:
            cached.append(names[hit.group(1)])
    return cached


def build_image(
    docker: Sequence[str], builder: str, runner: Runner, context: Path, tag: str, spec: BuildSpec, log: Path
) -> None:
    sys.stderr.write(f"building {tag}; progress in {log}\n")
    proc = runner(build_command(docker, builder, context, tag, spec), log=log)
    cached = cached_steps(proc.stdout + proc.stderr)
    if cached:
        raise VerifyError(f"build of {tag} reused cached steps, so it is not independent: {cached[:3]}")


@dataclass(frozen=True)
class ImageRecord:
    tag: str
    image_id: str
    layers: tuple[str, ...]


def inspect_image(docker: Sequence[str], runner: Runner, tag: str) -> ImageRecord:
    fmt = "{{.Id}} {{json .RootFS.Layers}}"
    out = runner([*docker, "image", "inspect", "--format", fmt, tag]).stdout.strip()
    image_id, _, layers = out.partition(" ")
    return ImageRecord(tag=tag, image_id=image_id, layers=tuple(json.loads(layers)))


@dataclass(frozen=True)
class Comparison:
    identical: bool
    differing_layers: tuple[int, ...]


def compare_records(first: ImageRecord, second: ImageRecord) -> Comparison:
    width = max(len(first.layers), len(second.layers))
    pairs = (
        (first.layers[i] if i < len(first.layers) else None, second.layers[i] if i < len(second.layers) else None)
        for i in range(width)
    )
    differing = tuple(i for i, (left, right) in enumerate(pairs) if left != right)
    return Comparison(identical=first.image_id == second.image_id, differing_layers=differing)


@dataclass(frozen=True)
class Entry:
    kind: str
    mode: int
    uid: int
    gid: int
    mtime: int
    size: int
    link: str
    digest: str


def _digest(stream: IO[bytes] | None) -> str:
    if stream is None:
        return ""
    sha = hashlib.sha256()
    while chunk := stream.read(CHUNK_BYTES):
        sha.update(chunk)
    return sha.hexdigest()


def read_entries(archive: tarfile.TarFile) -> dict[str, Entry]:
    entries: dict[str, Entry] = {}
    for member in archive:
        path = member.name.removeprefix("./").rstrip("/") or "/"
        entries[path] = Entry(
            kind=chr(ord(member.type)),
            mode=member.mode,
            uid=member.uid,
            gid=member.gid,
            mtime=int(member.mtime),
            size=member.size,
            link=member.linkname,
            digest=_digest(archive.extractfile(member)) if member.isreg() else "",
        )
    return entries


def diff_entries(first: dict[str, Entry], second: dict[str, Entry]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in sorted(first.keys() | second.keys()):
        left, right = first.get(path), second.get(path)
        if left is None:
            found.append((path, "only in second build"))
        elif right is None:
            found.append((path, "only in first build"))
        elif left != right:
            changed = [f.name for f in fields(Entry) if getattr(left, f.name) != getattr(right, f.name)]
            found.append((path, "differs: " + ", ".join(changed)))
    return found


def _saved_manifest(archive: tarfile.TarFile) -> dict[str, Any]:
    stream = archive.extractfile("manifest.json")
    if stream is None:
        raise VerifyError("saved image has no manifest.json")
    return json.load(stream)[0]


def layer_entries(saved: Path, index: int) -> dict[str, Entry]:
    with tarfile.open(saved) as outer:
        names = _saved_manifest(outer)["Layers"]
        if index >= len(names):
            return {}
        blob = outer.extractfile(names[index])
        if blob is None:
            raise VerifyError(f"layer {index} is not a regular file in {saved}")
        with tarfile.open(fileobj=blob, mode="r|*") as layer:
            return read_entries(layer)


def saved_config(saved: Path) -> dict[str, Any]:
    with tarfile.open(saved) as outer:
        config = outer.extractfile(_saved_manifest(outer)["Config"])
        if config is None:
            raise VerifyError(f"saved image {saved} lacks its config")
        return json.load(config)


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        merged: dict[str, Any] = {}
        for key, item in value.items():
            merged.update(_flatten(item, f"{prefix}.{key}" if prefix else str(key)))
        return merged
    if isinstance(value, list) and value and all(isinstance(item, dict | list) for item in value):
        merged = {}
        for position, item in enumerate(value):
            merged.update(_flatten(item, f"{prefix}[{position}]"))
        return merged
    return {prefix: value}


def config_differences(first: dict[str, Any], second: dict[str, Any]) -> list[str]:
    """Config keys whose values differ; environment values are never printed."""
    left, right = _flatten(first), _flatten(second)
    lines = []
    for key in sorted(left.keys() | right.keys()):
        if left.get(key) == right.get(key):
            continue
        if key.startswith(SECRET_BEARING_PREFIXES):
            lines.append(f"{key}: differs")
        else:
            lines.append(f"{key}: {str(left.get(key))[:80]!r} != {str(right.get(key))[:80]!r}")
    return lines


@dataclass
class Report:
    spec: BuildSpec
    first: ImageRecord
    second: ImageRecord
    comparison: Comparison
    layer_paths: dict[int, list[tuple[str, str]]]
    config_lines: list[str]

    def as_json(self) -> dict[str, Any]:
        return {
            "revision": self.spec.sha,
            "source_date_epoch": self.spec.epoch,
            "build_ts": self.spec.build_ts,
            "identical": self.comparison.identical,
            "image_ids": [self.first.image_id, self.second.image_id],
            "layers": [list(self.first.layers), list(self.second.layers)],
            "differing_layers": list(self.comparison.differing_layers),
            "differing_paths": {str(i): [list(p) for p in paths] for i, paths in self.layer_paths.items()},
            "config_differences": self.config_lines,
        }

    def lines(self, max_paths: int) -> list[str]:
        out = [
            f"revision {self.spec.sha} SOURCE_DATE_EPOCH={self.spec.epoch} BUILD_TS={self.spec.build_ts}",
            f"first  image {self.first.image_id} ({len(self.first.layers)} layers)",
            f"second image {self.second.image_id} ({len(self.second.layers)} layers)",
        ]
        if self.comparison.identical:
            out.append("REPRODUCIBLE: image IDs, and therefore the config and every layer, are identical")
            return out
        out.append(f"NOT REPRODUCIBLE: differing layer indexes {list(self.comparison.differing_layers)}")
        for index, paths in self.layer_paths.items():
            out.append(f"layer {index}: {len(paths)} differing paths")
            out.extend(f"  {path}: {reason}" for path, reason in paths[:max_paths])
            if len(paths) > max_paths:
                out.append(f"  ... {len(paths) - max_paths} more")
        out.extend(f"config {line}" for line in self.config_lines)
        return out


def locate_differences(
    docker: Sequence[str],
    runner: Runner,
    records: tuple[ImageRecord, ImageRecord],
    comparison: Comparison,
    workdir: Path,
) -> tuple[dict[int, list[tuple[str, str]]], list[str]]:
    saved = []
    for record in records:
        target = workdir / f"{record.tag.split(':')[-1]}.tar"
        runner([*docker, "save", "--output", str(target), record.tag])
        saved.append(target)
    paths = {
        i: diff_entries(layer_entries(saved[0], i), layer_entries(saved[1], i)) for i in comparison.differing_layers
    }
    return paths, config_differences(saved_config(saved[0]), saved_config(saved[1]))


def remove_images(docker: Sequence[str], runner: Runner, tags: Sequence[str]) -> list[str]:
    removed = []
    for tag in tags:
        assert_throwaway(tag)
        if runner([*docker, "image", "rm", tag], check=False).returncode == 0:
            removed.append(tag)
    return removed


def verify(
    *,
    repo: Path,
    revision: str,
    epoch: int | None,
    docker: Sequence[str],
    runner: Runner,
    workdir: Path,
    builder: str | None,
    keep_images: bool,
) -> Report:
    spec = resolve_spec(runner, repo, revision, epoch)
    token = secrets.token_hex(4)
    tags = [throwaway_name(token, "a"), throwaway_name(token, "b")]
    own_builder = builder is None
    builder = builder or throwaway_name(token)
    try:
        if own_builder:
            create_builder(docker, runner, builder)
        for tag, label in zip(tags, ("a", "b"), strict=True):
            context = workdir / f"context-{label}"
            export_revision(repo, spec.sha, context)
            build_image(docker, builder, runner, context, tag, spec, workdir / f"build-{label}.log")
        first, second = (inspect_image(docker, runner, tag) for tag in tags)
        comparison = compare_records(first, second)
        paths: dict[int, list[tuple[str, str]]] = {}
        config_lines: list[str] = []
        if not comparison.identical:
            paths, config_lines = locate_differences(docker, runner, (first, second), comparison, workdir)
        return Report(spec, first, second, comparison, paths, config_lines)
    finally:
        if not keep_images:
            remove_images(docker, runner, tags)
        if own_builder:
            remove_builder(docker, runner, builder)


def workspace(path: Path | None) -> AbstractContextManager[str | Path]:
    if path is None:
        return tempfile.TemporaryDirectory(prefix="verify-repro-")
    path.mkdir(parents=True, exist_ok=True)
    return contextlib.nullcontext(path)


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--rev", default="HEAD", help="commit to build (default HEAD)")
    parser.add_argument("--epoch", type=int, help="SOURCE_DATE_EPOCH (default: the commit time of --rev)")
    parser.add_argument("--docker", default="docker", help="docker executable")
    parser.add_argument("--builder", help="existing docker-container buildx builder (default: create a throwaway)")
    parser.add_argument("--keep-images", action="store_true", help="leave the throwaway tags in place")
    parser.add_argument(
        "--workdir", type=Path, help="keep exports, build logs and saved images here (default: temporary)"
    )
    parser.add_argument("--json", type=Path, help="write the report as JSON to this path")
    parser.add_argument("--max-paths", type=int, default=DEFAULT_MAX_PATHS, help="differing paths listed per layer")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, runner: Runner = run_command) -> int:
    args = parse_args(argv)
    try:
        runner([args.docker, "info", "--format", "{{.ServerVersion}}"])
        with workspace(args.workdir) as tmp:
            report = verify(
                repo=ROOT,
                revision=args.rev,
                epoch=args.epoch,
                docker=[args.docker],
                runner=runner,
                workdir=Path(tmp),
                builder=args.builder,
                keep_images=args.keep_images,
            )
    except (VerifyError, OSError, ValueError, tarfile.TarError) as exc:
        sys.stderr.write(f"verify_reproducible_build: {exc}\n")
        return EXIT_USAGE
    sys.stdout.write("\n".join(report.lines(args.max_paths)) + "\n")
    if args.json:
        args.json.write_text(json.dumps(report.as_json(), indent=2) + "\n", encoding="utf-8")
    return EXIT_OK if report.comparison.identical else EXIT_DIFFER


if __name__ == "__main__":
    sys.exit(main())
