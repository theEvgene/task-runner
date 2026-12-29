"""Signed Lenovo first-import observation for mirror-pr GitLab branches.

The adapter never reads GitLab directly from Dell.  Every branch observation is
a fresh signed first-export job executed on Lenovo, verified and imported by the
existing Dell driver, and only then fetched from the verified local copy into
the mirror repository.  The temporary workspace is never inside the mirror
repository, the queue, or the shared LAN directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator, Sequence

from .errors import EXIT_BLOCKED, EXIT_UNKNOWN, TGitError
from .proc import Runner, last_json_object

SCRIPTS = Path(__file__).resolve().parents[1]
DELL = SCRIPTS / "dell_lan"
BRIDGE = SCRIPTS / "lan_bridge" / "lan_bridge.py"
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_TOKEN = re.compile(r"[0-9a-f]{16}\Z")
_JOB = re.compile(r"[0-9a-f]{32}\Z")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*\Z")
_JOBID = re.compile(r"^JOBID=([0-9a-f]{32})\s*$", re.MULTILINE)
PINS = (
    "expected_lenovo_driver_sha256",
    "expected_dell_driver_sha256",
    "expected_lenovo_common_sha256",
    "expected_dell_common_sha256",
    "expected_bridge_sha256",
)
FIRST_EXPORT_SCHEMA = "dell-lan-first-export/1"
FIRST_REQUEST_SCHEMA = "dell-lan-first-request/1"
FIRST_IMPORT_SCHEMA = "dell-first-import/1"
INIT_DEFAULT_BRANCH = "mirror-pr-transient"


@dataclass(frozen=True)
class SignedImport:
    branch: str
    tip: str
    repo: Path
    receipt: dict[str, Any]
    job_id: str


def _fail(code: str, message: str, *, exit_code: int = EXIT_UNKNOWN,
          **details: Any) -> None:
    raise TGitError(code, message, exit_code=exit_code, details=details)


def _digest(*paths: Path) -> str:
    digest = hashlib.sha256()
    for path in paths:
        try:
            digest.update(path.read_bytes())
        except OSError as error:
            _fail("mirror-pr-signed-route-unavailable",
                  "A trusted signed-route driver file is unreadable",
                  detail=type(error).__name__, path=path.name)
    return digest.hexdigest()


def trust_pins(config: dict[str, Any]) -> dict[str, str]:
    """Resolve the five first-import trust pins.

    Explicit pins in the optional config ``first_import`` object win; otherwise
    they are computed from the verified local driver bytes.  Config validation
    has already checked that any explicit override is one 64-hex digest.
    """

    overrides = config.get("first_import")
    overrides = overrides if isinstance(overrides, dict) else {}
    common = _digest(DELL / "dell_lan_common.py", DELL / "dell_lan_paths.py",
                     DELL / "dell_lan_queue.py")
    defaults = {
        "expected_lenovo_driver_sha256": _digest(DELL / "lenovo_first_export.py"),
        "expected_dell_driver_sha256": _digest(DELL / "dell_first_import.py",
                                               DELL / "dell_first_import_verify.py"),
        "expected_lenovo_common_sha256": common,
        "expected_dell_common_sha256": common,
        "expected_bridge_sha256": _digest(BRIDGE),
    }
    result = {}
    for pin in PINS:
        value = overrides.get(pin, defaults[pin])
        if not isinstance(value, str) or not _DIGEST.fullmatch(value.lower()):
            _fail("mirror-pr-config-invalid", "first_import pin is not a 64-hex digest",
                  field=pin)
        result[pin] = value.lower()
    return result


def _run(runner: Runner, argv: Sequence[str], what: str) -> tuple[int, str, str]:
    try:
        code, out, err = runner([str(part) for part in argv])
    except OSError as error:
        _fail("mirror-pr-signed-route-unavailable",
              f"{what} could not start", exit_code=EXIT_UNKNOWN,
              detail=str(error)[:200])
    return int(code), str(out or ""), str(err or "")


def _lenovo_driver_dir(checkout: str) -> str:
    if checkout.startswith("/"):
        return str(PurePosixPath(checkout) / "scripts" / "dell_lan")
    return str(PureWindowsPath(checkout) / "scripts" / "dell_lan")


def _local_shared(route: dict[str, Any]) -> Path:
    # The Dell request writer and importer both address one shared directory;
    # prefer the Dell-side path and accept the Lenovo spelling when it is the
    # locally mounted spelling (as in the existing first-import fixtures).
    candidates: list[str] = []
    for field in ("shared_dell_dir", "shared_lenovo_dir"):
        value = route.get(field)
        if isinstance(value, str) and value and value not in candidates:
            candidates.append(value)
    for value in candidates:
        try:
            path = Path(value)
        except (OSError, ValueError):
            continue
        if path.is_absolute() and path.is_dir():
            return path
    _fail("mirror-pr-signed-route-unavailable",
          "The signed route shared directory is not accessible on Dell",
          exit_code=EXIT_BLOCKED,
          fields={"shared_dell_dir": route.get("shared_dell_dir"),
                  "shared_lenovo_dir": route.get("shared_lenovo_dir")})
    raise AssertionError("unreachable")


def _validate_branch(branch: str) -> None:
    if (not isinstance(branch, str) or not _BRANCH.fullmatch(branch)
            or ".." in branch or branch.startswith("-")):
        _fail("mirror-pr-branch-invalid", "GitLab branch name is not safe",
              branch=branch, exit_code=EXIT_BLOCKED)


def transient_branch(branch: str) -> str:
    """An ``init.defaultBranch`` value that cannot equal the observed branch."""

    candidate = INIT_DEFAULT_BRANCH
    while candidate == branch:
        candidate += "-x"
    return candidate


@contextmanager
def _transient_init_branch(branch: str) -> Iterator[None]:
    """Pin ``init.defaultBranch`` for this process while the import runs.

    The first-import driver creates a non-bare repository with a plain
    ``git init`` and fetches into ``refs/heads/<branch>``.  A host default
    branch equal to the observed branch would leave that branch checked out
    (unborn) and make Git refuse the fetch.  The ``GIT_CONFIG_*`` entries are
    process-local and restored after the subprocess returns.
    """

    try:
        count = max(int(os.environ.get("GIT_CONFIG_COUNT", "0")), 0)
    except ValueError:
        count = 0
    names = ("GIT_CONFIG_COUNT", f"GIT_CONFIG_KEY_{count}", f"GIT_CONFIG_VALUE_{count}")
    saved = {name: os.environ.get(name) for name in names}
    os.environ["GIT_CONFIG_COUNT"] = str(count + 1)
    os.environ[f"GIT_CONFIG_KEY_{count}"] = "init.defaultBranch"
    os.environ[f"GIT_CONFIG_VALUE_{count}"] = transient_branch(branch)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _same_path(value: Any, expected: Path) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return os.path.normcase(str(Path(value).resolve())) == \
            os.path.normcase(str(expected.resolve()))
    except (OSError, ValueError):
        return False


def _cleanup(root: Path) -> None:
    def retry(function: Any, path: str, _exc: Any) -> None:
        try:
            os.chmod(path, 0o700)
            function(path)
        except OSError:
            pass

    if root.exists():
        shutil.rmtree(root, onerror=retry)


def _before_outside(root: Path, *protected: Path) -> None:
    target = root.resolve()
    for other in protected:
        other_resolved = other.resolve()
        if target == other_resolved or target.is_relative_to(other_resolved) \
                or other_resolved.is_relative_to(target):
            _fail("mirror-pr-signed-route-unavailable",
                  "Signed observation workspace overlaps a protected path",
                  exit_code=EXIT_BLOCKED)


def _read_receipt(path: Path, stdout: str) -> dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            _fail("mirror-pr-signed-route-refused",
                  "First-import receipt is unreadable", detail=type(error).__name__)
    else:
        data = last_json_object(stdout)
    if not isinstance(data, dict) or data.get("schema") != FIRST_IMPORT_SCHEMA:
        _fail("mirror-pr-signed-route-refused",
              "First-import driver returned no valid receipt")
    return data


def _validate_imported(receipt: dict[str, Any], *, job_id: str, remote: str,
                       branch: str, project: str, repo_out: Path, tip_only: bool = False) -> str:
    tip = str(receipt.get("baseSha") or "").lower()
    reasons: list[str] = []
    expected = "observed" if tip_only else "imported"
    if receipt.get("verdict") != expected or receipt.get("reason") != expected:
        reasons.append("verdict")
    if receipt.get("jobId") != job_id:
        reasons.append("jobId")
    if receipt.get("remoteUrl") != remote:
        reasons.append("remoteUrl")
    if receipt.get("refFull") != f"refs/heads/{branch}":
        reasons.append("refFull")
    if not _SHA.fullmatch(tip):
        reasons.append("baseSha")
    repo = receipt.get("repo") if isinstance(receipt.get("repo"), dict) else {}
    if tip_only:
        if repo.get("created") is not False or repo.get("head") is not None:
            reasons.append("repo")
    elif repo.get("head") != tip or repo.get("created") is not True:
        reasons.append("repo")
    try:
        if Path(str(repo.get("path") or "")).resolve() != repo_out.resolve():
            reasons.append("repoPath")
    except OSError:
        reasons.append("repoPath")
    origin = receipt.get("origin") if isinstance(receipt.get("origin"), dict) else {}
    if origin.get("project") != project or origin.get("projectMatches") is not True:
        reasons.append("origin")
    for field in ("driver", "dellDriver", "bridge"):
        row = receipt.get(field) if isinstance(receipt.get(field), dict) else {}
        if row.get("freshness") != "verified-pinned":
            reasons.append(f"{field}Freshness")
    bundle = receipt.get("bundle") if isinstance(receipt.get("bundle"), dict) else {}
    if bundle.get("verified") is not True:
        reasons.append("bundle")
    manifest = receipt.get("manifest") if isinstance(receipt.get("manifest"), dict) else {}
    if manifest.get("match") is not True:
        reasons.append("manifest")
    if reasons:
        _fail("mirror-pr-signed-route-unverified",
              "First-import receipt did not prove the requested GitLab branch",
              exit_code=EXIT_BLOCKED, fields=reasons, job_id=job_id,
              verdict=receipt.get("verdict"), reason=receipt.get("reason"))
    return tip


def _absence_proven(runner: Runner, route: dict[str, Any], job_id: str, *,
                    branch: str, remote: str) -> bool:
    """Inspect the MAC-verified job result to distinguish absence from failure."""

    argv = [
        sys.executable, str(BRIDGE), "fetch",
        "--queue", str(route["queue_dir"]),
        "--key-file", str(route["key_file"]),
        "--key-format", str(route.get("key_format") or "raw"),
        "--id", job_id, "--timeout", "30", "--poll", "1",
    ]
    code, out, err = _run(runner, argv, "lan_bridge fetch")
    if code != 0:
        _fail("mirror-pr-remote-observation-failed",
              "Signed result for the failed first-export job is unavailable",
              job_id=job_id, detail=(err or out).strip()[:200])
    payload = last_json_object(out)
    if not isinstance(payload, dict):
        _fail("mirror-pr-remote-observation-failed",
              "Signed result for the failed first-export job is malformed",
              job_id=job_id)
    status = payload.get("status")
    exit_code = payload.get("exit_code")
    if status == "ok" and not isinstance(exit_code, bool) and exit_code == 0 \
            and not payload.get("timed_out") and not payload.get("output_truncated"):
        _fail("mirror-pr-remote-observation-failed",
              "First-import rejected a result the signed queue reports as successful",
              job_id=job_id)
    exported = last_json_object(str(payload.get("stdout") or ""))
    if (isinstance(exported, dict)
            and exported.get("schema") == FIRST_EXPORT_SCHEMA
            and exported.get("outcome") == "refused"
            and exported.get("reason") == "ref-absent"
            and exported.get("refFull") == f"refs/heads/{branch}"
            and exported.get("remoteUrl") == remote):
        return True
    detail = ""
    if isinstance(exported, dict):
        detail = str(exported.get("detail") or exported.get("reason") or "")
    if not detail:
        detail = str(payload.get("stderr") or "")[:200]
    _fail("mirror-pr-remote-observation-failed",
          "Signed Lenovo branch export failed for a reason other than an absent ref",
          exit_code=EXIT_BLOCKED, job_id=job_id, status=status,
          detail=detail[:200])
    raise AssertionError("unreachable")


@contextmanager
def signed_import_branch(
    runner: Runner,
    *,
    config: dict[str, Any],
    route: dict[str, Any],
    repo: Path,
    host: str,
    project: str,
    remote: str,
    branch: str,
    tip_only: bool = False,
) -> Iterator[SignedImport | None]:
    """Import one GitLab ref through the signed first-export route.

    Yields ``None`` only when the sealed Lenovo export proves the exact ref is
    absent.  Every other failure raises a typed error.  The temporary copy is
    removed on exit; callers must copy needed objects before leaving the
    context.
    """

    _validate_branch(branch)
    shared = _local_shared(route)
    queue = Path(str(route["queue_dir"]))
    workspace = Path(tempfile.mkdtemp(prefix="t-git-mirror-pr-source-"))
    try:
        _before_outside(workspace, repo, queue, shared)
        token = secrets.token_hex(8)
        request_name = f"first-request-{token}.json"
        command_file = workspace / f"first-command-{token}.txt"
        request_path = shared / request_name
        return_file = shared / f"dell-first-{token}.manifest.json"
        bundle_path = shared / f"dell-first-{token}.bundle"
        # A fresh token is used for every observation, so leftover artifacts
        # from an interrupted earlier attempt can never collide silently.
        for leftover in (request_path, return_file, bundle_path,
                         shared / f"dell-first-{token}.manifest.json"):
            if os.path.lexists(str(leftover)):
                _fail("mirror-pr-signed-route-unavailable",
                      "A fresh signed-request artifact name already exists",
                      exit_code=EXIT_BLOCKED, name=leftover.name)
        request_argv = [
            sys.executable, str(DELL / "dell_request.py"), "first",
            "--shared", str(shared), "--token", token,
            "--lenovo-skill-dir", str(route["lenovo_checkout"]),
            "--lenovo-driver-dir", _lenovo_driver_dir(str(route["lenovo_checkout"])),
            "--python", str(route["lenovo_python"]),
            "--remote-url", remote,
            "--ref-full", f"refs/heads/{branch}",
            "--request-name", request_name,
            "--command-file", str(command_file),
            "--repo", str(repo),
        ]
        if tip_only:
            request_argv.append("--tip-only")
        code, out, err = _run(runner, request_argv, "dell_request first")
        facts = last_json_object(out)
        if code != 0 or not isinstance(facts, dict):
            _fail("mirror-pr-signed-route-refused",
                  "Signed first-export request was refused",
                  exit_code=EXIT_BLOCKED, detail=(err or out).strip()[:200])
        if (facts.get("schema") != "dell-lan-request/1"
                or facts.get("kind") != FIRST_REQUEST_SCHEMA
                or not _same_path(facts.get("requestPath"), request_path)
                or not _same_path(facts.get("commandFile"), command_file)
                or not _same_path(facts.get("returnFile"), return_file)
                or not _DIGEST.fullmatch(str(facts.get("requestSha256") or ""))):
            _fail("mirror-pr-signed-route-refused",
                  "Signed first-export request facts are malformed",
                  exit_code=EXIT_BLOCKED)
        try:
            request_text = Path(facts["requestPath"]).read_bytes()
        except OSError:
            _fail("mirror-pr-signed-route-refused",
                  "Signed first-export request file is unreadable",
                  exit_code=EXIT_BLOCKED)
        if hashlib.sha256(request_text).hexdigest() != facts["requestSha256"]:
            _fail("mirror-pr-signed-route-refused",
                  "Signed first-export request digest changed on disk",
                  exit_code=EXIT_BLOCKED)
        submit_argv = [
            sys.executable, str(BRIDGE), "submit",
            "--queue", str(queue),
            "--key-file", str(route["key_file"]),
            "--key-format", str(route.get("key_format") or "raw"),
            "--command-file", facts["commandFile"],
            "--cwd", str(route["lenovo_checkout"]),
            "--timeout", "300", "--max-output", "65536",
            "--return-file", facts["returnFile"],
        ]
        code, out, err = _run(runner, submit_argv, "lan_bridge submit")
        matches = _JOBID.findall(out)
        if code != 0:
            _fail("mirror-pr-signed-route-refused",
                  "Signed branch observation could not be submitted",
                  exit_code=EXIT_UNKNOWN if matches else EXIT_BLOCKED,
                  detail=(err or out).strip()[:200])
        if len(matches) != 1 or not _JOB.match(matches[0]):
            _fail("mirror-pr-signed-route-refused",
                  "Signed bridge submit returned no single job id",
                  exit_code=EXIT_UNKNOWN, detail=(out or err).strip()[:200])
        job_id = matches[0]

        pins = trust_pins(config)
        repo_out = workspace / "source-repo"
        receipt_path = workspace / "first-import-receipt.json"
        import_argv = [
            sys.executable, str(DELL / "dell_first_import.py"),
            "--queue", str(queue),
            "--key-file", str(route["key_file"]),
            "--key-format", str(route.get("key_format") or "raw"),
            "--job-id", job_id, "--shared", str(shared),
            "--repo", str(repo), "--repo-out", str(repo_out),
            "--remote-url", remote, "--branch", branch,
            "--expected-project", project,
            "--provenance", str((config.get("first_import") or {}).get(
                "provenance", "live")),
            "--receipt", str(receipt_path),
        ]
        if tip_only:
            import_argv.append("--tip-only")
        for pin in PINS:
            import_argv += ["--" + pin.replace("_", "-"), pins[pin]]
        with _transient_init_branch(branch):
            code, out, err = _run(runner, import_argv, "dell_first_import")
        receipt = _read_receipt(receipt_path, out)
        if (receipt.get("verdict") == "rejected"
                and receipt.get("reason") == "base-job-failed"):
            if _absence_proven(runner, route, job_id, branch=branch,
                                remote=remote):
                yield None
                return
            raise AssertionError("unreachable")
        if code != 0:
            _fail("mirror-pr-signed-route-refused",
                  "First-import driver refused the signed branch copy",
                  exit_code=EXIT_UNKNOWN if code == 3 else EXIT_BLOCKED,
                  driver_exit=code, verdict=receipt.get("verdict"),
                  reason=receipt.get("reason"))
        tip = _validate_imported(receipt, job_id=job_id, remote=remote,
                                 branch=branch, project=project,
                                 repo_out=repo_out, tip_only=tip_only)
        yield SignedImport(branch=branch, tip=tip, repo=repo_out,
                           receipt=receipt, job_id=job_id)
    finally:
        _cleanup(workspace)


__all__ = ["PINS", "SignedImport", "signed_import_branch", "trust_pins"]
