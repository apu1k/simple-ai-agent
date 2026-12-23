"""B1: build a read-only, content-addressed workspace preview (no VM or network)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Protocol

from night_shifts.gate_b_files import Directory, _extended, open_directory, signature
from night_shifts.gate_b_git import GitTree, blob_size, git_path, git_records, open_git
from night_shifts.gate_b_profile import (
    MAX_DEPTH,
    PreviewError,
    Profile,
    Source,
    collisions_key,
    load_profile,
    matches,
    portable,
)
from night_shifts.sandbox_excludes import (
    DEFAULT_WORKING_TREE_EXCLUDES,
    load_sandboxignore,
)

_MAX_ENTRIES = 200_000
_CHUNK = 1024 * 1024


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sha256(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def _hash_stream(stream: IO[bytes], count: int, output: IO[bytes] | None = None) -> str:
    digest = hashlib.sha256()
    while count:
        chunk = stream.read(min(count, _CHUNK))
        if not chunk:
            raise PreviewError("file ended before its declared size")
        digest.update(chunk)
        if output is not None and output.write(chunk) != len(chunk):
            raise PreviewError("short write while staging a workspace file")
        count -= len(chunk)
    return digest.hexdigest()


# Git's auto-text heuristic treats these bytes as neither binary controls nor
# part of a line ending (including high bytes, but not DEL).
_EOL_PRINTABLE = b"\b\t\f\x1b" + bytes(range(32, 127)) + bytes(range(128, 256))


def _normalized_hash(stream: IO[bytes], count: int, *, auto: bool) -> str | None:
    """Hash Git-style CRLF-to-LF conversion, or return None if not applicable."""
    digest = hashlib.sha256()
    printable = nonprintable = 0
    changed = binary = False
    pending = b""
    while count:
        chunk = stream.read(min(count, _CHUNK))
        if not chunk:
            raise PreviewError("file ended before its declared size")
        count -= len(chunk)
        chunk, pending = pending + chunk, b""
        if count and chunk.endswith(b"\r"):
            chunk, pending = chunk[:-1], b"\r"
        if binary:
            continue  # Still consume the declared size for cat-file's batch stream.
        normalized = chunk.replace(b"\r\n", b"\n")
        changed |= len(normalized) != len(chunk)
        if auto:
            binary = b"\r" in normalized or b"\0" in normalized
            controls = len(normalized.translate(None, _EOL_PRINTABLE + b"\n"))
            printable += len(normalized) - normalized.count(b"\n") - controls
            nonprintable += controls - int(not count and normalized.endswith(b"\x1a"))
        digest.update(normalized)
    if not changed or binary or (printable >> 7) < nonprintable:
        return None
    return digest.hexdigest()


def _looks_sensitive(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].casefold()
    return (name in {".ssh", ".aws", ".netrc", "credentials", "credentials.json",
                     "apikey.txt", "secrets.json", "providers.toml"}
            or name.startswith((".env", "id_rsa", "id_ed25519"))
            or name.endswith((".key", ".pem", ".pfx", ".p12", ".kdbx")))


@dataclass
class _Budget:
    remaining: int
    entries: int = 0

    def entry(self, parts: tuple[str, ...]) -> None:
        self.entries += 1
        if self.entries > _MAX_ENTRIES or len(parts) > MAX_DEPTH:
            raise PreviewError("workspace exceeds the entry count or path depth limit")

    def bytes(self, size: int) -> None:
        if not 0 <= size <= self.remaining:
            raise PreviewError("selected workspace exceeds max_bytes")
        self.remaining -= size


class _CopySink(Protocol):
    def bind_git(self, revision: str, upstream_tip: str | None) -> None: ...

    def file(self, path: str, stream: IO[bytes], length: int, mode: str) -> str: ...


@contextmanager
def _working_file(root: Directory, parts: tuple[str, ...], *, gitlink: bool) -> Iterator[IO[bytes] | None]:
    """Open a selected file no-follow, distinguishing deletions from unsafe links."""
    with ExitStack() as stack:
        for index, part in enumerate(parts):
            target = part if root.posix_fd is not None else _extended(root.path / part)
            try:
                info = os.stat(target, dir_fd=root.posix_fd, follow_symlinks=False)
            except FileNotFoundError:
                yield None
                return
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise PreviewError(f"link or reparse point in working tree: {'/'.join(parts)!r}")
            if index == len(parts) - 1:
                if gitlink and stat.S_ISDIR(info.st_mode):
                    raise PreviewError(f"Git submodule or nested checkout in working tree: {'/'.join(parts)!r}")
                yield None if stat.S_ISDIR(info.st_mode) else stack.enter_context(root.file(part))
                return
            if stat.S_ISREG(info.st_mode):  # A directory was replaced by a file.
                yield None
                return
            root = stack.enter_context(root.child(part))


@dataclass
class _Scan:
    source: Source
    budget: _Budget
    sink: _CopySink | None = None
    entries: dict[str, dict[str, object]] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    warnings: set[str] = field(default_factory=set)
    excluded: int = 0
    not_included: int = 0
    size: int = 0
    files: int = 0
    revision: str | None = None
    upstream_tip: str | None = None
    branch: str | None = None
    dirty_counts: dict[str, int] = field(default_factory=lambda: {"modified": 0, "added": 0, "deleted": 0})
    effective_exclude: tuple[str, ...] = ()

    def exclude(self, parts: tuple[str, ...]) -> bool:
        excluded = False
        for rule in self.source.exclude:
            negated = rule.startswith("!")
            if matches(rule[1:] if negated else rule, parts):
                excluded = not negated
        self.excluded += int(excluded)
        return excluded

    def include(self, parts: tuple[str, ...]) -> bool:
        selection = self.source.include
        return not selection or any(matches(pattern, parts) for pattern in selection)

    def _entry(self, path: str, record: dict[str, object]) -> None:
        other = self.names.setdefault(collisions_key(path), path)
        if other != path:
            raise PreviewError(f"case or Unicode collision: {other!r} and {path!r}")
        previous = self.entries.setdefault(path, record)
        if previous is not record and (previous["kind"] != "directory" or record["kind"] != "directory"):
            raise PreviewError(f"duplicate path or file/directory collision: {path!r}")
        if _looks_sensitive(path):
            self.warnings.add(path)

    def directory(self, parts: tuple[str, ...]) -> None:
        for depth in range(1, len(parts) + 1):
            path = portable(parts[:depth])
            self._entry(path, {"path": path, "kind": "directory"})

    def file(self, parts: tuple[str, ...], stream: IO[bytes], length: int, mode: str) -> str:
        path = portable(parts)
        self.directory(parts[:-1])
        self.budget.bytes(length)
        digest = _hash_stream(stream, length) if self.sink is None else self.sink.file(path, stream, length, mode)
        self._entry(path, {"path": path, "kind": "file", "size": length, "sha256": digest, "mode": mode})
        self.size += length
        self.files += 1
        return digest

    def folder(self, directory: Directory, prefix: tuple[str, ...] = ()) -> None:
        for name, is_dir in directory.entries():
            parts = (*prefix, name)
            self.budget.entry(parts)
            if name.casefold() == ".git":
                raise PreviewError("reserved .git path in folder source; use a Git source for a checkout")
            if self.exclude(parts):
                continue
            if is_dir:
                portable(parts)
                with directory.child(name) as child:
                    if self.include(parts):
                        self.directory(parts)
                    self.folder(child, parts)
            elif not self.include(parts):
                self.not_included += 1
            else:
                portable(parts)
                with directory.file(name) as stream:
                    before = os.fstat(stream.fileno())
                    mode = "100755" if os.name != "nt" and before.st_mode & stat.S_IXUSR else "100644"
                    self.file(parts, stream, before.st_size, mode)
                    if stream.read(1) or signature(before) != signature(os.fstat(stream.fileno())):
                        raise PreviewError(f"file changed while it was being read: {'/'.join(parts)!r}")

    def working_tree(self, git: GitTree) -> None:
        # The base and index together define tracked paths (including staged
        # additions and staged removals). Git supplies metadata, never bytes
        # or stat-cache decisions for the live payload.
        base: dict[tuple[str, ...], tuple[str, str]] = {}
        index: dict[tuple[str, ...], str] = {}
        index_blobs: dict[tuple[str, ...], str] = {}
        eol_attrs: dict[tuple[str, ...], bytes] = {}
        others: set[tuple[str, ...]] = set()
        with git.reader("ls-tree", "--full-tree", "-rz", git.revision) as (_, listing):
            for mode, _, oid, parts in git.listing(listing):
                self.budget.entry(parts)
                base[parts] = (mode, oid)
        # Include staged removals for their EOL attributes, too. ls-files
        # overlays HEAD-only paths at stage 1, not as stage 0 index entries.
        fmt = "%(objectmode) %(objectname) %(stage) %(eolattr)%x09%(path)"
        with git.reader("ls-files", f"--with-tree={git.revision}", f"--format={fmt}", "-z", "--") as (_, listing):
            for record in git_records(listing):
                header, _, raw = record.partition(b"\t")
                fields = header.split(b" ", 3)
                if len(fields) != 4 or not raw:
                    raise PreviewError("invalid Git index entry")
                mode, index_oid, stage = (field.decode("ascii") for field in fields[:3])
                parts = git_path(raw)
                if parts not in base and parts not in index:
                    self.budget.entry(parts)
                # Unmerged stages may disagree on mode. Prefer stage 0/ours
                # for the Windows executable bit; reject current gitlinks.
                if parts not in index or stage == "2" or mode == "160000":
                    index[parts] = mode
                if stage == "0" and mode in ("100644", "100755"):
                    index_blobs[parts] = index_oid
                eol_attrs[parts] = fields[3]
        auto_eol = git.auto_eol()
        with git.reader("ls-files", "--others", "--exclude-standard", "-z", "--") as (_, listing):
            for record in git_records(listing):
                parts = git_path(record.removesuffix(b"/"))
                self.budget.entry(parts)
                if record.endswith(b"/"):
                    index[parts] = "160000"  # Untracked nested Git checkout.
                else:
                    others.add(parts)

        defaults = DEFAULT_WORKING_TREE_EXCLUDES if self.source.include_default_excludes else ()
        local_rules = (*load_sandboxignore(self.source.path), *self.source.exclude)
        self.effective_exclude = (*defaults, *local_rules)
        with (open_directory(self.source.path) as root,
              git.reader("cat-file", "--batch", batch=True) as (stdin, blobs)):
            assert stdin is not None
            for parts in sorted(base.keys() | index.keys() | others):
                def applies(rule: str, path: tuple[str, ...]) -> bool:
                    return any(matches(rule, path[:n]) for n in range(1, len(path) + 1))

                folded = tuple(part.casefold() for part in parts)
                excluded = any(applies(rule, folded) for rule in defaults)
                for rule in local_rules:
                    if applies(rule.removeprefix("!"), parts):
                        excluded = not rule.startswith("!")
                if excluded:
                    self.excluded += 1
                    continue
                if not self.include(parts):
                    self.not_included += 1
                    continue
                path = portable(parts)
                base_mode, oid = base.get(parts, ("100644", None))
                index_mode = index.get(parts, base_mode)
                with _working_file(root, parts, gitlink=index_mode == "160000") as stream:
                    if stream is None:
                        self.dirty_counts["deleted"] += int(oid is not None)
                        continue
                    before = os.fstat(stream.fileno())
                    executable = (index_mode == "100755" if os.name == "nt" else before.st_mode & stat.S_IXUSR)
                    mode = "100755" if executable else "100644"
                    digest = self.file(parts, stream, before.st_size, mode)
                    if oid is None:
                        self.dirty_counts["added"] += 1
                    elif mode != base_mode:
                        self.dirty_counts["modified"] += 1
                    else:
                        size = blob_size(stdin, blobs, oid)
                        base_digest = _hash_stream(blobs, size)
                        if blobs.read(1) != b"\n":
                            raise PreviewError("Git blob delimiter is missing")
                        modified = base_digest != digest
                        attr = eol_attrs.get(parts, b"")
                        if modified and before.st_size > size and (auto_eol if not attr else attr != b"-text"):
                            # Only the summary uses the normalized comparison.
                            # The snapshot and manifest above use raw disk bytes.
                            auto = not attr or attr.startswith(b"text=auto")
                            stream.seek(0)
                            modified = _normalized_hash(stream, before.st_size, auto=auto) != base_digest
                            index_oid = index_blobs.get(parts)
                            if not modified and auto and index_oid is not None and index_oid != oid:
                                # Auto conversion preserves legacy CRLF text in the index.
                                index_size = blob_size(stdin, blobs, index_oid)
                                modified = _normalized_hash(blobs, index_size, auto=True) is not None
                                if blobs.read(1) != b"\n":
                                    raise PreviewError("Git blob delimiter is missing")
                        self.dirty_counts["modified"] += int(modified)
                    if stream.read(1) or signature(before) != signature(os.fstat(stream.fileno())):
                        raise PreviewError(f"file changed while it was being read: {path!r}")

    def git(self) -> None:
        with open_git(self.source) as git:
            self.revision, self.upstream_tip = git.revision, git.upstream_tip
            self.branch = git.branch
            if self.sink is not None:
                self.sink.bind_git(git.revision, git.upstream_tip)
            if self.source.git_mode == "working_tree":
                self.working_tree(git)
                return
            with (git.reader("ls-tree", "--full-tree", "-rtz", git.revision) as (_, listing),
                  git.reader("cat-file", "--batch", batch=True) as (stdin, blobs)):
                assert stdin is not None
                pruned: set[tuple[str, ...]] = set()
                for mode, kind, oid, parts in git.listing(listing):
                    self.budget.entry(parts)
                    if any(parts[:n] in pruned for n in range(1, len(parts))):
                        continue
                    if self.exclude(parts):
                        if kind == "tree":
                            pruned.add(parts)
                        continue
                    if kind == "tree" and mode == "040000":
                        if self.include(parts):
                            self.directory(parts)
                    elif not self.include(parts):
                        self.not_included += 1
                    elif kind == "blob" and mode in ("100644", "100755"):
                        length = blob_size(stdin, blobs, oid)
                        self.file(parts, blobs, length, mode)
                        if blobs.read(1) != b"\n":
                            raise PreviewError("Git blob delimiter is missing")
                    else:
                        raise PreviewError(f"Git link, submodule or unsupported mode: {'/'.join(parts)!r}")

    def manifest(self) -> dict[str, object]:
        return {"name": self.source.name, "kind": self.source.kind, "access": self.source.access,
                "revision": self.revision,
                **({"input_mode": "working_tree"} if self.source.input_mode == "working_tree" else {}),
                "entries": [self.entries[path] for path in sorted(self.entries)]}

    def summary(self) -> dict[str, object]:
        return {"name": self.source.name, "kind": self.source.kind, "access": self.source.access,
                "path": str(self.source.path), "revision_requested": self.source.revision if self.revision else None,
                "revision": self.revision, "upstream": self.source.upstream, "upstream_tip": self.upstream_tip,
                "allow_unpublished": self.source.allow_unpublished, "include": self.source.include,
                "exclude": self.source.exclude, "files": self.files, "directories": len(self.entries) - self.files,
                "bytes": self.size, "excluded_entries": self.excluded, "not_included_files": self.not_included,
                "sensitive_name_warnings": sorted(self.warnings),
                **({"input_mode": self.source.input_mode, "branch": self.branch, "base_commit": self.revision}
                   if self.source.input_mode is not None else {}),
                **({"dirty_counts": self.dirty_counts, "effective_exclude": self.effective_exclude,
                    "include_default_excludes": self.source.include_default_excludes}
                   if self.source.input_mode == "working_tree" else {})}


def build_preview(profile: Profile) -> dict[str, object]:
    """Hash selected file bytes, not paths alone. No source content is copied or executed."""
    return _build_preview(profile)


def _build_preview(profile: Profile, sink_for: Callable[[Source], _CopySink] | None = None) -> dict[str, object]:
    budget = _Budget(profile.max_bytes)
    scans = []
    for source in profile.sources:
        scan = _Scan(source, budget, None if sink_for is None else sink_for(source))
        try:
            if source.kind == "git":
                scan.git()
            else:
                with open_directory(source.path) as directory:
                    scan.folder(directory)
        except (PreviewError, OSError, subprocess.SubprocessError) as exc:
            raise PreviewError(f"source {source.name!r}: {exc}") from exc
        scans.append(scan)
    manifest = {"version": 1, "sources": [scan.manifest() for scan in scans]}
    summary = {"version": 1, "max_bytes": profile.max_bytes,
               "total_files": sum(scan.files for scan in scans),
               "total_bytes": profile.max_bytes - budget.remaining,
               "sources": [scan.summary() for scan in scans], "manifest_sha256": sha256(manifest)}
    return {**summary, "preview_sha256": sha256(summary), "manifest": manifest}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path, help="operator-owned JSON workspace profile")
    parser.add_argument("--summary", action="store_true", help="omit the individual manifest entries")
    args = parser.parse_args()
    try:
        result = build_preview(load_profile(args.profile))
    except (PreviewError, OSError) as exc:
        print(f"Gate B preview failed: {str(exc).encode('ascii', 'backslashreplace').decode('ascii')}", file=sys.stderr)
        return 2
    if args.summary:
        del result["manifest"]
    json.dump(result, sys.stdout, indent=2, ensure_ascii=True)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
