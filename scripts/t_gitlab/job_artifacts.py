"""SHA-bound Playwright artifact export using the authorized Lenovo GitLab client."""
from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote

from . import SCHEMA_VERSION
from .artifact_archive import MAX_ARCHIVE, MAX_PAIRS, MAX_TOTAL, checked_zip, digest, png_metadata, refuse, safe_path
from .artifact_evidence import matched_rows
from .chunks import default_chunk_dir
from .ci_provenance import prove_job
from .core_ci_wait import latest_pipeline_for_sha, _read_head
from .models import EXIT_INVALID, EXIT_OK, TGitlabError, parse_mr_url, redact_secrets, strip_ansi, validate_job_id, validate_sha

ARTIFACT_SCHEMA = "t-gitlab-job-artifacts/1"
HANDLE = re.compile(r"artifacts-[a-zA-Z0-9_-]{6,80}")
MAX_MANIFEST = 4 * 1024 * 1024


def _current(client, host, project, iid, sha):
    observed = _read_head(client, host, project, iid)
    if observed != sha:
        raise refuse("artifact_head_changed", "Expected MR head is no longer current")
    parent, complete = latest_pipeline_for_sha(client, host, project, iid, sha)
    if parent is None or not complete.get("comprehensive"):
        raise refuse("pipeline_provenance_incomplete", "No fully verified current MR parent pipeline")
    return parent["id"]


def baseline_path(client, host, project, sha, hint, expected_digest, *, verified=None):
    """Only explicit snapshot path + content identity at the reviewed SHA is proof.

    An expected attachment in test-results is not itself a baseline path.
    Absolute CI paths and custom snapshot templates without a proven relative
    path intentionally remain unresolved.
    """
    if not hint:
        return None
    try:
        path = safe_path(hint.replace("\\", "/").removeprefix("./"))
    except TGitlabError:
        return None
    if not path.endswith(".png"):
        return None
    key = (host, project, sha, path)
    if verified is not None and key in verified:
        return path if verified[key] == expected_digest else None
    try:
        data = client.get(host, f"/projects/{project}/repository/files/{quote(path, safe='')}?ref={sha}")
    except TGitlabError:
        return None
    if (isinstance(data, dict) and data.get("file_path") == path
            and data.get("content_sha256") == expected_digest and data.get("ref") == sha):
        if verified is not None:
            verified[key] = expected_digest
        return path
    return None


def _export_root(chunk_dir):
    root = default_chunk_dir(chunk_dir).resolve()
    checkout = Path(__file__).resolve().parents[2]
    # The worker checkout and the caller's repository (if invoked locally
    # from one) must not be used for image output.
    cwd = Path.cwd().resolve()
    roots = [checkout, *(p for p in (cwd, *cwd.parents) if (p / ".git").exists())]
    if any(root == repo or repo in root.parents for repo in roots):
        raise refuse("artifact_output_in_checkout", "Artifact output must be outside all checkouts")
    root.mkdir(parents=True, exist_ok=True)
    return root


def export_job_artifacts(client, *, mr_url, expected_sha, job_id, chunk_dir=None):
    ident = parse_mr_url(mr_url)
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
    sha, jid = validate_sha(expected_sha), validate_job_id(job_id)
    parent = _current(client, host, project, iid, sha)
    proof = prove_job(client, host, project, parent, sha, jid)
    raw = client.get_binary(host, f"/projects/{project}/jobs/{jid}/artifacts", max_bytes=MAX_ARCHIVE)
    trace = redact_secrets(strip_ansi(client.get_text(host, f"/projects/{project}/jobs/{jid}/trace")))
    with checked_zip(raw) as archive:
        rows = list(matched_rows(archive, trace))
        if len(rows) > MAX_PAIRS:
            raise refuse("artifact_limit_exceeded", "Too many test attempts")
        root = _export_root(chunk_dir)
        out = Path(tempfile.mkdtemp(prefix="artifacts-", dir=root))
        try:
            pairs, unresolved = [], []
            verified = {}
            total = 0
            for row in rows:
                if row["reason"]:
                    unresolved.append({"test_id": row["test_id"], "attempt": row["attempt"], "reason": row["reason"]})
                    continue
                images = {}
                for role, name in row["paths"].items():
                    data = archive.read(name)
                    metadata = png_metadata(data)
                    total += len(data)
                    if total > MAX_TOTAL:
                        raise refuse("artifact_limit_exceeded", "Export exceeds byte limit")
                    filename = f"{len(pairs) + 1:04d}-{role}.png"
                    (out / filename).write_bytes(data)
                    images[role] = {"file": filename, "archive_path": name, **metadata}
                path = baseline_path(client, host, project, sha, row["snapshot_hint"],
                                     images["expected"]["sha256"], verified=verified)
                pairs.append({"test_id": row["test_id"], "attempt": row["attempt"], "source": row["source"],
                              "images": images, "baseline_path": path,
                              "baseline_mapping": "verified" if path else "unresolved"})
            groups = defaultdict(list)
            for pair in pairs:
                groups[pair["test_id"]].append(pair)
            for group in groups.values():
                for pair in group:
                    pair["retry_actuals"] = ("single" if len(group) == 1 else "identical"
                        if len({p["images"]["actual"]["sha256"] for p in group}) == 1 else "different")
            # Recheck the mutable MR and its current parent after all reads.
            if _current(client, host, project, iid, sha) != parent:
                raise refuse("artifact_pipeline_changed", "Current MR pipeline changed during export")
            if prove_job(client, host, project, parent, sha, jid) != proof:
                raise refuse("job_provenance_unverified", "Job pipeline membership changed during export")
            if _read_head(client, host, project, iid) != sha:
                raise refuse("artifact_head_changed", "MR head changed during export")
            manifest = {"schema": ARTIFACT_SCHEMA, "mr_url": ident["url"], "expected_sha": sha,
                        "observed_sha": sha, **proof, "archive": {"sha256": digest(raw), "size_bytes": len(raw)},
                        "pairs": pairs, "unresolved": unresolved}
            data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            if len(data) > MAX_MANIFEST:
                raise refuse("artifact_limit_exceeded", "Manifest exceeds byte limit")
            (out / "manifest.json").write_bytes(data)
        except BaseException:
            shutil.rmtree(out)
            raise
    return {"schema": SCHEMA_VERSION, "ok": True, "command": "job-artifacts",
            "mr_url": ident["url"], "expected_sha": sha, "observed_sha": sha, "gitlab_job_id": jid,
            **{key: proof[key] for key in ("parent_pipeline_id", "pipeline_id", "child_pipeline_id")},
            "archive": manifest["archive"], "pair_count": len(pairs),
            "unresolved_count": len(unresolved) + sum(p["baseline_path"] is None for p in pairs),
            "manifest": {"handle": out.name, "sha256": digest(data), "size_bytes": len(data),
                         "path": str(out / "manifest.json")},
            "next_actions": []}, EXIT_OK


def _shared_chunks(cfg):
    return Path(cfg["shared_dell_dir"]) / "t-gitlab-chunks"


def require_shared_dirs(params, cfg):
    """Fail closed before artifact transport without configured shared directories."""
    if not params.get("plan") and not (cfg.get("shared_dell_dir") and cfg.get("shared_lenovo_dir")):
        raise TGitlabError("shared_dir_required", "Binary artifact export requires the configured shared LAN directory",
                           exit_code=EXIT_INVALID)


def replay_completed(result, params, cfg):
    result = verify_shared_manifest(result, params, _shared_chunks(cfg))
    result["historical_receipt"] = True
    return result


def verify_fetched(receipt, params, cfg, exit_code):
    if exit_code != EXIT_OK:
        return receipt, exit_code
    try:
        return verify_shared_manifest(receipt, params, _shared_chunks(cfg)), exit_code
    except TGitlabError as exc:
        return {"command": "job-artifacts", **exc.to_dict()}, exc.exit_code


def verify_shared_manifest(receipt, params, root):
    """The signed receipt binds the manifest; the manifest binds every PNG byte."""
    manifest = receipt.get("manifest") or {}
    handle = manifest.get("handle")
    if (receipt.get("command") != "job-artifacts" or receipt.get("mr_url") != params["url"]
            or receipt.get("expected_sha") != params["expected_sha"]
            or receipt.get("observed_sha") != params["expected_sha"]
            or receipt.get("gitlab_job_id") != params["job_id"]
            or not isinstance(handle, str) or not HANDLE.fullmatch(handle)):
        raise refuse("artifact_receipt_unverified", "Signed artifact receipt identity is unverified")
    root = Path(root).resolve()
    directory = root / handle
    path = directory / "manifest.json"
    try:
        if directory.is_symlink() or path.is_symlink() or path.stat().st_size > MAX_MANIFEST:
            raise ValueError("unsafe manifest")
        data = path.read_bytes()
        if len(data) != manifest.get("size_bytes") or digest(data) != manifest.get("sha256"):
            raise ValueError("manifest digest")
        body = json.loads(data)
        if (body.get("schema") != ARTIFACT_SCHEMA or body.get("mr_url") != params["url"]
                or body.get("expected_sha") != params["expected_sha"] or body.get("observed_sha") != params["expected_sha"]
                or body.get("job_id") != params["job_id"] or body.get("archive") != receipt.get("archive")
                or any(body.get(k) != receipt.get(k) for k in ("parent_pipeline_id", "pipeline_id", "child_pipeline_id"))
                or len(body["pairs"]) != receipt["pair_count"] or len(body["pairs"]) > MAX_PAIRS):
            raise ValueError("manifest identity")
        total = 0
        for pair in body["pairs"]:
            for role in ("actual", "expected", "diff"):
                info = pair["images"][role]
                filename = info["file"]
                if not re.fullmatch(r"\d{4}-(actual|expected|diff)\.png", filename) or not filename.endswith(f"-{role}.png"):
                    raise ValueError("unsafe image name")
                png = directory / filename
                if png.is_symlink() or png.stat().st_size != info["size_bytes"] or not 0 < info["size_bytes"] <= MAX_ARCHIVE:
                    raise ValueError("unsafe image size")
                total += info["size_bytes"]
                if total > MAX_TOTAL:
                    raise ValueError("image limit")
                meta = png_metadata(png.read_bytes())
                if any(meta[k] != info.get(k) for k in meta):
                    raise ValueError("image digest")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, TGitlabError) as exc:
        raise refuse("artifact_transfer_unverified", "Shared manifest or PNG bytes do not match signed receipt") from exc
    return {**receipt, "manifest": {**manifest, "path": str(path)}}
