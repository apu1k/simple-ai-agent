"""Read Git metadata and raw blobs without checkout, filters, lazy fetch or network."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Timer
from typing import IO

from night_shifts.gate_b_files import open_directory
from night_shifts.gate_b_profile import OID, PreviewError, Source
from night_shifts.git_checkout import GitCheckout, resolve_git_checkout


def _git_exe() -> Path:
    # Ignore relative PATH components and implicit current-directory executable search.
    for part in os.get_exec_path():
        directory = Path(part)
        candidate = directory / ("git.exe" if os.name == "nt" else "git")
        if directory.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve(strict=True)
    raise PreviewError("Git was not found on the trusted host PATH")


@dataclass(frozen=True)
class GitTree:
    checkout: GitCheckout
    exe: Path
    env: Mapping[str, str]
    revision: str
    upstream_tip: str | None
    branch: str | None = None

    def command(self, *args: str) -> list[str]:
        return [str(self.exe), "--no-pager", "--no-replace-objects", *self.checkout.git_args(),
                "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
                "-c", "core.commitGraph=false", *args]

    def _user_config_env(self, *, system: bool = False) -> dict[str, str]:
        keys = {"HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL"}
        env = dict(self.env)
        del env["GIT_CONFIG_GLOBAL"]
        if system:
            del env["GIT_CONFIG_NOSYSTEM"]
            keys.update({"GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_SYSTEM", "GIT_ATTR_NOSYSTEM"})
        env.update({key: value for key, value in os.environ.items() if key.upper() in keys})
        return env

    def auto_eol(self) -> bool:
        # Git for Windows can set autocrlf in system config. Read the effective
        # setting, but never use this config to ask Git to convert file bytes.
        result = subprocess.run(
            self.command("config", "--includes", "--null", "--type=bool-or-str", "--get", "core.autocrlf"),
            cwd=self.checkout.work_tree, env=self._user_config_env(system=True),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
        if result.returncode == 1:
            return False  # Not configured.
        if result.returncode != 0 or result.stdout.lower() not in (b"false\0", b"true\0", b"input\0"):
            raise PreviewError("could not read Git core.autocrlf")
        return result.stdout != b"false\0"

    @contextmanager
    def reader(self, *args: str, batch: bool = False) -> Iterator[tuple[IO[bytes] | None, IO[bytes]]]:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cwd, env = self.exe.parent, self.env
        if args[0] == "ls-files":
            cwd = self.checkout.work_tree
            args = ("-c", "core.fsmonitor=false", *args)
            if "--exclude-standard" in args:
                # ls-files applies ignore rules without running clean/smudge
                # filters. Honor the user's standard global ignore file too.
                env = self._user_config_env()
            elif any("%(eolattr)" in arg for arg in args):
                # eolattr resolves attribute rules, not eolinfo:worktree (which
                # would read paths itself). Neither clean nor smudge is run.
                env = self._user_config_env(system=True)
        with subprocess.Popen(self.command(*args), cwd=cwd, env=env,
                              stdin=subprocess.PIPE if batch else subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=flags) as process:
            assert process.stdout is not None
            timer = Timer(7200, process.kill)
            timer.daemon = True
            timer.start()
            try:
                yield process.stdin, process.stdout
                if process.stdin is not None:
                    process.stdin.close()
                if process.wait(timeout=30) != 0:
                    raise PreviewError("Git object read failed or timed out")
            finally:
                timer.cancel()
                if process.poll() is None:
                    process.kill()

    def listing(self, stream: IO[bytes]) -> Iterator[tuple[str, str, str, tuple[str, ...]]]:
        for record in git_records(stream):
            try:
                header, path = record.split(b"\t", 1)
                mode, kind, oid = header.decode("ascii").split()
                parts = git_path(path)
            except (ValueError, UnicodeError) as exc:
                raise PreviewError("malformed or non-UTF-8 Git tree entry") from exc
            if not OID.fullmatch(oid):
                raise PreviewError("invalid Git tree object")
            yield mode, kind, oid, parts


def git_records(stream: IO[bytes]) -> Iterator[bytes]:
    tail = b""
    while block := stream.read(64 * 1024):
        *records, tail = (tail + block).split(b"\0")
        for record in records:
            if len(record) > 8192:
                raise PreviewError("oversized Git listing entry")
            yield record
        if len(tail) > 8192:
            raise PreviewError("oversized Git listing entry")
    if tail:
        raise PreviewError("Git listing was truncated")


def git_path(path: bytes) -> tuple[str, ...]:
    try:
        parts = tuple(path.decode("utf-8").split("/"))
    except UnicodeError as exc:
        raise PreviewError("non-UTF-8 Git path") from exc
    if any(part.casefold() == ".git" for part in parts):
        raise PreviewError("reserved .git path")
    return parts


def blob_size(writer: IO[bytes], reader: IO[bytes], oid: str) -> int:
    writer.write(oid.encode("ascii") + b"\n")
    writer.flush()
    header = reader.readline(256)
    fields = header.split()
    if (not header.endswith(b"\n") or len(fields) != 3 or fields[0] != oid.encode("ascii")
            or fields[1] != b"blob" or not fields[2].isdigit()):
        raise PreviewError("Git blob was missing, invalid or not available locally")
    return int(fields[2])


@contextmanager
def open_git(source: Source, *, report_branch: bool = False) -> Iterator[GitTree]:
    # The local Git installation, config and object store are trusted.
    with ExitStack() as stack:
        try:
            root = stack.enter_context(open_directory(source.path))
        except OSError as exc:
            raise PreviewError(f"cannot open Git checkout {str(source.path)!r}: {exc}") from exc
        checkout = stack.enter_context(resolve_git_checkout(root))
        exe = _git_exe()
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}}
        env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
                    "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
                    "GIT_GRAFT_FILE": os.devnull, "GIT_ALLOW_PROTOCOL": "",
                    "GIT_COMMON_DIR": str(checkout.common_dir)})
        git = GitTree(checkout, exe, env, "", None)

        def run(*args: str) -> subprocess.CompletedProcess[bytes]:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            return subprocess.run(git.command(*args), cwd=exe.parent, env=env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=30, creationflags=flags, check=False)

        def resolve(rev: str, *, peel: bool) -> str:
            result = run("rev-parse", "--verify", "--end-of-options", rev + ("^{commit}" if peel else ""))
            try:
                oid = result.stdout.decode("ascii").strip()
            except UnicodeError as exc:
                raise PreviewError("invalid Git commit identity") from exc
            if result.returncode != 0 or not OID.fullmatch(oid):
                raise PreviewError(f"Git reference is unavailable locally: {rev!r}")
            return oid

        def branch_name() -> str | None:
            result = run("symbolic-ref", "--quiet", "HEAD")
            if result.returncode == 1 or (result.returncode == 0 and not result.stdout.startswith(b"refs/heads/")):
                return None
            if result.returncode != 0:
                raise PreviewError("could not read the current Git branch")
            return result.stdout.removeprefix(b"refs/heads/").rstrip(b"\n").decode("utf-8", errors="replace")

        if source.git_mode == "working_tree" and source.revision != "HEAD":
            raise PreviewError("working_tree input_mode requires revision HEAD")
        revision = resolve(source.revision, peel=True)
        if source.revision != "HEAD" and source.revision != revision:
            raise PreviewError("the pinned Git object must be the commit itself, not a tag")
        tip = None
        if source.git_mode == "published":
            if source.upstream is None or run("symbolic-ref", "-q", source.upstream).returncode != 1:
                raise PreviewError("use a direct local remote-tracking branch, not a symbolic reference")
            tip = resolve(source.upstream, peel=False)
            if run("merge-base", "--is-ancestor", revision, tip).returncode != 0:
                raise PreviewError("commit is not proven reachable from the local upstream tip; fetch first or opt in")
        branch = branch_name() if report_branch or source.input_mode is not None else None
        yield GitTree(checkout, exe, env, revision, tip, branch)
        if source.git_mode == "working_tree" and (resolve("HEAD", peel=True), branch_name()) != (revision, branch):
            raise PreviewError("working tree HEAD changed during snapshot")
