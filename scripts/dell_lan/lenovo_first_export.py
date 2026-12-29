#!/usr/bin/env python3
"""Lenovo side: export the first verified copy of an explicit remote branch.

Runs as the single command of a signed LAN job. It reads a request file from
the shared LAN path, re-hashes it against the SHA-256 that travelled inside the
MAC-bound job payload, observes the actual remote tip into an isolated temp
bare repo (no Lenovo checkout is read or written), writes
``<shared>/dell-first-<token>.bundle`` plus its ``git-bundle-manifest/1``
manifest, and prints the observed facts as one JSON line. The manifest is also
declared as a return file, so a small MAC-bound artefact comes back in-band
while the bundle itself stays on the share.

Nothing here publishes, pushes, edits GitLab, or writes into any checkout.
Git credentials stay in the Lenovo user context and never enter the result.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from dell_lan_common import (
    DETAIL_MAX, FIRST_EXPORT_SCHEMA, FIRST_IMPORT_DRIVER_VERSION,
    FIRST_REQUEST_SCHEMA, Stop, git, git_ok,
    load_json, manifest_digest, now_iso, remote_has_credentials,
    request_file_token, safe_name, sha256_bytes, sha256_file_and_size, sha256_file,
)

TOKEN_RE = re.compile(r"^[0-9a-f]{16}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def parse(argv=None):
    parser = argparse.ArgumentParser(prog="lenovo_first_export.py", description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--request-sha256", required=True)
    return parser.parse_args(argv)


def validated(request_path: Path, expected_digest: str) -> dict:
    raw = request_path.read_bytes()
    actual = sha256_bytes(raw)
    if actual != (expected_digest or "").lower():
        raise Stop("request-digest-mismatch", detail=f"{actual} != {expected_digest}")
    request = load_json(request_path, "request-malformed")
    if request.get("schema") != FIRST_REQUEST_SCHEMA:
        raise Stop("request-malformed", detail=f"expected {FIRST_REQUEST_SCHEMA}")
    token = str(request.get("token") or "")
    if not TOKEN_RE.match(token):
        raise Stop("request-malformed", detail="token must be 16 lowercase hex")
    if request_file_token(request_path.name) != token:
        raise Stop("request-malformed", detail="request file name token must equal the internal token")
    remote = str(request.get("remoteUrl") or "")
    if not remote.strip() or any(char in remote for char in ("\n", "\r", "\0")):
        raise Stop("request-malformed", detail="remoteUrl must be one non-empty line")
    if remote.strip().startswith("-"):
        raise Stop("request-malformed", detail="remoteUrl must not start with '-'")
    if remote_has_credentials(remote):
        raise Stop("request-malformed", detail="remoteUrl must not carry userinfo credentials")
    for name in ("bundleName", "manifestName"):
        if not safe_name(str(request.get(name) or "")):
            raise Stop("request-malformed", detail=f"{name} must be one contained file name")
    if (request.get("bundleName") != f"dell-first-{token}.bundle"
            or request.get("manifestName") != f"dell-first-{token}.manifest.json"):
        raise Stop("request-malformed", detail="artifacts do not match the token")
    ref_full = str(request.get("refFull") or "")
    branch = ref_full[len("refs/heads/"):] if ref_full.startswith("refs/heads/") else ""
    if not branch or not BRANCH_RE.match(branch) or branch.startswith("-") or ".." in branch:
        raise Stop("request-malformed", detail="refFull must be refs/heads/<branch>")
    shared = Path(str(request.get("shared") or ""))
    if not shared.is_dir():
        raise Stop("shared-unavailable", detail=str(shared)[:DETAIL_MAX])
    return request


def observe_remote_tip(remote: str, ref_full: str, token: str, *, shallow: bool = False) -> tuple[str, Path]:
    """Fetch the actual remote ref into an isolated temp bare repo.

    Returns the verified tip SHA plus the temp repo dir. The caller owns the
    dir and removes it. Any drift between ls-remote and fetch fails closed.
    """

    proc_remote = git_ok(Path.cwd(), "ls-remote", "--", remote, ref_full)
    ok_lines = proc_remote[1] if proc_remote[0] else ""
    if not proc_remote[0]:
        raise Stop("remote-unavailable", detail=ok_lines[:DETAIL_MAX] or "ls-remote failed")
    lines = [line.strip() for line in ok_lines.splitlines() if line.strip()]
    if not lines:
        raise Stop("ref-absent", detail="ls-remote reported no ref")
    if len(lines) > 1:
        raise Stop("remote-unavailable", detail="ambiguous ref")
    tip, _, got_ref = lines[0].partition("\t")
    if not got_ref:
        tip, _, got_ref = lines[0].partition(" ")
    tip = tip.strip().lower()
    if got_ref.strip() != ref_full or len(tip) != 40 or any(c not in "0123456789abcdef" for c in tip):
        raise Stop("remote-unavailable", detail="no factual tip")
    workdir = Path(tempfile.mkdtemp(prefix="dell-first-fetch-"))
    try:
        git(workdir, "init", "--bare", "-q")
        ok, output = git_ok(workdir, "fetch", "--no-write-fetch-head", "--quiet",
                            *(["--depth=1", "--no-tags"] if shallow else []),
                            "--", remote, f"{ref_full}:refs/dell-first/{token}")
        if not ok:
            raise Stop("remote-unavailable", detail=output[:DETAIL_MAX] or "fetch failed")
        fetched = git(workdir, "rev-parse", "--verify", f"refs/dell-first/{token}^{{commit}}").lower()
        if fetched != tip:
            raise Stop("bundle-tip-mismatch", detail="fetch drifted from ls-remote")
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return tip, workdir


def _commit_new(temp: Path, final: Path) -> None:
    """Publish ``temp`` at ``final`` only if ``final`` does not exist.

    A concurrent writer that wins the token-bound name loses nothing: this
    run refuses with ``artifact-exists`` instead of overwriting a foreign
    file. The link form is atomic; the exclusive-open fallback covers
    filesystems without hard links.
    """

    try:
        os.link(temp, final)
    except FileExistsError:
        raise Stop("artifact-exists", detail=f"refusing to replace {final.name}")
    except OSError:
        try:
            handle = os.open(final, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError:
            raise Stop("artifact-exists", detail=f"refusing to replace {final.name}")
        os.close(handle)
        try:
            os.replace(temp, final)
        except OSError:
            try:
                final.unlink()
            except OSError:
                pass
            raise
    else:
        try:
            temp.unlink()
        except OSError:
            pass


def _driver_sha256() -> str:
    try:
        return sha256_file(Path(__file__))
    except OSError:
        return ""


def _common_sha256() -> str:
    """SHA-256 of the actually imported ``dell_lan_common`` dependency set.

    The Lenovo seal covers both the driver and the shared dependency it
    actually executed with, so a tampered ``dell_lan_common.py`` file set on
    Lenovo (for example one that neuters hashing) cannot borrow the driver's
    identity. The digest covers the same file set as the Dell-side pin
    (``dell_lan_common.py``, ``dell_lan_paths.py``, ``dell_lan_queue.py``).
    An unreadable dependency seals as ``""`` and fails closed
    on the Dell side.
    """

    try:
        import dell_lan_common as common_mod
        return common_mod.common_file_digest()
    except (OSError, ValueError):
        return ""


def export(request: dict) -> dict:
    shared = Path(request["shared"])
    remote = request["remoteUrl"]
    ref_full = request["refFull"]
    branch = ref_full[len("refs/heads/"):]
    bundle = shared / request["bundleName"]
    manifest_path = shared / request["manifestName"]
    for path in (bundle, manifest_path):
        if os.path.lexists(str(path)):
            raise Stop("artifact-exists", detail=f"refusing to replace {path.name}")
    tip_only = request.get("tipOnly") is True
    tip, workdir = observe_remote_tip(remote, ref_full, request["token"], shallow=tip_only)
    owned: list[Path] = []
    temp_bundle = temp_manifest = None
    try:
        handle, temp_name = tempfile.mkstemp(prefix=".dell-first-bundle.",
                                            suffix=".tmp", dir=str(shared))
        os.close(handle)
        temp_bundle = Path(temp_name)
        try:
            if tip_only:
                temp_bundle.write_bytes(f"{tip}\t{ref_full}\n".encode("ascii"))
            else:
                git(workdir, "update-ref", f"refs/heads/{branch}", tip)
                git(workdir, "bundle", "create", str(temp_bundle), ref_full)
                ok, listed = git_ok(workdir, "bundle", "list-heads", str(temp_bundle))
                if not ok:
                    raise Stop("bundle-unreadable", detail=listed[:DETAIL_MAX])
                heads = [line.split()[0].lower() for line in listed.splitlines() if line.strip()]
                if tip not in heads:
                    raise Stop("bundle-tip-mismatch", detail=", ".join(heads)[:DETAIL_MAX])
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        _commit_new(temp_bundle, bundle)
        owned.append(bundle)
        temp_bundle = None
        digest, size = sha256_file_and_size(bundle)
        files = [{"path": bundle.name, "sha256": digest, "bytes": size}]
        manifest = {
            "version": "git-tip-manifest/1" if tip_only else "git-bundle-manifest/1",
            "revs": ref_full,
            "bundle": bundle.name,
            "files": files,
            "manifestDigest": manifest_digest(files),
        }
        handle, temp_name = tempfile.mkstemp(prefix=".dell-first-manifest.",
                                            suffix=".tmp", dir=str(shared))
        os.close(handle)
        temp_manifest = Path(temp_name)
        temp_manifest.write_bytes(
            (json.dumps(manifest, ensure_ascii=False, separators=(",", ":")) + "\n")
            .encode("utf-8"))
        try:
            _commit_new(temp_manifest, manifest_path)
        except Stop:
            for path in reversed(owned):
                try:
                    path.unlink()
                except OSError:
                    pass
            owned.clear()
            raise
        temp_manifest = None
    finally:
        for temp in (temp_bundle, temp_manifest):
            if temp is not None:
                try:
                    temp.unlink()
                except OSError:
                    pass
    return {
        "schema": FIRST_EXPORT_SCHEMA,
        "driverVersion": FIRST_IMPORT_DRIVER_VERSION,
        "driverSha256": _driver_sha256(),
        "driverCommonSha256": _common_sha256(),
        "token": request["token"],
        "remoteUrl": remote,
        "refFull": ref_full,
        "tipSha": tip,
        **({"tipOnly": True} if tip_only else {}),
        "bundleName": bundle.name,
        "manifestName": manifest_path.name,
        "sha256": digest,
        "bytes": size,
        "manifestDigest": manifest["manifestDigest"],
        "exportedAt": now_iso(),
    }


def main(argv=None) -> int:
    args = parse(argv)
    request = None

    def refused(reason: str, detail: str) -> dict:
        payload = {"schema": FIRST_EXPORT_SCHEMA, "outcome": "refused",
                   "reason": reason, "detail": detail}
        if isinstance(request, dict):
            payload["refFull"] = request.get("refFull")
            payload["remoteUrl"] = request.get("remoteUrl")
        return payload

    try:
        request = validated(Path(args.request), args.request_sha256)
        result = export(request)
    except Stop as stop:
        print(json.dumps(refused(stop.reason, stop.detail),
                         ensure_ascii=False, separators=(",", ":")))
        print(f"first export refused: {stop.reason}", file=sys.stderr)
        return stop.code
    except OSError as error:
        print(json.dumps(refused("io-error", str(error)[:DETAIL_MAX]),
                         ensure_ascii=False, separators=(",", ":")))
        return 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
