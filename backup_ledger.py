"""Verified local backup ledger and revision-bound Trash plans for Space Keeper."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import posixpath
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import uuid

SCHEMA = 1
BACKUP_RETENTION_DAYS = 21
MIN_DATA_FREE_BYTES = 20 * 1024 ** 3
STATUSES = {'not_checked', 'in_progress', 'verified', 'partial', 'failed', 'excluded'}
SENSITIVE = re.compile(r'(?i)(^|[/_.-])(\.ssh|\.gnupg|keychain|credentials?|secrets?|oauth|tokens?|signing|private[-_]?keys?|medical|health|financial|tax|passport|photos?|messages?|\.env)([/_.-]|$)')
FORBIDDEN_SUFFIXES = {'.pem', '.p8', '.p12', '.pfx', '.key', '.cer', '.csr', '.der', '.mobileprovision', '.provisionprofile'}


def _now():
    return dt.datetime.now().astimezone().isoformat(timespec='seconds')


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _ledger_path(state_dir):
    state = Path(state_dir).expanduser()
    if state.is_symlink():
        raise ValueError('백업 원장 저장 폴더가 심볼릭 링크라 중단했습니다.')
    return state / 'backup-ledger.json'


def _read(state_dir):
    path = _ledger_path(state_dir)
    if path.is_symlink():
        raise ValueError('백업 원장 경로가 심볼릭 링크라 중단했습니다.')
    if not path.exists():
        return {'schemaVersion': SCHEMA, 'revision': 0, 'items': [], 'trashReceipts': []}
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('schemaVersion') != SCHEMA or not isinstance(data.get('items'), list):
        raise ValueError('백업 원장 형식이 올바르지 않아 보존했습니다.')
    return data


def _write(state_dir, data):
    path = _ledger_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _snapshot(path: Path):
    st = os.stat(path, follow_symlinks=False)
    return {'device': st.st_dev, 'inode': st.st_ino, 'size': st.st_size,
            'mtimeNs': st.st_mtime_ns, 'sha256': _sha(path)}


def _identity(path: Path) -> str:
    # Path identity survives editors that replace a file atomically (new inode).
    return hashlib.sha256(str(path).encode('utf-8')).hexdigest()


def _capacity_preflight():
    free = shutil.disk_usage('/System/Volumes/Data').free
    if free < MIN_DATA_FREE_BYTES:
        raise ValueError(f'Data 여유 공간이 20 GiB보다 적어 백업을 중단했습니다 ({free} bytes).')
    return free


def _rclone_move(config, remote, source, target):
    command = _rclone_args(config, 'moveto', f'{remote}:{source}', f'{remote}:{target}')
    process = subprocess.run(command, capture_output=True, text=True, timeout=600,
                             env=dict(os.environ, PATH='/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'))
    if process.returncode:
        raise ValueError('검증된 백업을 rollback 경로로 옮기지 못했습니다. 기존 백업을 유지했습니다.')


def _rclone_trash(config, remote, path):
    command = _rclone_args(config, '--drive-use-trash=true', 'deletefile', f'{remote}:{path}')
    process = subprocess.run(command, capture_output=True, text=True, timeout=120,
                             env=dict(os.environ, PATH='/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'))
    if process.returncode:
        raise ValueError('이전 rollback 파일을 Drive 휴지통으로 옮기지 못해 기존 백업을 유지했습니다.')


def _remote_digest_or_none(config, remote, path):
    try:
        return _remote_sha(config, remote, path)
    except Exception:
        return None


def _replace_remote(config, remote, drive_path, identity, source_name, previous, previous_rollback):
    """Keep the latest verified predecessor in one app-owned Drive rollback path."""
    old_path = previous['name']
    root = drive_path.strip('/')
    old_parent = posixpath.dirname(old_path)
    upload_id = posixpath.basename(old_parent)
    try:
        uuid.UUID(upload_id)
        valid_upload_id = True
    except ValueError:
        valid_upload_id = False
    if (posixpath.dirname(old_parent) != root or posixpath.basename(old_path) != source_name
            or not valid_upload_id):
        raise ValueError('기존 백업 경로가 Space Keeper가 만든 업로드 위치와 달라 교체하지 않았습니다.')
    expected = (previous.get('sha256'), previous.get('bytes'))
    rollback_dir = posixpath.join(root, 'Rollback', identity)
    rollback_path = posixpath.join(rollback_dir, posixpath.basename(old_path))
    superseded_path = posixpath.join(rollback_dir, f'.superseded-{identity}-{source_name}')
    mkdir = subprocess.run(_rclone_args(config, 'mkdir', f'{remote}:{rollback_dir}'),
                           capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, PATH='/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'))
    if mkdir.returncode:
        raise ValueError('백업 rollback 폴더를 확인하지 못해 기존 백업을 유지했습니다.')

    current = _remote_digest_or_none(config, remote, old_path)
    current_rollback = _remote_digest_or_none(config, remote, rollback_path)
    superseded = _remote_digest_or_none(config, remote, superseded_path)
    if current is not None and current != expected and current_rollback != expected:
        raise ValueError('기존 백업 readback이 ledger와 달라 교체하지 않았습니다.')

    if previous_rollback:
        if previous_rollback.get('name') != rollback_path:
            raise ValueError('기존 rollback 경로가 원장과 달라 보존했습니다.')
        previous_digest = (previous_rollback.get('sha256'), previous_rollback.get('bytes'))
        if current_rollback == previous_digest and current_rollback != expected:
            if superseded is not None and superseded != previous_digest:
                raise ValueError('기존 rollback 교체 위치가 이미 사용 중이라 보존했습니다.')
            if superseded is None:
                _rclone_move(config, remote, rollback_path, superseded_path)
                superseded = previous_digest
            current_rollback = None
        elif current_rollback not in (None, expected):
            raise ValueError('기존 rollback readback이 달라 보존했습니다.')
        if superseded not in (None, previous_digest):
            raise ValueError('기존 rollback 교체 위치의 readback이 달라 보존했습니다.')
    elif current_rollback not in (None, expected):
        raise ValueError('rollback 위치에 원장과 다른 파일이 있어 보존했습니다.')

    if current_rollback != expected:
        if current != expected:
            raise ValueError('기존 백업과 rollback의 위치를 확인하지 못해 보존했습니다.')
        try:
            _rclone_move(config, remote, old_path, rollback_path)
        except Exception:
            if superseded is not None:
                try:
                    _rclone_move(config, remote, superseded_path, rollback_path)
                except Exception:
                    pass
            raise
    try:
        moved_hash, moved_size = _remote_sha(config, remote, rollback_path)
        if (moved_hash, moved_size) != expected:
            raise ValueError('옮긴 rollback 파일의 readback이 달라 교체를 중단했습니다.')
        if superseded is not None:
            _rclone_trash(config, remote, superseded_path)
            if _remote_digest_or_none(config, remote, superseded_path) is not None:
                raise ValueError('이전 rollback의 휴지통 이동을 readback으로 확인하지 못했습니다.')
    except Exception:
        if current == expected:
            try:
                _rclone_move(config, remote, rollback_path, old_path)
            except Exception:
                pass
        if superseded is not None and _remote_digest_or_none(config, remote, superseded_path) == superseded:
            try:
                _rclone_move(config, remote, superseded_path, rollback_path)
            except Exception:
                pass
        raise
    return {'name': rollback_path, 'remote': remote, 'bytes': expected[1],
            'sha256': expected[0], 'readbackAt': _now(),
            'restoreInstructions': f'rclone copyto {remote}:{rollback_path} <복원할-경로> 후 SHA-256 확인'}


def retention_review(row, *, now=None, retention_days=BACKUP_RETENTION_DAYS):
    """Fail closed unless an expired generated copy has an independently restorable peer."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        stamp = (row.get('remote') or {}).get('readbackAt') or row.get('createdAt')
        created = dt.datetime.fromisoformat(stamp.replace('Z', '+00:00'))
        if created.tzinfo is None:
            raise ValueError('timestamp has no timezone')
        age_days = max(0, (now - created.astimezone(now.tzinfo)).total_seconds() / 86400)
    except (AttributeError, TypeError, ValueError):
        return {'policyDays': retention_days, 'state': 'held', 'reason': '백업 검증 시각을 확인할 수 없습니다.',
                'ageDays': None, 'automaticDeletionAllowed': False}

    if age_days < retention_days:
        return {'policyDays': retention_days, 'state': 'retained', 'reason': '21일 보존 기간이 지나지 않았습니다.',
                'ageDays': round(age_days, 2), 'automaticDeletionAllowed': False}
    if row.get('status') != 'verified':
        reason = '백업 자체가 검증 완료 상태가 아닙니다.'
    elif row.get('artifactKind') not in {'generated-backup', 'duplicate-backup', 'staging-copy'}:
        reason = '산출물 종류가 명시된 삭제 허용 범위가 아닙니다.'
    elif row.get('source') is True or row.get('userData') is True or row.get('activeReference') is not False:
        reason = '정본·사용자 데이터이거나 활성 참조 부재를 증명하지 못했습니다.'
    else:
        primary = row.get('remote') or {}
        copies = row.get('independentVerifiedCopies')
        primary_digest, primary_bytes = primary.get('sha256'), primary.get('bytes')
        primary_valid = (isinstance(primary.get('name'), str) and bool(primary['name'])
                         and isinstance(primary_digest, str)
                         and re.fullmatch(r'[a-f0-9]{64}', primary_digest) is not None
                         and isinstance(primary_bytes, int) and not isinstance(primary_bytes, bool)
                         and primary_bytes >= 0)
        matches = primary_valid and isinstance(copies, list) and any(
            isinstance(copy, dict) and isinstance(copy.get('destination'), str)
            and bool(copy['destination']) and copy.get('destination') != primary.get('name')
            and copy.get('verified') is True and copy.get('restoreTest') == 'passed'
            and copy.get('sha256') == primary_digest and copy.get('bytes') == primary_bytes
            for copy in copies)
        reason = '' if matches else '다른 목적지의 동일 digest 사본과 복원 시험을 확인하지 못했습니다.'
    return {'policyDays': retention_days, 'state': 'eligible' if not reason else 'held',
            'reason': reason or '만료된 중복 생성 백업이며 독립 사본의 digest·복원 시험을 확인했습니다.',
            'ageDays': round(age_days, 2), 'automaticDeletionAllowed': not bool(reason)}


def _source_path(value):
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError('원본은 절대 경로로 선택해야 합니다.')
    if path.is_symlink():
        raise ValueError('심볼릭 링크 원본은 백업·정리 대상에서 제외했습니다.')
    path = path.resolve(strict=True)
    if not path.is_file() or not os.access(path, os.R_OK):
        raise ValueError('읽을 수 있는 일반 파일만 백업할 수 있습니다.')
    if SENSITIVE.search(str(path)) or path.suffix.casefold() in FORBIDDEN_SUFFIXES:
        raise ValueError('민감한 데이터 또는 서명·자격 증명 파일로 보여 대상에서 제외했습니다.')
    return path


def _git_provenance(path):
    probe = subprocess.run(['/usr/bin/git', '-C', str(path.parent), 'rev-parse', '--show-toplevel'],
                           capture_output=True, text=True, timeout=5)
    if probe.returncode:
        return None
    root = Path(probe.stdout.strip()).resolve(strict=True)
    head = subprocess.run(['/usr/bin/git', '-C', str(root), 'rev-parse', 'HEAD'],
                          capture_output=True, text=True, timeout=5, check=True).stdout.strip()
    branch = subprocess.run(['/usr/bin/git', '-C', str(root), 'branch', '--show-current'],
                            capture_output=True, text=True, timeout=5, check=True).stdout.strip()
    status = subprocess.run(['/usr/bin/git', '-C', str(root), 'status', '--porcelain=v1', '-z', '--untracked-files=all'],
                            capture_output=True, timeout=10, check=True).stdout
    rows = []
    for raw in status.split(b'\0'):
        if not raw:
            continue
        entry = raw.decode('utf-8', 'replace')
        state, _, relative = entry[:2], entry[2:3], entry[3:]
        file_path = root / relative
        row = {'path': relative, 'state': state.strip() or '??'}
        if SENSITIVE.search(relative) or file_path.suffix.casefold() in FORBIDDEN_SUFFIXES:
            row['excluded'] = 'sensitive_path'
        elif file_path.is_file() and not file_path.is_symlink():
            row['sha256'] = _sha(file_path)
            row['bytes'] = file_path.stat().st_size
        rows.append(row)
    rel = path.relative_to(root).as_posix()
    remotes = subprocess.run(['/usr/bin/git', '-C', str(root), 'remote'], capture_output=True,
                             text=True, timeout=5, check=True).stdout.splitlines()
    remote_names = []
    for name in remotes:
        urls = subprocess.run(['/usr/bin/git', '-C', str(root), 'remote', 'get-url', name],
                              capture_output=True, text=True, timeout=5).stdout.strip()
        safe_url = ''
        if urls:
            safe_url = re.sub(r'^[^@]+@', '', urls)
            safe_url = re.sub(r'//[^/@]+@', '//', safe_url).split('?', 1)[0].split('#', 1)[0]
        remote_names.append({'name': name, 'repository': safe_url, 'visibility': 'unknown'})
    return {'root': str(root), 'head': head, 'branch': branch, 'selectedPath': rel,
            'dirtyAndUntracked': rows, 'dirtyCount': len(rows), 'remotes': remote_names,
            'selectionComplete': not any(row['path'] != rel for row in rows)}


def _rclone_args(config, *args):
    binary = shutil.which('rclone') or '/opt/homebrew/bin/rclone'
    return [binary, '--config', str(config), '--drive-auth-owner-only', *args]


def register(source, *, state_dir):
    path = _source_path(source)
    snap, git = _snapshot(path), _git_provenance(path)
    identity = _identity(path)
    data = _read(state_dir)
    row = next((item for item in data['items'] if item.get('identity') == identity
                or item.get('sourcePath') == str(path)), None) or {
        'identity': identity, 'createdAt': _now(), 'sourcePath': str(path)}
    row.update({'status': 'not_checked', 'sourceSnapshot': snap, 'git': git,
                'remote': None, 'excludedReason': None, 'manifestRevision': data['revision'] + 1})
    data['items'] = [item for item in data['items']
                     if item.get('identity') != identity and item.get('sourcePath') != str(path)] + [row]
    data['revision'] += 1
    row['manifestRevision'] = data['revision']
    _write(state_dir, data)
    return {'status': row['status'], 'revision': data['revision'], 'item': row}


def _remote_sha(config, remote, asset):
    # Reading bytes back is required because Google Drive does not promise SHA-256 metadata.
    command = _rclone_args(config, 'cat', f'{remote}:{asset}')
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env=dict(os.environ, PATH='/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'))
    timeout = threading.Timer(180, process.kill)
    timeout.daemon = True
    timeout.start()
    digest, size = hashlib.sha256(), 0
    try:
        while True:
            block = process.stdout.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
            size += len(block)
        if process.wait(timeout=180):
            raise ValueError('업로드한 원격 파일을 다시 읽지 못했습니다.')
    except Exception:
        process.kill()
        process.wait()
        raise
    finally:
        timeout.cancel()
    return digest.hexdigest(), size


def add_and_backup(source, *, state_dir, rclone_config, drive_path, upload,
                   remote='spacekeeper_backup_file'):
    path = _source_path(source)
    free_before = _capacity_preflight()
    before = _snapshot(path)
    git = _git_provenance(path)
    identity = _identity(path)
    data = _read(state_dir)
    existing = next((row for row in data['items'] if row.get('identity') == identity
                     or row.get('sourcePath') == str(path)), None)
    previous_row = json.loads(json.dumps(existing)) if existing else None
    previous_status = existing.get('status') if existing else None
    previous_remote = dict(existing.get('remote') or {}) if existing else {}
    previous_rollback = dict(previous_remote.get('rollback') or {})
    retry_upload_id = ((existing or {}).get('pendingUploadId')
                       or (((existing or {}).get('replacementFailure') or {}).get('pendingUploadId')))
    if previous_remote.get('name') and previous_status != 'verified':
        raise ValueError('기존 백업 상태가 verified가 아니어서 교체를 중단했습니다.')
    if previous_remote.get('name'):
        old_parent = posixpath.dirname(previous_remote['name'])
        try:
            uuid.UUID(posixpath.basename(old_parent))
            valid_old_path = (posixpath.dirname(old_parent) == str(drive_path or '').strip('/')
                              and posixpath.basename(previous_remote['name']) == path.name
                              and previous_remote.get('remote') == remote)
        except ValueError:
            valid_old_path = False
        if not valid_old_path:
            raise ValueError('기존 백업과 선택된 Drive 목적지가 달라 추가 복사를 시작하지 않았습니다.')
    old_snapshot = (existing or {}).get('sourceSnapshot') or {}
    if (previous_remote.get('name') and old_snapshot.get('sha256') == before['sha256']
            and old_snapshot.get('size') == before['size']
            and previous_remote.get('sha256') == before['sha256']
            and previous_remote.get('bytes') == before['size']):
        remote_hash, remote_size = _remote_sha(rclone_config, remote, previous_remote['name'])
        if (remote_hash == before['sha256'] and remote_size == before['size']
                and _snapshot(path) == before):
            free_after = _capacity_preflight()
            receipt = {'state': 'unchanged', 'sourcePath': str(path), 'bytes': before['size'],
                       'sha256': before['sha256'], 'rollbackRetained': bool(previous_rollback),
                       'dataFreeBeforeBytes': free_before, 'dataFreeAfterBytes': free_after}
            existing.update({'identity': identity, 'status': 'verified', 'sourceSnapshot': before,
                             'git': git, 'lastBackupReceipt': receipt})
            existing.setdefault('remote', {})['replacementReceipt'] = receipt
            data['items'] = [item for item in data['items']
                             if item.get('identity') != identity and item.get('sourcePath') != str(path)] + [existing]
            data['revision'] += 1
            existing['manifestRevision'] = data['revision']
            _write(state_dir, data)
            return {'status': 'verified', 'revision': data['revision'], 'receipt': receipt,
                    'item': existing}
    row = existing or {'identity': identity, 'createdAt': _now(), 'sourcePath': str(path)}
    row.update({'identity': identity, 'manifestRevision': data['revision'] + 1})
    row.pop('replacementFailure', None)
    if previous_status == 'verified' and previous_remote.get('name'):
        row['replacementPending'] = {'sourceSnapshot': before, 'startedAt': _now(),
                                     'uploadId': retry_upload_id}
    else:
        row.update({'status': 'in_progress', 'sourceSnapshot': before, 'git': git,
                    'excludedReason': None})
    if retry_upload_id:
        row['pendingUploadId'] = retry_upload_id
    if (git and git['dirtyCount'] and not git['selectionComplete']
            and not (previous_status == 'verified' and previous_remote.get('name'))):
        row['status'] = 'partial'
        row['excludedReason'] = 'Git 작업 트리 변경 파일 전체를 선택하지 않아 원장에 선택한 파일만 백업합니다.'
    data['items'] = [item for item in data['items']
                     if item.get('identity') != identity and item.get('sourcePath') != str(path)] + [row]
    data['revision'] += 1
    _write(state_dir, data)
    try:
        latest = _snapshot(path)
        if latest != before:
            raise ValueError('백업 중 원본이 바뀌어 업로드를 거부했습니다.')
        if not callable(upload) or not isinstance(drive_path, str) or not drive_path:
            raise ValueError('검증된 Space Keeper 전용 Drive 폴더와 업로드 경로가 필요합니다.')
        upload_id = str(uuid.UUID(row.get('pendingUploadId')
                                  or (row.get('replacementFailure') or {}).get('pendingUploadId')
                                  or str(uuid.uuid4())))
        row['pendingUploadId'] = upload_id
        data['revision'] += 1
        row['manifestRevision'] = data['revision']
        _write(state_dir, data)
        asset = posixpath.join(drive_path.strip('/'), upload_id, path.name)
        pending_remote = {'name': asset, 'remote': remote, 'visibility': 'private',
                          'bytes': before['size'], 'sha256': None, 'readbackAt': None}
        row['pendingRemote'] = pending_remote
        row['restoreInstructions'] = f'rclone copyto {remote}:{asset} <복원할-경로> 후 SHA-256 확인'
        data['revision'] += 1
        row['manifestRevision'] = data['revision']
        _write(state_dir, data)
        uploaded = upload(remote, drive_path, str(path), upload_id)
        if uploaded.get('verified') is not True or uploaded.get('remote') != remote:
            raise ValueError('전용 Drive 업로드 readback을 확인하지 못했습니다. 로컬 원본은 보존했습니다.')
        if uploaded.get('path') != asset:
            raise ValueError('전용 Drive가 반환한 위치가 업로드 계획과 달라 검증을 중단했습니다.')
        remote_hash, remote_size = _remote_sha(rclone_config, remote, asset)
        pending_remote.update({'bytes': remote_size, 'sha256': remote_hash, 'readbackAt': _now()})
        if remote_hash != before['sha256'] or remote_size != before['size']:
            raise ValueError('원격 SHA-256 또는 크기가 달라 verified 처리하지 않았습니다.')
        after = _snapshot(path)
        if after != before:
            raise ValueError('원격 검증 중 로컬 원본이 바뀌어 안전 백업으로 표시하지 않았습니다.')
        replacement = {'state': 'created', 'sourcePath': str(path), 'bytes': before['size'],
                       'sha256': before['sha256'], 'dataFreeBeforeBytes': free_before,
                       'rollbackRetained': False}
        free_after = _capacity_preflight()
        replacement['dataFreeAfterBytes'] = free_after
        row.pop('pendingRemote', None)
        if previous_remote.get('name'):
            rollback = _replace_remote(rclone_config, remote, drive_path, identity, path.name,
                                       previous_remote, previous_rollback)
            pending_remote['rollback'] = rollback
            replacement.update({'state': 'replaced', 'previousPath': rollback['name'],
                                'rollbackRetained': True, 'rollbackSha256': rollback['sha256'],
                                'rollbackBytes': rollback['bytes'],
                                'restoreInstructions': rollback['restoreInstructions']})
        pending_remote['replacementReceipt'] = replacement
        row['remote'] = pending_remote
        row.pop('replacementPending', None)
        row.pop('pendingUploadId', None)
        row.pop('replacementFailure', None)
        row['sourceSnapshot'] = before
        row['git'] = git
        row['excludedReason'] = None
        if git and git['dirtyCount'] and not git['selectionComplete']:
            row['excludedReason'] = 'Git 작업 트리 변경 파일 전체를 선택하지 않아 원장에 선택한 파일만 백업합니다.'
        row.update({'status': 'verified' if not row.get('excludedReason') else 'partial',
                    'remote': row['remote'], 'manifestRevision': data['revision'] + 1})
    except Exception as exc:
        if previous_status == 'verified' and previous_remote.get('name'):
            pending_id = (row.get('pendingUploadId')
                          or (row.get('replacementFailure') or {}).get('pendingUploadId'))
            row.clear()
            row.update(previous_row)
            row['replacementFailure'] = {'reason': str(exc)[:240], 'at': _now(),
                                         'previousBackupPreserved': True,
                                         'pendingUploadId': pending_id}
        else:
            row.update({'status': 'failed', 'excludedReason': str(exc)[:240]})
        raise
    finally:
        data['items'] = [item for item in data['items'] if item.get('identity') != identity] + [row]
        data['revision'] += 1
        row['manifestRevision'] = data['revision']
        _write(state_dir, data)
    return {'status': row['status'], 'revision': data['revision'], 'item': row}


def _protected_reasons(row):
    path = Path(row.get('sourcePath', ''))
    reasons = []
    if row.get('replacementPending'):
        reasons.append('새 백업 readback 또는 교체를 진행 중이라 기존 항목을 보존합니다.')
    if (row.get('trashAttempt') or {}).get('state') == 'in_progress':
        reasons.append('휴지통 처리 결과를 확인하지 못한 이전 시도가 있습니다. Finder 휴지통을 확인한 뒤 원장을 수동으로 정리해야 합니다.')
    try:
        if path.is_symlink() or not path.is_file():
            reasons.append('원본 파일이 없거나 심볼릭 링크입니다.')
        elif str(path) != row.get('sourcePath') or SENSITIVE.search(str(path)) or path.suffix.casefold() in FORBIDDEN_SUFFIXES:
            reasons.append('경로·파일 형식이 민감하거나 안전하지 않습니다.')
        else:
            root = subprocess.run(['/usr/bin/git', '-C', str(path.parent), 'rev-parse', '--show-toplevel'],
                                  capture_output=True, text=True, timeout=5)
            if root.returncode == 0:
                reasons.append('Git 저장소 안의 원본은 canonical source 보호로 이동하지 않습니다.')
            opened = subprocess.run(['/usr/sbin/lsof', '-t', str(path)], capture_output=True,
                                    text=True, timeout=10)
            if opened.returncode not in (0, 1) or opened.stdout.strip() or opened.stderr.strip():
                reasons.append('열린 파일 핸들이 있거나 사용 상태를 확인할 수 없습니다.')
            if row.get('status') != 'verified':
                reasons.append(f'백업 상태가 {row.get("status", "unknown")}입니다.')
            remote = row.get('remote') or {}
            snap = _snapshot(path)
            if snap != row.get('sourceSnapshot'):
                reasons.append('백업 뒤 원본이 변경되었습니다.')
            if remote.get('bytes') != snap['size'] or remote.get('sha256') != snap['sha256']:
                reasons.append('manifest 원격 크기·SHA-256이 현재 원본과 다릅니다.')
            leases = subprocess.run([str(Path.home() / '.codex/bin/agent-coord'), 'status', '--json'],
                                    capture_output=True, text=True, timeout=10)
            if leases.returncode != 0:
                reasons.append('활성 작업 lease를 확인할 수 없습니다.')
            else:
                try:
                    state = json.loads(leases.stdout)
                    for lease in state.get('active_leases', []):
                        scopes = [Path(value).expanduser().absolute() for value in lease.get('paths', [])]
                        workspace = Path(lease.get('workspace', '/')).expanduser().absolute()
                        repository_wide = not scopes and str(path).startswith(str(workspace) + os.sep)
                        covered = any(path == scope or scope in path.parents for scope in scopes)
                        if repository_wide or covered:
                            reasons.append('파일을 덮는 활성 작업 lease가 있습니다.')
                            break
                except (json.JSONDecodeError, TypeError, ValueError):
                    reasons.append('활성 작업 lease를 확인할 수 없습니다.')
    except (OSError, subprocess.SubprocessError, ValueError):
        reasons.append('파일 신원 또는 사용 상태를 검증하지 못했습니다.')
    return reasons


def status(state_dir, *, rclone_config=None, remote='spacekeeper_backup_file'):
    data = _read(state_dir)
    counts = {key: 0 for key in STATUSES}
    reclaimable = 0
    items = []
    for row in data['items']:
        state = row.get('status') if row.get('status') in counts else 'failed'
        counts[state] += 1
        reasons = _protected_reasons(row)
        if state == 'verified' and not reasons:
            remote_row = row.get('remote') or {}
            if not rclone_config:
                reasons.append('원격 SHA-256 재읽기용 rclone 설정을 확인할 수 없습니다.')
            else:
                try:
                    remote_hash, remote_size = _remote_sha(rclone_config, remote, remote_row['name'])
                    if remote_hash != remote_row.get('sha256') or remote_size != remote_row.get('bytes'):
                        reasons.append('원격 파일 재읽기 SHA-256 또는 크기가 다릅니다.')
                except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                    reasons.append('원격 백업 파일을 다시 읽지 못했습니다.')
        if state == 'verified' and not reasons:
            reclaimable += (row.get('sourceSnapshot') or {}).get('size', 0)
        items.append({**row, 'retentionReview': retention_review(row),
                      'trashEligible': state == 'verified' and not reasons,
                      'trashExcludedReasons': reasons})
    reads = [row.get('remote', {}).get('readbackAt', '') for row in data['items']]
    return {'revision': data['revision'], 'counts': counts,
            'reclaimableBytes': reclaimable, 'lastReadbackAt': max(reads) if reads else None,
            'items': items, 'trashReceipts': data.get('trashReceipts', [])[-20:]}


def preview(state_dir, *, rclone_config, remote='spacekeeper_backup_file'):
    data = _read(state_dir)
    rows, exclusions = [], []
    current = status(state_dir, rclone_config=rclone_config, remote=remote)
    for item in current['items']:
        if not item['trashEligible']:
            exclusions.append({'identity': item.get('identity'), 'name': Path(item.get('sourcePath', '')).name,
                               'bytes': (item.get('sourceSnapshot') or {}).get('size', 0),
                               'reasons': item['trashExcludedReasons']})
            continue
        snap, remote_row = item['sourceSnapshot'], item['remote']
        rows.append({'identity': item['identity'], 'path': item['sourcePath'], 'bytes': snap['size'],
                     'sha256': snap['sha256'], 'fileIdentity': snap, 'remoteName': remote_row['name']})
    unbacked = [{'identity': item.get('identity'), 'name': Path(item.get('sourcePath', '')).name,
                 'path': item.get('sourcePath'),
                 'status': item.get('status'), 'bytes': (item.get('sourceSnapshot') or {}).get('size', 0),
                 'reason': item.get('excludedReason') or '; '.join(item.get('trashExcludedReasons', []))}
                for item in current['items']
                if item.get('status') != 'verified' or item.get('trashExcludedReasons')]
    plan_id = uuid.uuid4().hex[:12]
    plan = {'planId': plan_id, 'revision': data['revision'], 'manifestHash': hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
        'expiresAt': time.time() + 600, 'remote': remote, 'items': rows,
        'excluded': exclusions, 'totalBytes': sum(row['bytes'] for row in rows),
        'unbacked': unbacked, 'explicitConfirmationRequired': True}
    plans = Path(state_dir) / 'backup-trash-plans'
    if plans.is_symlink():
        raise ValueError('휴지통 계획 폴더가 심볼릭 링크라 미리보기를 중단했습니다.')
    plans.mkdir(parents=True, exist_ok=True, mode=0o700)
    plan_path = plans / f'{plan_id}.json'
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding='utf-8')
    os.chmod(plan_path, 0o600)
    return {'planId': plan_id, 'revision': data['revision'], 'manifestHash': plan['manifestHash'],
            'remote': remote, 'expiresInSeconds': 600, 'explicitConfirmationRequired': True,
            'eligibleCount': len(rows), 'items': [{'path': row['path'], 'bytes': row['bytes'],
                                                   'sha256': row['sha256']} for row in rows[:20]],
            'excludedCount': len(exclusions), 'excluded': exclusions[:30],
            'unbackedCount': len(unbacked), 'unbacked': unbacked[:30],
            'totalBytes': plan['totalBytes'],
            'summary': {'counts': current['counts'], 'reclaimableBytes': plan['totalBytes'],
                        'lastReadbackAt': current['lastReadbackAt']},
            'trashReceipts': current['trashReceipts'][-8:]}


def trash(state_dir, *, plan_id, revision, manifest_hash, confirmed, rclone_config,
          remote='spacekeeper_backup_file'):
    if confirmed is not True:
        raise ValueError('휴지통 이동에는 이번 계획에 대한 명시적 confirmed=true 승인이 필요합니다.')
    if not re.fullmatch(r'[a-f0-9]{12}', str(plan_id)) or not re.fullmatch(r'[a-f0-9]{64}', str(manifest_hash)):
        raise ValueError('미리보기에서 발급한 plan ID와 원장 해시만 사용할 수 있습니다.')
    plan_path = Path(state_dir) / 'backup-trash-plans' / f'{plan_id}.json'
    if plan_path.parent.is_symlink() or plan_path.is_symlink() or not plan_path.is_file():
        raise ValueError('유효한 휴지통 계획이 없습니다. 미리보기를 새로 실행하세요.')
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    data = _read(state_dir)
    current_hash = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if (time.time() > plan['expiresAt'] or revision != plan['revision'] or data['revision'] != revision
            or manifest_hash != plan['manifestHash'] or current_hash != manifest_hash or remote != plan['remote']):
        raise ValueError('계획이 만료됐거나 원장 revision/hash/remote가 바뀌었습니다. 이동하지 않았습니다.')
    moved, skipped = [], []
    for item in plan['items']:
        row = next((entry for entry in data['items'] if entry.get('identity') == item['identity']), None)
        if not row:
            skipped.append({'identity': item['identity'], 'path': item['path'], 'reason': '원장 항목이 사라졌습니다.'})
            continue
        reasons = _protected_reasons(row)
        if reasons:
            skipped.append({'identity': item['identity'], 'path': item['path'], 'reason': '; '.join(reasons)})
            continue
        path = Path(item['path'])
        if _snapshot(path) != item['fileIdentity']:
            skipped.append({'identity': item['identity'], 'path': item['path'], 'reason': '미리보기 후 로컬 파일이 변경됐습니다.'})
            continue
        remote_hash, remote_size = _remote_sha(rclone_config, remote, item['remoteName'])
        if remote_hash != item['sha256'] or remote_size != item['bytes']:
            skipped.append({'identity': item['identity'], 'path': item['path'], 'reason': '실행 직전 원격 크기 또는 SHA-256이 다릅니다.'})
            continue
        row['trashAttempt'] = {'planId': plan_id, 'state': 'in_progress', 'startedAt': _now()}
        data['revision'] += 1
        _write(state_dir, data)
        command = "tell application \"Finder\" to delete POSIX file " + json.dumps(str(path))
        try:
            result = subprocess.run(['/usr/bin/osascript', '-e', command], capture_output=True,
                                    text=True, timeout=30)
            failure = result.stderr[:180] if result.returncode else None
        except (OSError, subprocess.SubprocessError) as exc:
            result, failure = None, str(exc)[:180]
        if result is None or result.returncode:
            row['trashAttempt'] = {'planId': plan_id, 'state': 'failed', 'finishedAt': _now(),
                                   'reason': failure or 'Finder Trash API failed'}
            data['revision'] += 1
            _write(state_dir, data)
            skipped.append({'identity': item['identity'], 'path': item['path'],
                            'reason': row['trashAttempt']['reason']})
            continue
        receipt = {'identity': item['identity'], 'originalPath': str(path), 'bytes': item['bytes'],
                   'movedAt': _now(), 'restoreInstruction': 'Finder 휴지통에서 원래 경로로 복원'}
        moved.append(receipt)
        row['status'] = 'excluded'
        row['excludedReason'] = '원본은 Finder 휴지통으로 이동됨; 백업 원장과 복원 정보를 보존합니다.'
        row['trashed'] = receipt
        row['trashAttempt'] = {'planId': plan_id, 'state': 'completed', 'finishedAt': _now()}
        data['trashReceipts'] = (data.get('trashReceipts', []) + [receipt])[-200:]
        data['revision'] += 1
        _write(state_dir, data)
    plan_path.unlink(missing_ok=True)
    return {'status': 'completed' if moved and not skipped else 'partial' if moved else 'no-op',
            'revision': data['revision'], 'moved': moved, 'skipped': skipped,
            'totalBytes': sum(row['bytes'] for row in moved), 'explicitlyConfirmed': True}

