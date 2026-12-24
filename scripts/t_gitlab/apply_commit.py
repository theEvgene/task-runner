"""Prepare and publish one local commit using a durable Dell operation."""
import subprocess
import hashlib
import json
import sys
import tempfile
from pathlib import PureWindowsPath
from pathlib import Path

from dell_lan.mr_commit_prepare import prepare, PreparationError
from . import SCHEMA_VERSION
from .bridge_route import check_operation_route, route_fields
from .bridge_runner import execute_via_bridge
from .models import EXIT_INVALID, EXIT_UNKNOWN, TGitlabError
from .state import generate_op_id, operation_matches_request


def signed_source(cfg, store, url):
    payload, code = execute_via_bridge(command='source-identity', params={'url': url},
                                       cfg=cfg, store=store, op_id=generate_op_id('source-identity'))
    if code or not payload.get('ok'):
        raise TGitlabError('source_identity_unproven', 'The signed source read failed',
                           exit_code=code or EXIT_INVALID)
    return payload


def resume_commit(record, cfg, store, op_id, mode):
    if not record.get('job_id') or mode != 'bridge':
        raise TGitlabError('apply_commit_readback_unavailable',
                           'Repeat apply-commit on Dell with its original inputs and --op-id',
                           exit_code=EXIT_UNKNOWN)
    result, code = publish_prepared(store, op_id, cfg, lambda: signed_source(cfg, store, record['binding']['url']))
    return result, code, record['job_id']


def local_input(repo, url, commit):
    def git(*args):
        result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True)
        if result.returncode:
            raise TGitlabError('invalid_apply_commit', result.stderr.strip(), exit_code=EXIT_INVALID)
        return result.stdout.strip()

    root = str(Path(git('rev-parse', '--show-toplevel')).resolve())
    sha = git('rev-parse', '--verify', '--end-of-options', commit + '^{commit}')
    if len(git('rev-list', '--parents', '-n', '1', sha).split()) != 2:
        raise TGitlabError('invalid_apply_commit', 'Select one commit with exactly one parent', exit_code=EXIT_INVALID)
    return {'repo': root, 'url': url, 'inputCommit': sha}


def prepare_once(store, op_id, repo, url, commit, read_source, acquire_head=None, *, cfg=None):
    binding = local_input(repo, url, commit)
    with store.operation_lock(op_id):
        record = store.get_operation(op_id)
        check_operation_route(record, cfg or {})
        if record and record.get('status') == 'routing' and record.get('command') == 'apply-commit' and record.get('bridge_route') and 'binding' not in record:
            requested = {**(record.get('params') or {}), 'url': url, 'commit': commit}
            if not operation_matches_request(record, 'apply-commit', requested):
                raise TGitlabError('op_id_request_mismatch', 'Initial apply-commit request changed', exit_code=EXIT_INVALID)
            record = store.upsert_operation(op_id, {'binding': binding})
        if record is not None:
            if record.get('command') != 'apply-commit' or record.get('binding') != binding:
                raise TGitlabError('op_id_request_mismatch', 'Operation input differs from saved request', exit_code=EXIT_INVALID)
        else:
            record = store.upsert_operation(op_id, {'command': 'apply-commit', 'status': 'preparing',
                                                   'binding': binding, **route_fields(cfg or {})})
        if not record.get('preparedCommit'):
            identity = record.get('source') or read_source()
            store.upsert_operation(op_id, {'source': identity})
            parent = store.dir / 'apply-commit' / hashlib.sha256(op_id.encode()).hexdigest()
            parent.mkdir(parents=True, exist_ok=True)
            head_repo = None
            if subprocess.run(['git', '-C', binding['repo'], 'cat-file', '-e', identity['head'] + '^{commit}'],
                              capture_output=True).returncode and acquire_head is not None:
                head_repo = acquire_head(binding, identity, parent)
            destination = Path(tempfile.mkdtemp(prefix='prepare-', dir=parent)) / 'worktree'
            try:
                prepared = prepare(binding['repo'], destination, identity['head'], binding['inputCommit'], head_repo=head_repo)
            except PreparationError as exc:
                raise TGitlabError(exc.code, str(exc), exit_code=EXIT_INVALID) from exc
            record = store.upsert_operation(op_id, {'command': 'apply-commit', 'status': 'prepared',
                'binding': binding, 'source': identity, **prepared})
        return {'schema': SCHEMA_VERSION, 'ok': True, 'command': 'apply-commit',
                'op_id': op_id, 'status': 'prepared', 'source': record['source'],
                'head': record['head'], 'inputCommit': record['inputCommit'],
                'preparedCommit': record['preparedCommit'], 'worktree': record['worktree'],
                **({'job_id': record['job_id']} if record.get('job_id') else {})}


def _collect_diagnostics_via_bridge(actual, cfg, store, url):
    diagnostics = actual.get('diagnostics') if isinstance(actual, dict) else None
    if isinstance(diagnostics, dict):
        return diagnostics
    try:
        payload, code = execute_via_bridge(
            command='overview',
            params={'url': url},
            cfg=cfg,
            store=store,
            op_id=generate_op_id('overview'),
        )
        if code == 0 and isinstance(payload, dict) and payload.get('ok') and isinstance(payload.get('diagnostics'), dict):
            return payload['diagnostics']
    except Exception:
        pass
    return {'issues': [], 'unknown': [{'field': 'diagnostics', 'reason': 'unavailable'}]}


def publish_prepared(store, op_id, cfg, read_source):
    """Dispatch or observe the stable branch operation, then prove MR readback."""
    with store.operation_lock(op_id):
        record = store.get_operation(op_id)
        check_operation_route(record, cfg)
        if record.get('status') == 'completed' and record.get('result'):
            return record['result'], 0
        source = record['source']
        branch, head, prepared = source['source_branch'], record['head'], record['preparedCommit']
        worktree = Path(record['worktree'])
        digest = hashlib.sha256(op_id.encode('utf-8')).hexdigest()
        receipts = store.dir / 'apply-commit-receipts' / digest
        receipts.mkdir(parents=True, exist_ok=True)
        shared = cfg.get('shared_lenovo_dir')
        if not shared or not Path(shared).is_dir():
            raise TGitlabError('shared_unavailable', 'Lenovo shared directory is not accessible from Dell', exit_code=EXIT_INVALID)
        def git(*args):
            subprocess.run(['git', '-C', str(worktree), *args], check=True, capture_output=True, text=True)
        if not record.get('job_id'):
            git('checkout', '-B', branch, prepared)
            git('update-ref', 'refs/remotes/origin/' + branch, head)
        checkout = cfg['lenovo_checkout']
        config = {'worktree': str(worktree), 'commit': prepared, 'base': head,
                  'branch': branch, 'target_branch': branch, 'expected_remote_sha': head,
                  'host': source['host'], 'project': source['project'], 'isolated_push': True,
                  'queue': cfg['queue_dir'], 'key_file': cfg['key_file'], 'key_format': cfg['key_format'],
                  'shared': shared, 'lenovo_python': cfg['lenovo_python'], 'lenovo_checkout': checkout,
                  'lenovo_skill_dir': checkout, 'lenovo_driver_dir': str(PureWindowsPath(checkout) / 'scripts' / 'dell_lan'),
                  'lenovo_worktree': str(PureWindowsPath(checkout).parent / ('apply-commit-' + digest)),
                  'dialect': 'powershell', 'receipt_dir': str(receipts), 'operation_id': op_id}
        config_path = receipts / 'config.json'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        command = [sys.executable, str(Path(__file__).resolve().parents[1] / 'dell_lan' / 'branch_push.py'), '--config', str(config_path)]
        if record.get('job_id'):
            command += ['--job-id', record['job_id'], '--reconcile']
        proc = subprocess.run(command, capture_output=True, text=True)
        events = []
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
                if isinstance(event, dict): events.append(event)
            except ValueError:
                continue
        # Reconciliation may return a probe ID. Keep the original push as the recovery anchor.
        job = record.get('job_id') or next((e['jobId'] for e in events if e.get('jobId')), None)
        if job:
            store.upsert_operation(op_id, {'job_id': job})
        final = events[-1] if events else {}
        outcome = final.get('outcome', 'unknown')
        reason = final.get('reason') or outcome
        if outcome == 'published' and final.get('sha') == prepared:
            try:
                actual = read_source()
                reason = 'mr_head_or_source_changed'
            except TGitlabError as error:
                actual = {}
                reason = error.code
            if all(actual.get(k) == source.get(k) for k in ('host', 'project', 'source_branch')) and actual.get('head') == prepared:
                receipt = {'schema': SCHEMA_VERSION, 'ok': True, 'command': 'apply-commit', 'op_id': op_id,
                           'mr_url': record['binding']['url'], 'status': 'published', 'sha': prepared, 'job_id': job, 'next_actions': []}
                receipt['diagnostics'] = _collect_diagnostics_via_bridge(actual, cfg, store, record['binding']['url'])
                store.upsert_operation(op_id, {'status': 'completed', 'job_id': job, 'result': receipt})
                return receipt, 0
        status = 'refused' if outcome == 'refused' else 'unknown'
        store.upsert_operation(op_id, {'status': status, 'job_id': job, 'error_code': reason})
        recovery = {'op_id': op_id, 'url': record['binding']['url'], 'commit': record['inputCommit']}
        return {'schema': SCHEMA_VERSION, 'ok': False, 'command': 'apply-commit', 'op_id': op_id,
                'status': status, 'reason': reason, 'job_id': job, 'recovery_args': recovery,
                'next_actions': [{'kind': 'apply_commit', 'args': recovery,
                                  'command': f"t-gitlab apply-commit --url {recovery['url']} --commit {recovery['commit']} --op-id {op_id}",
                                  'reason': 'Read back the saved operation with the same inputs'}]}, 1 if status == 'refused' else 3
