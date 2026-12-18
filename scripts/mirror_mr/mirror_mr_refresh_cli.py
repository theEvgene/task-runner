"""Subcommands ``mirror-mr refresh`` and ``mirror-mr discussions``.

Both commands submit one signed refresh-export job on Lenovo, then call
``dell_mirror_refresh.py`` on Dell.  An unknown outcome (exit 3) keeps the
same job id; the identical rerun resumes it.  A completed or definitively
refused run clears the slot so the next invocation observes the MR anew.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
from pathlib import Path

from mirror_mr_common import (DETAIL_MAX, TOKEN_RE, Stop, is_absolute_lenovo_path,
                              load_mapping, parse_mr_url)
from mirror_mr_utf8 import json_text, run_utf8, utf8_env
from dell_lan_common import canonical_identity, containment, inside
from dell_lan_paths import _UnprovablePath

CLI_SCHEMA = "mirror-mr-refresh-cli/1"
DETAIL = DETAIL_MAX


def _common(parser):
    parser.add_argument("--mr-url", default=None)
    parser.add_argument("--mapping-file", required=True)
    parser.add_argument("--shared", required=True)
    parser.add_argument("--mirror-dir", required=True)
    parser.add_argument("--queue", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--key-format", default="raw", choices=("raw", "base64"))
    parser.add_argument("--lenovo-checkout", required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--lenovo-driver-dir", default=None)
    parser.add_argument("--state", required=True)
    parser.add_argument("--receipt", required=True)
    parser.add_argument("--discussion-map", default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument("--fetch-timeout", type=float, default=60.0)
    parser.add_argument("--poll", type=float, default=5.0)
    parser.add_argument("--submit-timeout", default="600")
    parser.add_argument("--max-output", default="65536")
    parser.add_argument("--provenance", default="fixture",
                        choices=("fixture", "live"))
    parser.add_argument("--bridge-dir", default=None)
    parser.add_argument("--github-dir", default=None)
    return parser


def parse_refresh(argv=None, *, prog: str = "mirror-mr refresh",
                  discussions_only: bool = False):
    parser = argparse.ArgumentParser(prog=prog)
    parser.add_argument("--mr", default=None,
                        help="GitLab MR IID (resolved through --mr-url or mapping)")
    parser.add_argument("--host", default=None,
                        help="GitLab host when resolving --mr without state")
    parser.add_argument("--project", default=None,
                        help="GitLab project path when resolving --mr")
    if discussions_only:
        parser.add_argument("--mode", default="open-only",
                            choices=("open-only", "review"))
    else:
        parser.add_argument("--discussions", default="open",
                            choices=("open", "review", "none"))
    _common(parser)
    return parser.parse_args(argv)


def resolve_url(args, state_path: Path) -> str:
    iid = None
    if args.mr is not None:
        if not re.fullmatch(r"[1-9][0-9]*", str(args.mr)):
            raise Stop("usage", code=2, detail="--mr must be a positive integer")
        iid = int(args.mr)
    if args.mr_url:
        meta = parse_mr_url(args.mr_url)
        if iid is not None and meta["iid"] != iid:
            raise Stop("usage", code=2,
                       detail="--mr disagrees with --mr-url")
        if args.host is not None or args.project is not None:
            if not args.host or not args.project:
                raise Stop("usage", code=2, detail=(
                    "--host and --project must be passed together"))
            if meta["host"] != args.host.lower().rstrip(".") \
                    or meta["project"].lower() != args.project.lower():
                raise Stop("usage", code=2,
                           detail="--host/--project disagree with --mr-url")
        return meta["url"]
    if iid is None:
        raise Stop("usage", code=2, detail="pass --mr <iid> or --mr-url <url>")
    if args.host is not None or args.project is not None:
        if not args.host or not args.project:
            raise Stop("usage", code=2, detail=(
                "--host and --project must be passed together"))
        return parse_mr_url(
            f"https://{args.host}/{args.project}/-/merge_requests/{iid}")["url"]
    if state_path.is_file():
        try:
            saved = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        saved_url = saved.get("mrUrl") if isinstance(saved, dict) else None
        if saved_url:
            meta = parse_mr_url(saved_url)
            if meta["iid"] == iid:
                return meta["url"]
    mapping = load_mapping(Path(args.mapping_file))
    keys = list(mapping["mirrors"])
    if len(keys) == 1:
        host, project = keys[0].split("/", 1)
    else:
        raise Stop("usage", code=2, detail=(
            "several mirrors are configured; pass --mr-url or --host/--project"))
    return parse_mr_url(
        f"https://{host}/{project}/-/merge_requests/{iid}")["url"]


def load_cli_state(path: Path, mr_url: str, request_discussions: str) -> dict:
    if not path.is_file():
        return {"schema": CLI_SCHEMA, "mrUrl": mr_url, "jobId": None,
                "token": None, "discussions": request_discussions}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Stop("state-malformed", detail=str(error)[:DETAIL])
    if not isinstance(data, dict) or data.get("schema") != CLI_SCHEMA:
        raise Stop("state-malformed", detail=f"expected {CLI_SCHEMA}")
    if data.get("mrUrl") != mr_url:
        raise Stop("state-mismatch", detail="state names another MR")
    if (data.get("jobId") and data.get("discussions")
            and data["discussions"] != request_discussions):
        raise Stop("state-mismatch", detail="state names another discussion mode")
    data["discussions"] = request_discussions
    return data


def save_cli_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json_text(state) + "\n").encode("utf-8"))


def submit_job(args, mr_url: str, request_discussions: str, token: str,
               state_path: Path, env: dict) -> str:
    here = Path(__file__).resolve().parent
    request_name = f"mirror-request-{token}.json"
    command_file = state_path.parent / f"mirror-refresh-command-{token}.txt"
    req_cmd = [sys.executable, str(here / "dell_mirror_request.py"),
               "--mr-url", mr_url, "--mapping-file", args.mapping_file,
               "--token", token, "--shared", args.shared,
               "--lenovo-checkout", args.lenovo_checkout,
               "--python", args.python, "--mode", "refresh",
               "--discussions", request_discussions,
               "--request-name", request_name,
               "--command-file", str(command_file),
               "--lenovo-driver-dir",
               args.lenovo_driver_dir or str(here)]
    proc = run_utf8(req_cmd, env=env)
    if proc.returncode != 0:
        raise Stop("request-refused", code=proc.returncode,
                   detail=(proc.stderr or proc.stdout).strip()[:DETAIL])
    try:
        facts = json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise Stop("request-unreadable", detail=str(error)[:DETAIL])
    bridge = Path(args.bridge_dir) if args.bridge_dir \
        else here.parent / "lan_bridge"
    submit = [sys.executable, str(bridge / "lan_bridge.py"), "submit",
              "--queue", args.queue, "--key-file", args.key_file,
              "--key-format", args.key_format,
              "--command-file", str(command_file),
              "--cwd", args.lenovo_checkout,
              "--expected-cwd", str(facts.get("expectedCwd")
                                    or args.lenovo_checkout),
              "--timeout", args.submit_timeout,
              "--max-output", args.max_output,
              "--return-file", str(facts["returnFile"])]
    proc2 = run_utf8(submit, env=env)
    if proc2.returncode != 0:
        raise Stop("submit-refused", code=proc2.returncode,
                   detail=(proc2.stderr or proc2.stdout).strip()[:DETAIL])
    job_id = ""
    for chunk in proc2.stdout.replace("=", " ").split():
        if re.fullmatch(r"[0-9a-f]{32}", chunk or ""):
            job_id = chunk
    if "JOBID=" in proc2.stdout:
        job_id = proc2.stdout.split("JOBID=", 1)[1].strip().split()[0][:32]
    if not re.fullmatch(r"[0-9a-f]{32}", job_id or ""):
        raise Stop("submit-unreadable",
                   detail=f"no JOBID in submit output: {proc2.stdout[:DETAIL]}")
    return job_id


def _inside_mirror(path: Path, mirror: Path) -> bool:
    try:
        if inside(path, mirror):
            return True
        return containment(path, mirror) is not False
    except (OSError, RuntimeError, ValueError):
        return True


def _require_distinct(entries: list[tuple[str, Path]]) -> None:
    seen: dict[str, str] = {}
    for label, path in entries:
        try:
            identity = canonical_identity(path)
        except (OSError, RuntimeError, ValueError, _UnprovablePath) as error:
            raise Stop("usage", code=2, detail=(
                f"{label} cannot be resolved: {error}")[:DETAIL])
        if identity in seen:
            raise Stop("usage", code=2, detail=(
                f"{label} must name a distinct file from {seen[identity]}"))
        seen[identity] = label


def run_refresh(args, *, discussions_only: bool = False) -> int:
    import os
    env = utf8_env(dict(os.environ))
    try:
        state_path = Path(args.state)
        receipt_path = Path(args.receipt)
        mirror = Path(args.mirror_dir)
        if not all(path.is_absolute()
                   for path in (state_path, receipt_path, mirror)):
            raise Stop("usage", code=2,
                       detail="--state/--receipt/--mirror-dir must be absolute")
        map_path = Path(args.discussion_map) if args.discussion_map \
            else state_path.parent / f"{state_path.stem}.discussions.json"
        if not map_path.is_absolute():
            raise Stop("usage", code=2,
                       detail="--discussion-map must be absolute and outside the mirror")
        for label, path in (("--state", state_path), ("--receipt", receipt_path),
                            ("--discussion-map", map_path)):
            if _inside_mirror(path, mirror):
                raise Stop("usage", code=2, detail=(
                    f"{label} must stay outside the mirror"))
        _require_distinct([("--state", state_path),
                           ("--receipt", receipt_path),
                           ("--discussion-map", map_path)])
        for label, value in (("--lenovo-checkout", args.lenovo_checkout),
                             ("--python", args.python)):
            if not value or not is_absolute_lenovo_path(value):
                raise Stop("usage", code=2,
                           detail=f"{label} must be absolute on its host")
        if args.token and not TOKEN_RE.match(args.token.lower()):
            raise Stop("usage", code=2,
                       detail="--token must be 16 lowercase hex")
        mr_url = resolve_url(args, state_path)
        if discussions_only:
            request_discussions = "review" if args.mode == "review" else "open"
        else:
            request_discussions = args.discussions
        cli = load_cli_state(state_path, mr_url, request_discussions)
        if not cli.get("jobId"):
            token = str(args.token or cli.get("token")
                        or secrets.token_hex(8)).lower()
            if not TOKEN_RE.match(token):
                raise Stop("usage", code=2,
                           detail="--token must be 16 lowercase hex")
            _require_distinct([
                ("--state", state_path),
                ("--receipt", receipt_path),
                ("--discussion-map", map_path),
                ("derived command file",
                 state_path.parent / f"mirror-refresh-command-{token}.txt"),
                ("derived request file",
                 Path(args.shared) / f"mirror-request-{token}.json"),
            ])
            cli["token"] = token
            job_id = submit_job(args, mr_url, request_discussions, token,
                                state_path, env)
            cli["jobId"] = job_id
            save_cli_state(state_path, cli)
        job_id = str(cli["jobId"])
        here = Path(__file__).resolve().parent
        import_state = state_path.parent / (
            f"{state_path.stem}.import-{job_id}.json")
        _require_distinct([
            ("--state", state_path),
            ("--receipt", receipt_path),
            ("--discussion-map", map_path),
            ("derived import state", import_state),
        ])
        imp_cmd = [sys.executable, str(here / "dell_mirror_refresh.py"),
                   "--queue", args.queue, "--key-file", args.key_file,
                   "--key-format", args.key_format, "--job-id", job_id,
                   "--shared", args.shared, "--mirror-dir", args.mirror_dir,
                   "--mapping-file", args.mapping_file, "--mr-url", mr_url,
                   "--discussions", request_discussions,
                   "--state", str(import_state), "--receipt", args.receipt,
                   "--discussion-map", str(map_path),
                   "--fetch-timeout", str(args.fetch_timeout),
                   "--poll", str(args.poll),
                   "--provenance", args.provenance]
        if args.bridge_dir:
            imp_cmd += ["--bridge-dir", args.bridge_dir]
        if args.github_dir:
            imp_cmd += ["--github-dir", args.github_dir]
        proc = run_utf8(imp_cmd, env=env)
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        if proc.returncode != 3:
            cli["jobId"] = None
            cli["token"] = None
            save_cli_state(state_path, cli)
        return proc.returncode
    except Stop as stop:
        print(f"mirror-mr refresh {stop.reason}: {stop.detail}"[:DETAIL],
              file=sys.stderr)
        return stop.code


def run_discussions(args) -> int:
    return run_refresh(args, discussions_only=True)


__all__ = ["parse_refresh", "resolve_url", "run_refresh", "run_discussions"]
