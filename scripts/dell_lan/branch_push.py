"""Stage and submit one branch publication, or observe its same signed job.

See docs/dell-lan-branch.md for the input contract. Never retry an unknown job.
"""
import argparse
import contextlib
import io
import hashlib
import json
import secrets
from pathlib import Path

import dell_request
import stage_bundle
from branch_operation import locked, write_record, intent_of
from dell_lan_common import (Stop, default_bridge_dir, git, git_ok, load_bridge, read_key,
                             sha256_bytes, PUBLISH_REQUEST_SCHEMA)
from dell_managed_submit import (Unproven, submit_managed, bind_command, driver_argv,
                                 extra_argv, is_legacy_flow_tail, same_path)
from shell_command import build_for_transport
from publish_receipt_gate import _wrapped_powershell_command_argv, _command_argv


def stage_branch(config, stage_args):
    # Only import_once requires the exact base before fetching.
    history = config.get('history') or 'fast-forward'
    if history == 'fast-forward' and not config.get('isolated_push'):
        return stage_bundle.stage(stage_args, exclude_base=config['base'])
    return stage_bundle.stage(stage_args)


def validate_tree(config):
    repo = Path(config['worktree'])
    commit = config['commit'].lower()
    history = config.get('history') or 'fast-forward'
    if history == 'rewritten':
        proof = config.get('rewrite') or {}
        git(repo, 'rev-parse', '--verify', f'{commit}^{{commit}}')
        if git(repo, 'status', '--porcelain'):
            raise Stop('worktree-dirty', detail='prepared artifact worktree must be clean')
        if git(repo, 'rev-parse', f'{commit}^{{tree}}').lower() != proof.get('tree_sha'):
            raise Stop('reviewed-tree-mismatch', detail='prepared tip tree differs from the rewrite proof')
        ok, _ = git_ok(repo, 'merge-base', '--is-ancestor', config['base'], commit)
        if not ok:
            raise Stop('base-mismatch', detail='prepared history does not descend from the selected base')
        return
    if git(repo, 'rev-parse', '--verify', 'HEAD').lower() != commit:
        raise Stop('commit-mismatch', detail='HEAD differs from the selected commit')
    if git(repo, 'symbolic-ref', '--short', 'HEAD') != config['branch']:
        raise Stop('branch-mismatch', detail='task worktree branch differs from selected branch')
    if git(repo, 'status', '--porcelain'):
        raise Stop('worktree-dirty', detail='task worktree must be clean')
    target_ref = 'refs/remotes/origin/' + config['target_branch']
    if git(repo, 'rev-parse', '--verify', target_ref).lower() != config['base'].lower():
        raise Stop('base-mismatch', detail='local remote-tracking target differs from selected base')
    git(repo, 'merge-base', '--is-ancestor', config['base'], commit)
    reviewed = config.get('reviewed_commit')
    if reviewed and git(repo, 'rev-parse', f'{reviewed}^{{tree}}') != git(repo, 'rev-parse', f'{commit}^{{tree}}'):
        raise Stop('reviewed-tree-mismatch', detail='reviewed and selected commit trees differ')


class TerminalUnknown(Exception):
    """A verified terminal result cannot prove or refuse the push."""


def _request_state_ok(request, legacy_command):
    """The request names a branch-only publication, new or legacy.

    New requests carry ``state == 'branch'`` (the combined MR publish is
    retired). A job sealed before the retirement carries a legacy
    ``--flow-dir`` tail and a draft/ready state; it stays readable under
    the same signed id, but every push SHA check below still applies, so
    a changed SHA, branch, or project (any digest change) refuses.
    """

    state = request.get("state")
    if state == "branch":
        return
    if legacy_command and state in ("draft", "ready"):
        return
    raise Stop("request-mismatch")


def observe(bridge, queue, key, job_id, request_path, digest, timeout):
    raw = bridge.read(str(queue / 'jobs'), job_id)
    job = bridge.open_envelope(raw, key, 'job', job_id)
    request = json.loads(request_path.read_text(encoding='utf-8'))
    if sha256_bytes(request_path.read_bytes()) != digest:
        raise Stop('request-mismatch')
    bind_command(job['command'], request_path, digest, PUBLISH_REQUEST_SCHEMA, job['dialect'])
    legacy = is_legacy_flow_tail(extra_argv(job['command'], job['dialect']))
    _request_state_ok(request, legacy)
    if not same_path(driver_argv(job['command'], job['dialect'])[1], job.get('receipt_script_path')):
        raise Stop('result-mismatch', verdict='unknown', code=3)
    payload = bridge.fetch_result(str(queue), key, job_id, timeout_seconds=timeout, poll_seconds=min(30, timeout))
    if payload.get('timed_out') or payload.get('output_truncated'):
        raise TerminalUnknown('outcome-unknown')
    try:
        doc = json.loads(payload.get('stdout') or '{}')
    except (ValueError, TypeError):
        raise TerminalUnknown('result-unreadable')
    if doc.get('schema') != 'dell-lan-publish-result/1' or doc.get('token') != request['token']:
        raise TerminalUnknown('result-mismatch')
    if (payload.get('status') == 'ok' and payload.get('exit_code') == 0
            and ((doc.get('outcome') == 'ok' and doc.get('stage') == 'readback')
                 or (doc.get('outcome') == 'observed' and doc.get('stage') == 'reconcile'))
            and doc.get('token') == request['token']
            and (doc.get('push') or {}).get('branch') == request['branch']
            and (doc.get('push') or {}).get('localSha') == request['expectedCommit']
            and ((doc.get('outcome') == 'observed') or (doc.get('push') or {}).get('exitCode') == 0)
            and (doc.get('push') or {}).get('observedRemoteSha') == request['expectedCommit']):
        return {'outcome': 'published', 'jobId': job_id, 'branch': request['branch'],
                'sha': request['expectedCommit']}
    if doc.get('outcome') == 'refused' and doc.get('stage') not in ('push', 'readback', 'reconcile'):
        return {'outcome': 'refused', 'jobId': job_id, 'stage': doc.get('stage'), 'reason': doc.get('error')}
    raise TerminalUnknown('outcome-unknown')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='UTF-8 JSON configuration; see docs/dell-lan-branch.md')
    parser.add_argument('--job-id', help='resume this same job; never repeats the push')
    parser.add_argument('--reconcile', action='store_true', help='submit one read-only remote observation of the named job')
    parser.add_argument('--request', help='original request path; optional when saved job context exists')
    parser.add_argument('--request-sha256', help='original digest; optional when saved job context exists')
    args = parser.parse_args()
    job_id = args.job_id
    request_path = Path(args.request) if args.request else None
    digest = args.request_sha256
    operation_id = None
    dispatch_state = 'unproven'
    try:
        if not job_id and (args.reconcile or args.request or args.request_sha256):
            raise Stop('resume-requires-job-id', code=2)
        if bool(args.request) != bool(args.request_sha256):
            raise Stop('resume-requires-request-and-digest', code=2)
        c = json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
        operation_id = c.get('operation_id')
        if 'isolated_push' in c and not isinstance(c['isolated_push'], bool):
            raise Stop('request-malformed', detail='isolated_push must be boolean')
        if 'create_only' in c and not isinstance(c['create_only'], bool):
            raise Stop('request-malformed', detail='create_only must be boolean')
        if c.get('create_only'):
            if c.get('intent') is not None and c.get('intent') != 'branch':
                raise Stop('request-malformed', detail='create_only requires branch intent')
            if (c.get('history') or 'fast-forward') != 'fast-forward':
                raise Stop('request-malformed', detail='create_only requires fast-forward history')
            if c.get('rewrite') or 'publish-rewrite' in str(c.get('authorize') or ''):
                raise Stop('request-malformed', detail='create_only conflicts with rewrite proof')
            if c.get('expected_previous') or c.get('expected_remote_sha'):
                raise Stop('request-malformed', detail='create_only conflicts with expected leases')
            if c.get('isolated_push'):
                raise Stop('request-malformed', detail='create_only conflicts with isolated_push')
        queue, shared = Path(c['queue']), Path(c['shared'])
        bridge = load_bridge(Path(c.get('bridge_dir') or default_bridge_dir()))
        key = read_key(bridge, queue, Path(c['key_file']), c.get('key_format', 'raw'),
                       repos=[Path(c['worktree'])], shared=shared)
        if job_id and not request_path:
            saved = json.loads((Path(c['receipt_dir']) / f'branch-job-{job_id}.json').read_text(encoding='utf-8'))
            request_path, digest = Path(saved['request']), saved['requestSha256']
        if not job_id:
            with locked(c) as (operation_path, binding, record):
                # Only a successfully bound child journal can prove that this
                # operation has not reached the signed submission boundary.
                if record is None or record.get('phase') == 'prepared':
                    dispatch_state = 'not_started'
                elif record.get('phase') == 'submitting':
                    dispatch_state = 'attempted'
                if record is None:
                    validate_tree(c)
                    token = secrets.token_hex(8)
                    bundle = f'branch-{token}.bundle'
                    manifest = f'branch-{token}.manifest.json'
                    receipt = Path(c['receipt_dir']) / f'branch-stage-{token}.json'
                    stage_args = stage_bundle.parse(['--worktree', c['worktree'], '--shared', c['shared'],
                        '--bundle-name', bundle, '--manifest-name', manifest, '--expected-tip', c['commit'],
                        '--receipt', str(receipt)]
                        + (['--ref', f"refs/heads/{c['branch']}"]
                           if c.get('history') == 'rewritten' else []))
                    stage_branch(c, stage_args)
                    command_file = Path(c['receipt_dir']) / f'branch-command-{token}.txt'
                    request_path = shared / f'publish-request-{token}.json'
                    history = c.get('history') or 'fast-forward'
                    authorize = ('import,push,reconcile,publish-rewrite'
                                 if history == 'rewritten' else 'import,push,reconcile')
                    argv = ['publish', '--shared', c['shared'], '--token', token, '--dialect', c['dialect'],
                        '--lenovo-skill-dir', c['lenovo_skill_dir'], '--python', c['lenovo_python'],
                        '--manifest', str(shared / manifest), '--bundle', str(shared / bundle),
                        '--expected-base', c['base'], '--expected-commit', c['commit'], '--branch', c['branch'],
                        '--target-branch', c['target_branch'], '--host', c['host'], '--project', c['project'],
                        '--state', 'branch', '--authorize', authorize, '--lenovo-checkout', c['lenovo_checkout'],
                        '--lenovo-worktree', c['lenovo_worktree'], '--request-name', request_path.name,
                        '--command-file', str(command_file), '--repo', c['worktree']]
                    for key_name, flag in [('lenovo_driver_dir', '--lenovo-driver-dir'), ('expected_previous', '--expected-previous'), ('expected_remote_sha', '--expected-remote-sha')]:
                        if c.get(key_name): argv += [flag, c[key_name]]
                    if history == 'rewritten':
                        proof = c['rewrite']
                        argv += ['--history', 'rewritten',
                                 '--rewrite-artifact-sha256', proof['artifact_sha256'],
                                 '--rewrite-plan-sha256', proof['plan_sha256'],
                                 '--rewrite-old-sha', proof['expected_old_sha'],
                                 '--rewrite-base-sha', proof['expected_base_sha'],
                                 '--rewrite-tree-sha', proof['tree_sha']]
                    if c.get('isolated_push'): argv.append('--isolated-push')
                    if c.get('create_only'): argv.append('--create-only')
                    # Retired: lenovo_flow_dir is ignored when present and never
                    # forwarded. The binding excludes it (branch_operation), so
                    # an upgraded config keeps the same operation and job id.
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = dell_request.main(argv)
                    if code: raise Stop('request-refused', code=code)
                    req = json.loads(out.getvalue())
                    digest = req['requestSha256']
                    job_id = secrets.token_hex(16)
                    record = {'schema': 'branch-operation/1', 'binding': binding,
                              'intent': intent_of(c),
                              'phase': 'prepared', 'jobId': job_id, 'request': str(request_path),
                              'requestSha256': digest, 'commandFile': str(command_file),
                              'receiptScriptPath': req['receiptScriptPath']}
                    try:
                        write_record(Path(c['receipt_dir']) / f'branch-job-{job_id}.json', record)
                        write_record(operation_path, record)
                    except Exception:
                        job_id = None  # no submit has been attempted
                        raise
                elif record.get('phase') == 'refused':
                    raise Stop(record.get('reason', 'submit-refused'))
                job_id = record['jobId']
                request_path = Path(record['request'])
                digest = record['requestSha256']
                if record.get('phase') == 'prepared':
                    def begin_submit():
                        nonlocal dispatch_state
                        # Managed-submit validates the request, claims, cwd and
                        # command before this hook; no queue call precedes it.
                        dispatch_state = 'unproven'
                        record['phase'] = 'submitting'
                        write_record(operation_path, record)
                        dispatch_state = 'attempted'

                    def announce(value):
                        print(json.dumps({'outcome':'submitted', 'jobId':value,
                                          'request':str(request_path), 'requestSha256':digest,
                                          'resubmit':'forbidden'}), flush=True)
                    try:
                        submit_managed(bridge, queue, key, request_path=request_path, request_sha256=digest,
                            command=Path(record['commandFile']).read_text(encoding='utf8'), cwd=c['lenovo_checkout'],
                            dialect=c['dialect'], receipt_script_path=record['receiptScriptPath'],
                            published=announce, job_id=job_id, before_submit=begin_submit)
                    except Stop as error:
                        if dispatch_state != 'attempted' or error.verdict == 'unknown':
                            raise
                        try:
                            bridge.read(str(queue / 'jobs'), job_id)
                        except bridge.JobNotFoundError:
                            record['phase'], record['reason'] = 'refused', error.reason
                            write_record(operation_path, record)
                            job_id = None
                        raise
                elif record.get('phase') != 'submitting':
                    raise Stop('operation-state-invalid')
        if not request_path or not digest: raise Stop('resume-requires-request-and-digest', code=2)
        if args.reconcile:
            try:
                known = observe(bridge, queue, key, job_id, request_path, digest,
                                c.get('fetch_timeout', 600))
            except TerminalUnknown:
                pass  # only a verified terminal uncertain result permits the read-only probe
            else:
                print(json.dumps(known))
                return 0 if known['outcome'] == 'published' else 1
            request_bytes = request_path.read_bytes()
            if sha256_bytes(request_bytes) != digest:
                raise Stop('request-mismatch', verdict='unknown', code=3)
            raw = bridge.read(str(queue / 'jobs'), job_id)
            original = bridge.open_envelope(raw, key, 'job', job_id)
            bind_command(original['command'], request_path, digest, PUBLISH_REQUEST_SCHEMA, original['dialect'])
            legacy_tail = is_legacy_flow_tail(extra_argv(original['command'], original['dialect']))
            _request_state_ok(json.loads(request_bytes), legacy_tail)
            parts = (_wrapped_powershell_command_argv(original['command'])
                     if original['dialect'] == 'powershell' else _command_argv(original['command']))
            if not parts or '--reconcile' in parts:
                raise Stop('reconcile-command-invalid')
            if legacy_tail:
                # The retired pair is refused by current Lenovo drivers;
                # drop it so the read-only probe stays executable.
                parts = parts[:-2]
            command = build_for_transport(parts + ['--reconcile'], original['dialect'])
            original_id = job_id
            probe = hashlib.sha256(('branch-reconcile/1:' + original_id).encode('ascii')).hexdigest()[:32]
            saved = {'request': str(request_path), 'requestSha256': digest, 'originalJobId': original_id}
            write_record(Path(c['receipt_dir']) / f'branch-job-{probe}.json', saved)
            job_id = probe
            try:
                sealed = bridge.read(str(queue / 'jobs'), probe)
            except bridge.JobNotFoundError:
                try:
                    bridge.submit_job(str(queue), key, command, original['working_directory'], 600, 65536,
                                      None, original['dialect'], original['receipt_script_path'], job_id=probe)
                except bridge.JobExistsError:
                    sealed = bridge.read(str(queue / 'jobs'), probe)
                else:
                    sealed = bridge.read(str(queue / 'jobs'), probe)
            if sealed is not None:
                existing = bridge.open_envelope(sealed, key, 'job', probe)
                if existing.get('command') != command or existing.get('working_directory') != original['working_directory']:
                    raise Stop('probe-binding-mismatch', verdict='unknown', code=3)
            print(json.dumps({'outcome':'submitted-read-only', 'jobId':probe, **saved}), flush=True)
        result = observe(bridge, queue, key, job_id, request_path, digest, c.get('fetch_timeout', 600))
        result.update(operationId=operation_id, dispatchState=dispatch_state)
        print(json.dumps(result))
        return 0 if result['outcome'] == 'published' else 1
    except Exception as error:  # report bounded recovery even on malformed input or bridge failures
        candidates = getattr(error, 'candidates', [])
        if not job_id and len(candidates) == 1:
            job_id = candidates[0].get('jobId')
        # A prepared job ID is not a submitted job. Preserve the journal
        # and permit retry only for a proven pre-dispatch refusal.
        if dispatch_state == 'not_started' and not candidates:
            job_id = None
        unknown = bool(job_id or candidates)
        print(json.dumps({'outcome':'unknown' if unknown else 'refused', 'jobId':job_id,
              'operationId':operation_id, 'dispatchState':dispatch_state,
              'request':str(request_path) if request_path else None, 'requestSha256':digest,
              'reason':getattr(error, 'reason', type(error).__name__), 'candidates': candidates,
              'resubmit':'forbidden' if unknown else None,
              'nextAction':'use --job-id for read-only readback of the original job' if candidates else 'resume the same job id; after a terminal unknown use --reconcile' if unknown else 'fix the refusal before submitting'}))
        return 3 if unknown else 1


if __name__ == '__main__':
    raise SystemExit(main())
