"""GitLab REST client routed exclusively through Lenovo `dp glab api`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time  # operation-timings: monotonic stage timing
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from .models import (
    EXIT_BLOCKED,
    EXIT_CONFLICT,
    EXIT_INVALID,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    redact_secrets,
)

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_PER_PAGE = 100
DEFAULT_MAX_PAGES = 50
_PROXY_VARS = ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "http_proxy", "https_proxy")
_LOOPBACK_PROXY_RE = re.compile(r"(?<![\d.])127\.0\.0\.1:(\d+)(?!\d)")
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+([45][0-9]{2})\b|status(?:=|\s+)([45][0-9]{2})\b", re.I)

RunnerFn = Callable[..., subprocess.CompletedProcess]


def _record_timing(action_type: str, resource_key: str, started: float, outcome: str) -> None:
    try:
        from operation_timings import record_event
    except Exception:
        try:
            from ..operation_timings import record_event
        except Exception:
            return
    try:
        record_event(
            action_type=action_type,
            stage="external_request",
            tool="t-gitlab",
            host="lenovo",
            started_at=time.time() - (time.monotonic() - started),
            duration_ms=(time.monotonic() - started) * 1000,
            outcome=outcome,
            resource_key=resource_key or "dp-glab-api",
        )
    except Exception:
        pass


def _extract_http_status(text: str) -> int | None:
    match = _HTTP_STATUS_RE.search(text or "")
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    return int(raw) if raw else None


def _is_proxy_refusal(text: str) -> bool:
    lowered = (text or "").lower()
    if "proxyconnect" in lowered:
        return True
    match = _LOOPBACK_PROXY_RE.search(text or "")
    return bool(match and match.group(1) == "9" and ("refused" in lowered or "dial" in lowered))


def _read_pipe(fd: int, remaining: float) -> bytes | None:
    """Return one chunk, empty bytes for EOF, or None to recheck the deadline."""
    size = 64 * 1024
    if os.name == "nt":
        # Windows select only handles sockets. We are the pipe's sole reader.
        import _winapi
        import msvcrt

        try:
            available, _ = _winapi.PeekNamedPipe(msvcrt.get_osfhandle(fd), 0)
        except BrokenPipeError:
            return b""
        if not available:
            time.sleep(min(remaining, 0.001))
            return None
        size = min(size, available)
    else:
        import select

        if not select.select([fd], [], [], remaining)[0]:
            return None
    return os.read(fd, size)


def _run_binary(argv, *, env, timeout, max_bytes):
    # A descendant can inherit stdout and outlive dp. Bound both EOF and exit
    # by one deadline, without a blocking reader to join during cleanup.
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env, bufsize=0) as proc:
        deadline = time.monotonic() + timeout
        data = BytesIO()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                chunk = _read_pipe(proc.stdout.fileno(), remaining)
                if chunk is None:
                    continue
                if not chunk:
                    break
                # Drain excess so a failing dp still reports download_failed.
                if not data.closed:
                    if data.tell() + len(chunk) > max_bytes:
                        data.close()
                    else:
                        data.write(chunk)
            proc.wait(timeout=max(0, deadline - time.monotonic()))
            return subprocess.CompletedProcess(argv, proc.returncode, None if data.closed else data.getvalue())
        except BaseException:
            proc.kill()
            proc.wait()
            raise


class GitLabClient:
    """Wrapper over `dp glab api` with explicit pagination and injectable runner."""

    def __init__(self, *, runner: RunnerFn | None = None, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        self._runner = runner
        self.timeout = float(timeout)

    def _run_subprocess(
        self,
        argv: list[str],
        *,
        env_overrides: dict[str, str] | None = None,
        strip_proxies: bool = False,
        binary_limit: int | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess:
        timeout = self.timeout if timeout is None else min(self.timeout, timeout)
        env = dict(os.environ)
        env["DP_NO_WARNINGS"] = "true"
        if strip_proxies:
            for key in _PROXY_VARS:
                env.pop(key, None)
        if env_overrides:
            env.update(env_overrides)
        executable = "dp" if self._runner else shutil.which("dp")
        if executable is None:
            raise TGitlabError(
                "dp_missing",
                "Spirit CLI `dp` is not installed in PATH on this host",
                exit_code=EXIT_BLOCKED,
                hint="Run GitLab operations on Lenovo via the signed LAN bridge",
            )
        binary = binary_limit is not None
        run_fn = self._runner or subprocess.run
        timed_kind = None
        if argv[:3] == ["dp", "glab", "api"] and "--method" in argv:
            method_idx = argv.index("--method")
            method = argv[method_idx + 1] if method_idx + 1 < len(argv) else "GET"
            path = next((a for a in reversed(argv) if a.startswith("/")), "")
            timed_kind = (f"t-gitlab:dp-glab:{method}", path)
        started = time.monotonic()
        try:
            if binary_limit is not None and self._runner is None:
                result = _run_binary([executable, *argv[1:]], env=env, timeout=timeout, max_bytes=binary_limit)
            else:
                result = run_fn(
                    [executable, *argv[1:]],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    **({"text": False} if binary else {"text": True, "encoding": "utf-8", "errors": "replace"}),
                    check=False,
                    timeout=timeout,
                    env=env,
                )
        except subprocess.TimeoutExpired as exc:
            if timed_kind is not None:
                _record_timing(timed_kind[0], timed_kind[1], started, "timeout")
            raise TGitlabError(
                "gitlab_timeout",
                f"dp command timed out after {timeout:g}s",
                exit_code=EXIT_UNKNOWN_MUTATION,
                hint="Run `t-gitlab resume --op-id <op_id>` to verify whether the operation applied",
            ) from exc
        except OSError as exc:
            if timed_kind is not None:
                _record_timing(timed_kind[0], timed_kind[1], started, "error")
            raise TGitlabError("dp_spawn_failed", f"Failed to execute dp: {exc}", exit_code=EXIT_BLOCKED) from exc
        if timed_kind is not None:
            _record_timing(timed_kind[0], timed_kind[1], started,
                           "ok" if result.returncode == 0 else "error")
        return result

    @staticmethod
    def _split_http_response(raw_stdout: str) -> tuple[dict[str, str], str]:
        text = raw_stdout or ""
        headers: dict[str, str] = {}
        while re.match(r"^HTTP/\d(?:\.\d)?\s+\d{3}\b", text):
            if "\r\n\r\n" in text:
                hdr_block, rest = text.split("\r\n\r\n", 1)
            elif "\n\n" in text:
                hdr_block, rest = text.split("\n\n", 1)
            else:
                break
            parsed: dict[str, str] = {}
            for line in hdr_block.splitlines()[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    parsed[k.strip().lower()] = v.strip()
            headers = parsed
            text = rest.lstrip()
        return headers, text

    def _exec(
        self,
        host: str,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        form_fields: list[str] | None = None,
        raw_text: bool = False,
        include_headers: bool = False,
    ) -> Any:
        argv = ["dp", "glab", "api", "--hostname", host, "--method", method.upper()]
        if include_headers and self._runner is None:
            argv.append("--include")
        with ExitStack() as cleanup:
            if body is not None:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as payload:
                    cleanup.callback(Path(payload.name).unlink, missing_ok=True)
                    json.dump(body, payload, ensure_ascii=False)
                argv += ["--header", "Content-Type: application/json", "--input", payload.name]
            for field in form_fields or []:
                argv += ["-F", field]
            argv.append(path)

            proc = self._run_subprocess(argv)
            combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"
            if proc.returncode != 0 and method.upper() == "GET" and _is_proxy_refusal(combined):
                proc = self._run_subprocess(argv, strip_proxies=True)
                combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"

        if proc.returncode != 0:
            clean_err = redact_secrets((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip())
            status = _extract_http_status(clean_err)
            if status in (401, 403):
                raise TGitlabError(
                    "gitlab_auth_forbidden",
                    f"GitLab rejected request ({status}): {clean_err[:300]}",
                    exit_code=EXIT_BLOCKED,
                    hint="Verify Lenovo `dp glab` authentication and project permissions",
                    details={"http_status": status},
                )
            if status == 404:
                raise TGitlabError(
                    "gitlab_not_found",
                    f"GitLab resource not found (404): {clean_err[:300]}",
                    exit_code=EXIT_BLOCKED,
                    details={"http_status": status},
                )
            if status in (409, 422):
                raise TGitlabError(
                    "gitlab_conflict",
                    f"GitLab rejected operation ({status}): {clean_err[:300]}",
                    exit_code=EXIT_CONFLICT,
                    details={"http_status": status},
                )
            if status == 429:
                raise TGitlabError(
                    "gitlab_rate_limited",
                    f"GitLab rate-limited request (429): {clean_err[:300]}",
                    exit_code=EXIT_UNKNOWN_MUTATION,
                    hint="Retry safely via `t-gitlab resume --op-id <op_id>` after cooldown",
                    details={"http_status": status},
                )
            raise TGitlabError(
                "gitlab_api_error",
                f"GitLab API error on {method.upper()} {path}: {clean_err[:300]}",
                exit_code=EXIT_UNKNOWN_MUTATION if method.upper() != "GET" else EXIT_BLOCKED,
                details={"http_status": status},
            )

        if raw_text:
            return proc.stdout or ""
        headers, body_text = self._split_http_response(proc.stdout or "")
        text = body_text.strip()
        if not text:
            return (None, headers) if include_headers else None
        try:
            parsed = json.loads(text)
            return (parsed, headers) if include_headers else parsed
        except json.JSONDecodeError as exc:
            raise TGitlabError(
                "gitlab_invalid_json",
                f"GitLab API returned invalid JSON on {path}: {exc}",
                exit_code=EXIT_UNKNOWN_MUTATION if method.upper() != "GET" else EXIT_BLOCKED,
            ) from exc

    def get(self, host: str, path: str) -> Any:
        return self._exec(host, "GET", path)

    def get_page(self, host: str, path: str) -> tuple[Any, dict[str, str]]:
        if type(self).get_page is GitLabClient.get_page and type(self).get is not GitLabClient.get:
            return self.get(host, path), {}
        return self._exec(host, "GET", path, include_headers=True)

    def get_binary(self, host: str, path: str, *, max_bytes: int) -> bytes:
        """Use the same authenticated dp client without Unicode/newline decoding."""
        argv = ["dp", "glab", "api", "--hostname", host, "--method", "GET", path]
        proc = self._run_subprocess(argv, binary_limit=max_bytes)
        if proc.returncode != 0:
            raise TGitlabError("artifact_download_failed", "GitLab binary artifact download failed",
                               exit_code=EXIT_BLOCKED)
        if not isinstance(proc.stdout, bytes) or len(proc.stdout) > max_bytes:
            raise TGitlabError("artifact_limit_exceeded", "Binary artifact exceeds download limit",
                               exit_code=EXIT_BLOCKED)
        return proc.stdout

    def get_text(self, host: str, path: str) -> str:
        return str(self._exec(host, "GET", path, raw_text=True))

    def post(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
        return self._exec(host, "POST", path, body=body if body is not None else {})

    def put(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
        return self._exec(host, "PUT", path, body=body if body is not None else {})

    def upload_file(self, host: str, project_encoded: str, file_path: Path) -> Any:
        path_str = str(file_path)
        if not Path(file_path).is_file():
            raise TGitlabError("image_not_found", f"Upload file not found: {path_str}", exit_code=EXIT_INVALID)
        return self._exec(host, "POST", f"/projects/{project_encoded}/uploads", form_fields=[f"file=@{path_str}"])

    @staticmethod
    def _has_next_page(headers: dict[str, str]) -> bool | None:
        hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        if "x-next-page" in hdrs:
            nxt = hdrs["x-next-page"].strip()
            return bool(nxt and nxt != "0")
        if "link" in hdrs:
            return bool(re.search(r'rel=["\']?next["\']?', hdrs["link"], re.I))
        return None

    def paginate(
        self,
        host: str,
        path: str,
        *,
        per_page: int = DEFAULT_PER_PAGE,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> dict[str, Any]:
        """Collect all pages explicitly; verify exhaustion or header metadata cleanly."""
        separator = "&" if "?" in path else "?"
        items: list[dict[str, Any]] = []
        seen_signatures: set[str] = set()
        pages_fetched = 0
        reasons: list[str] = []
        had_malformed = False

        def _comp(*, comprehensive: bool, truncated: bool, server_limits_hit: bool) -> dict[str, Any]:
            return {
                "comprehensive": comprehensive,
                "pages_fetched": pages_fetched,
                "per_page": per_page,
                "max_pages": max_pages,
                "truncated": truncated,
                "server_limits_hit": server_limits_hit,
                "reasons": reasons,
            }

        for page in range(1, max_pages + 1):
            page_path = f"{path}{separator}per_page={per_page}&page={page}"
            try:
                payload, headers = self.get_page(host, page_path)
            except TGitlabError as exc:
                reasons.append(f"page_{page}_error:{exc.code}")
                return {"items": items, "completeness": _comp(comprehensive=False, truncated=True, server_limits_hit=False)}
            if not isinstance(payload, list):
                reasons.append(f"page_{page}_not_list")
                return {"items": items, "completeness": _comp(comprehensive=False, truncated=True, server_limits_hit=False)}

            valid_rows = [entry for entry in payload if isinstance(entry, dict)]
            malformed = len(payload) - len(valid_rows)
            if malformed:
                had_malformed = True
                reasons.append(f"page_{page}_malformed_items:{malformed}")

            if len(payload) > per_page:
                items.extend(valid_rows)
                pages_fetched = page
                reasons.append(f"page_{page}_oversized")
                return {"items": items, "completeness": _comp(comprehensive=False, truncated=True, server_limits_hit=True)}

            sig = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            if payload and sig in seen_signatures:
                reasons.append(f"page_{page}_repeated")
                return {"items": items, "completeness": _comp(comprehensive=False, truncated=True, server_limits_hit=False)}
            seen_signatures.add(sig)
            pages_fetched = page
            items.extend(valid_rows)

            has_next = self._has_next_page(headers)
            if has_next is False:
                return {"items": items, "completeness": _comp(comprehensive=not had_malformed, truncated=had_malformed, server_limits_hit=False)}
            if has_next is None and len(payload) == 0:
                return {"items": items, "completeness": _comp(comprehensive=not had_malformed, truncated=had_malformed, server_limits_hit=False)}

        reasons.append(f"max_pages_limit_reached:{max_pages}")
        return {"items": items, "completeness": _comp(comprehensive=False, truncated=True, server_limits_hit=False)}


def encode_project(project_path: str) -> str:
    return quote(project_path, safe="")
