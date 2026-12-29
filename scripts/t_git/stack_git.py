"""Bounded local Git operations for isolated stack preparation; never a push."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .errors import EXIT_BLOCKED, EXIT_CONFLICT, EXIT_INVALID, TGitError

SHA = re.compile(r"[0-9a-f]{40}\Z")
BATCH_TIMEOUT = 60
MAX_COMMITS = 256
MAX_OUTPUT = 8 * 1024 * 1024
_IDENTITY = re.compile(rb"(.+) <([^<>\r\n]+)> ([0-9]+ [+-][0-9]{4})\Z")


def fail(code: str, message: str, *, exit_code: int = EXIT_INVALID,
         **details: Any) -> None:
    raise TGitError(code, message, exit_code=exit_code, details=details)


def sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        fail("stack-invalid-sha", f"{field} requires an exact SHA-1 commit.")
    return value


class Git:
    """No ambient GIT_* overrides, hooks, global config, network, or text filters."""

    def __init__(self, repo: Path):
        self.repo = repo

    def _command(self, *args: str) -> tuple[list[str], dict[str, str]]:
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GIT_")}
        env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
                    "GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull})
        env["GIT_NO_LAZY_FETCH"] = "1"
        argv = ["git", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false",
                "-c", f"core.hooksPath={os.devnull}", "-c", "init.templateDir=",
                "-c", "commit.gpgSign=false", "-c", "rerere.enabled=false",
                "-c", "submodule.recurse=false",
                "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
                "-c", "core.quotePath=true", "-C", str(self.repo), *args]
        return argv, env

    def run(self, *args: str, data: bytes | None = None,
            identity: dict[str, str] | None = None,
            allowed: tuple[int, ...] = (0,)) -> tuple[int, bytes]:
        argv, env = self._command(*args)
        env.update(identity or {})
        try:
            proc = subprocess.run(argv, input=data, capture_output=True,
                                  timeout=60, check=False, env=env)
        except (OSError, subprocess.SubprocessError) as error:
            fail("stack-git-unavailable", "Local Git operation did not complete.",
                 exit_code=EXIT_BLOCKED, operation=args[0], cause=type(error).__name__)
        if len(proc.stdout) > MAX_OUTPUT or len(proc.stderr) > MAX_OUTPUT:
            fail("stack-output-limit", "Local Git evidence exceeded its byte limit.",
                 exit_code=EXIT_BLOCKED, operation=args[0])
        if proc.returncode not in allowed:
            # Do not expose arbitrary commit/file content from Git diagnostics.
            fail("stack-git-refused", "Local Git operation refused.",
                 exit_code=EXIT_BLOCKED, operation=args[0], git_exit=proc.returncode)
        return proc.returncode, proc.stdout

    def text(self, *args: str) -> str:
        raw = self.run(*args)[1]
        try:
            return raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            fail("stack-non-utf8-evidence", "Git metadata is not UTF-8.",
                 exit_code=EXIT_BLOCKED)

    def head(self, ref: str) -> str:
        _, raw = self.run("show-ref", "--verify", "--hash", ref, allowed=(0, 1, 128))
        value = raw.decode("ascii", errors="replace").strip()
        if not SHA.fullmatch(value):
            fail("stack-ref-unavailable", "A pinned local branch is unavailable.",
                 exit_code=EXIT_CONFLICT, ref=ref)
        self.commit(value)
        return value

    def commit(self, oid: str) -> dict[str, Any]:
        sha(oid, "commit")
        raw = self.run("cat-file", "commit", oid)[1]
        return self._parse_commit(oid, raw)

    @staticmethod
    def _parse_commit(oid: str, raw: bytes) -> dict[str, Any]:
        object_id = hashlib.sha1(b"commit " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
        if object_id != oid:
            fail("stack-object-mismatch", "Commit content does not match the pinned SHA.",
                 exit_code=EXIT_CONFLICT, expected_sha=oid, observed_sha=object_id)
        header, separator, message = raw.partition(b"\n\n")
        if not separator:
            fail("stack-commit-invalid", "Commit object has no header boundary.")
        fields: dict[str, list[bytes]] = {}
        for line in header.split(b"\n"):
            if line.startswith(b" "):
                continue
            key, _, value = line.partition(b" ")
            fields.setdefault(key.decode("ascii"), []).append(value)
        tree = sha(fields.get("tree", [b""])[0].decode("ascii"), "tree")
        parents = [sha(value.decode("ascii"), "parent")
                   for value in fields.get("parent", [])]
        identity = {}
        for role in ("author", "committer"):
            values = fields.get(role, [])
            match = _IDENTITY.fullmatch(values[0]) if len(values) == 1 else None
            if not match:
                fail("stack-identity-invalid", "Commit identity cannot be preserved.")
            try:
                name, email, date = [item.decode("utf-8") for item in match.groups()]
            except UnicodeDecodeError:
                fail("stack-identity-encoding", "Commit identity is not UTF-8.")
            prefix = "GIT_" + role.upper()
            identity.update({prefix + "_NAME": name, prefix + "_EMAIL": email,
                             prefix + "_DATE": date})
        encoding = fields.get("encoding", [b"UTF-8"])
        if len(encoding) != 1 or encoding[0].lower() not in (b"utf-8", b"utf8"):
            fail("stack-message-encoding", "Non-UTF-8 commits are not rewritable.")
        try:
            message.decode("utf-8")
        except UnicodeDecodeError:
            fail("stack-message-encoding", "Commit message is not UTF-8.")
        return {"sha": oid, "tree": tree, "parents": parents,
                "identity": identity, "message": message,
                "signed": "gpgsig" in fields or "gpgsig-sha256" in fields}

    def linear(self, base: str, head: str) -> list[str]:
        if base == head:
            return []
        sha(head, "commit")
        argv, env = self._command("cat-file", "--batch")
        try:
            # Keep diagnostics out of the protocol and avoid a full stderr pipe.
            with tempfile.TemporaryFile() as errors, subprocess.Popen(
                argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=errors,
            ) as proc:
                expired = threading.Event()

                def abort() -> None:
                    expired.set()
                    proc.kill()

                timer = threading.Timer(BATCH_TIMEOUT, abort)
                try:
                    timer.start()
                    result = self._walk(proc, base, head)
                    proc.stdin.close()
                    if proc.stdout.read(1):
                        _refused()
                    status = proc.wait()
                    if status:
                        _refused(status)
                    return result
                finally:
                    timer.cancel()
                    if timer.ident is not None:
                        timer.join()
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()
                    if expired.is_set():
                        raise subprocess.TimeoutExpired(argv, BATCH_TIMEOUT)
                    if os.fstat(errors.fileno()).st_size > MAX_OUTPUT:
                        _output_limit()
        except (OSError, subprocess.SubprocessError) as error:
            fail("stack-git-unavailable", "Local Git operation did not complete.",
                 exit_code=EXIT_BLOCKED, operation="cat-file", cause=type(error).__name__)

    def _walk(self, proc: subprocess.Popen, base: str, head: str) -> list[str]:
        result = []
        tip = head
        while tip != base:
            if len(result) >= MAX_COMMITS:
                fail("stack-range-limit", "Rewrite range exceeds the commit limit.",
                     exit_code=EXIT_BLOCKED, max_commits=MAX_COMMITS)
            commit = self._parse_commit(tip, _batch_read(proc, tip))
            if len(commit["parents"]) != 1:
                fail("stack-nonlinear-range", "Rewrite requires a linear anchored range.",
                     exit_code=EXIT_CONFLICT, commit=tip, expected_base=base)
            result.append(tip)
            tip = commit["parents"][0]
        return list(reversed(result))

    def write_commit(self, template: dict[str, Any], tree: str, parent: str,
                     message: bytes | None = None) -> str:
        raw = self.run("commit-tree", tree, "-p", parent,
                       data=template["message"] if message is None else message,
                       identity=template["identity"])[1]
        result = sha(raw.decode("ascii").strip(), "prepared commit")
        observed = self.commit(result)
        if observed["parents"] != [parent] or observed["tree"] != tree:
            fail("stack-commit-readback", "Prepared parent or tree did not match.",
                 exit_code=EXIT_CONFLICT)
        return result

    def delta_digest(self, base: str, head: str) -> str:
        raw = self.run(*self._DIFF_CONFIG, "diff", *self._PATCH, base, head, "--")[1]
        return self._digest(raw)

    _DIFF_CONFIG = ("-c", "diff.algorithm=myers", "-c", "diff.indentHeuristic=false")
    _PATCH = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
              "--binary", "--full-index", "--unified=0", "--ignore-submodules=none",
              "--submodule=short")

    def mirror_delta_pair(self, base: str, old: str, parent: str, new: str) -> tuple[str, str]:
        """Prove both sides before replay advances, including empty commits."""
        pairs = ((base, old), (parent, new))
        data = "".join(f"{sha(h, 'head')} {sha(b, 'base')}\n" for b, h in pairs)
        try:
            raw = self.run(*self._DIFF_CONFIG, "diff-tree", "--stdin", "--always",
                           "-p", *self._PATCH, data=data.encode("ascii"))[1]
        except TGitError as error:
            if error.code != "stack-output-limit":
                raise
            # The combined response may exceed the individual evidence limit.
        else:
            # Git emits a full commit ID even for empty patches. Never split on
            # a substring in patch content or trust missing/extra boundaries.
            headers = list(re.finditer(rb"(?m)^([0-9a-f]{40})\n", raw))
            if (len(headers) == 2 and headers[0].start() == 0
                    and [m[1] for m in headers] == [old.encode(), new.encode()]):
                left, right = headers
                return self._digest(raw[left.end():right.start()]), self._digest(raw[right.end():])
        return self.delta_digest(base, old), self.delta_digest(parent, new)

    @staticmethod
    def _digest(raw: bytes) -> str:
        # Keep payload bytes (including binary patches, CRLF, and modes). Only
        # hunk positions and index object identities may change during rebase.
        lines = []
        for line in raw.split(b"\n"):
            if re.fullmatch(rb"index [0-9a-f]{40}\.\.[0-9a-f]{40}(?: [0-7]{6})?", line):
                continue
            lines.append(b"@@" if line.startswith(b"@@ ") else line)
        return hashlib.sha256(b"\n".join(lines)).hexdigest()


def _refused(status: int | None = None) -> None:
    fail("stack-git-refused", "Local Git operation refused.",
         exit_code=EXIT_BLOCKED, operation="cat-file", git_exit=status)


def _output_limit() -> None:
    fail("stack-output-limit", "Local Git evidence exceeded its byte limit.",
         exit_code=EXIT_BLOCKED, operation="cat-file")


def _batch_read(proc: subprocess.Popen, oid: str) -> bytes:
    expected = oid.encode("ascii")
    proc.stdin.write(expected + b"\n")
    proc.stdin.flush()
    header = proc.stdout.readline(128)
    match = re.fullmatch(rb"([0-9a-f]{40}) commit ([0-9]+)\n", header)
    if not match or match[1] != expected:
        _refused()
    size = int(match[2])
    if size > MAX_OUTPUT:
        _output_limit()
    raw = proc.stdout.read(size)
    if len(raw) != size or proc.stdout.read(1) != b"\n":
        _refused()
    return raw
