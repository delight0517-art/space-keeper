"""Expiry for explicitly registered, disposable outputs in one owned directory."""
import json
import math
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import time
import tempfile
import hashlib
import fcntl

ROOT = Path.home() / 'Library/Caches/CodexManagedArtifacts'
DISPOSABLE_KIND = 'disposable-generated-output'
APP_BACKUP_KIND = 'application-backup'
APP_BACKUP_TTL_DAYS = 2
APP_BACKUP_LIMIT = 3  # One protected anchor plus up to two alternatives.
APP_BACKUP_LIMIT_OVERRIDES = {}
APP_BACKUP_GRACE_SECONDS = 48 * 60 * 60
EXTERNAL_APP_BACKUP_ROOT = Path.home() / 'Documents/Codex'


def checked_root():
    ROOT.mkdir(parents=True, exist_ok=True)
    if ROOT.is_symlink() or ROOT.resolve() != ROOT:
        raise ValueError('Managed output directory must not be a symlink')
    return ROOT


def _valid_app_id(app_id):
    return isinstance(app_id, str) and bool(re.fullmatch(r'[A-Za-z0-9.-]{1,255}', app_id))


def _read_bundle_id(path):
    info = path / 'Contents' / 'Info.plist'
    if not info.is_file():
        return None
    with info.open('rb') as f:
        bundle_id = plistlib.load(f).get('CFBundleIdentifier')
    return bundle_id if isinstance(bundle_id, str) else None


def _tree_manifest(path):
    result = {}
    for item in sorted(path.rglob('*')):
        relative = item.relative_to(path).as_posix()
        if item.is_symlink():
            result[relative] = 'symlink:' + os.readlink(item)
        elif item.is_file():
            h = hashlib.sha256()
            with item.open('rb') as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b''):
                    h.update(chunk)
            result[relative] = 'sha256:' + h.hexdigest()
    encoded = json.dumps(result, sort_keys=True, separators=(',', ':')).encode()
    return result, hashlib.sha256(encoded).hexdigest()


def _app_backup_receipts(root, app_id):
    matches = []
    for receipt in sorted(root.glob('*.retention.json')):
        if receipt.is_symlink():
            continue
        try:
            data = json.loads(receipt.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if data.get('kind') == APP_BACKUP_KIND and data.get('appId') == app_id:
            matches.append((receipt, data))
    return matches


def _external_app_path(value):
    """Resolve an explicitly adopted, immutable app bundle under Codex archives."""
    if not isinstance(value, str):
        raise ValueError('External backup path is missing')
    path = Path(os.path.abspath(value))
    allowed = EXTERNAL_APP_BACKUP_ROOT.resolve()
    if (not path.name.endswith('.app') or path.is_symlink() or
            path.resolve(strict=True) != path or not path.is_dir()):
        raise ValueError('External backup must be a real, non-symlink .app bundle')
    try:
        path.relative_to(allowed)
    except ValueError as exc:
        raise ValueError('External backup must be under ' + str(allowed)) from exc
    return path


def _backup_path(root, data):
    if 'externalPath' in data:
        return _external_app_path(data['externalPath'])
    name = data.get('name')
    if not isinstance(name, str) or Path(name).name != name:
        raise ValueError('Invalid managed backup name')
    return root / name


def _retained_app_backup_paths(root, app_id):
    prefix = f"app-backup-{re.sub(r'[^A-Za-z0-9.-]', '-', app_id)}-"
    paths = set()
    for _, data in _app_backup_receipts(root, app_id):
        try:
            paths.add(_backup_path(root, data))
        except (OSError, ValueError):
            continue
    paths.update(path for path in root.glob(prefix + '*') if path.is_dir() and not path.is_symlink())
    return {path for path in paths if path.is_dir() and not path.is_symlink()}


def _unregistered_app_backup_paths(root, app_id):
    registered = set()
    for _, data in _app_backup_receipts(root, app_id):
        try:
            registered.add(_backup_path(root, data))
        except (OSError, ValueError):
            continue
    return _retained_app_backup_paths(root, app_id) - registered


def _app_backup_limit(app_id):
    return APP_BACKUP_LIMIT_OVERRIDES.get(app_id, APP_BACKUP_LIMIT)


def _ensure_backup_slot_available(root, app_id, registering_existing_path=None):
    paths = _retained_app_backup_paths(root, app_id)
    limit = _app_backup_limit(app_id)
    orphans = _unregistered_app_backup_paths(root, app_id)
    adopting_existing = (registering_existing_path is not None and
                         Path(registering_existing_path).absolute() in orphans)
    # Registered copies can be ranked after the verified replacement is made.
    # Orphans lack trusted metadata, so preserve them and stop before exceeding
    # the cap rather than silently deleting or overlooking a recovery candidate.
    if len(paths) > limit or (len(paths) >= limit and orphans and not adopting_existing):
        raise ValueError(
            f'{app_id} has {len(paths)} retained copies including an unverified/orphan backup; '
            'inspect it before creating another')


def _app_backup_created_at(data):
    created_at = data.get('createdAt')
    if isinstance(created_at, (int, float)) and math.isfinite(created_at):
        return float(created_at)
    # Existing receipts predate createdAt; their expiry was registration time + TTL.
    expires_at = data.get('expiresAt')
    ttl_seconds = data.get('ttlSeconds')
    if (isinstance(expires_at, (int, float)) and math.isfinite(expires_at)
            and isinstance(ttl_seconds, (int, float)) and math.isfinite(ttl_seconds)):
        return float(expires_at - ttl_seconds)
    return None


def _app_backup_prune_reasons(root, now, app_id=None):
    """Keep each app's configured baseline and best rollback alternatives.

    The 48-hour window is for detecting regressions, not an expiry. A legacy
    set without a pinned baseline promotes its oldest intact copy, preserving
    the valuable first version across a dense cluster of later builds.
    """
    groups = {}
    for receipt, data in _app_backup_receipts(root, app_id) if app_id else _app_backup_receipts_for_all(root):
        try:
            name = data['name']
            if not isinstance(name, str) or Path(name).name != name or receipt.name != name + '.retention.json':
                continue
            path = _backup_path(root, data)
            if not path.is_dir() or path.is_symlink():
                continue
            st = path.lstat()
            # APFS can assign a new st_dev after a volume remount. The stable
            # inode plus the full bundle manifest below is the identity check
            # for managed app backups in that case.
            if st.st_ino != data['inode']:
                continue
            created_at = _app_backup_created_at(data)
            current_app_id = data.get('appId')
            if (created_at is None or not _valid_app_id(current_app_id)
                    or not _matches_app_backup_manifest(
                        _backup_path(root, data), current_app_id, data.get('externalTreeSha256'))):
                continue
            groups.setdefault(current_app_id, []).append((receipt, path, created_at, data))
        except (OSError, KeyError, TypeError, ValueError):
            continue

    reasons = {}
    for backups in groups.values():
        anchors = [item for item in backups if item[3].get('rollbackRole') == 'anchor']
        anchor = min(anchors or backups, key=lambda item: item[2])
        alternatives = [item for item in backups if item[0] != anchor[0]]
        # A candidate explicitly marked failed has no rollback value. Unknown
        # candidates remain eligible during observation, but the strict cap
        # still applies; only the anchor and two best-ranked alternatives stay.
        viable_alternatives = [item for item in alternatives
                               if item[3].get('healthStatus', 'unknown') != 'failed']

        def health_rank(item):
            data = item[3]
            status_rank = {'verified': 2, 'unknown': 1, 'failed': 0}.get(
                data.get('healthStatus', 'unknown'), 1)
            score = data.get('healthScore', 0)
            if not isinstance(score, (int, float)) or not math.isfinite(score):
                score = 0
            age = max(0, now - item[2])
            # Prefer explicit passing evidence, then an unknown build that had
            # the full 48-hour observation window without a recorded regression.
            # Within the same evidence class, favor the older candidate: it has
            # had longer to surface problems. Recency is only a final tie-break.
            if status_rank == 2:
                observation_rank = 2
            elif age >= APP_BACKUP_GRACE_SECONDS:
                observation_rank = 1
            else:
                observation_rank = 0
            return status_rank, score, observation_rank, age, item[2]

        selected = {anchor[0]}
        if current_app_id in APP_BACKUP_LIMIT_OVERRIDES:
            def release_rank(item):
                build = _read_app_build_number(item[1])
                return (build is not None, build or (), item[2])

            ranked_alternatives = sorted(viable_alternatives, key=release_rank, reverse=True)
        else:
            ranked_alternatives = sorted(viable_alternatives, key=health_rank, reverse=True)
        selected.update(item[0] for item in ranked_alternatives[:_app_backup_limit(current_app_id) - 1])
        for receipt, _path, created_at, _data in backups:
            if receipt in selected:
                continue
            age = max(0, now - created_at)
            failed = _data.get('healthStatus', 'unknown') == 'failed'
            name = receipt.name.removesuffix('.retention.json')
            reasons[name] = ('failed-health' if failed else
                             'over-cap-during-observation' if age < APP_BACKUP_GRACE_SECONDS else
                             'over-cap-after-observation')
    return reasons


def _app_backup_receipts_for_all(root):
    matches = []
    for receipt in sorted(root.glob('*.retention.json')):
        if receipt.is_symlink():
            continue
        try:
            data = json.loads(receipt.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if data.get('kind') == APP_BACKUP_KIND and _valid_app_id(data.get('appId')):
            matches.append((receipt, data))
    return matches


def _matches_app_backup_manifest(path, app_id, external_digest=None):
    if path.name.endswith('.app'):
        if _read_bundle_id(path) != app_id:
            return False
        if external_digest is None:
            return False
        try:
            return _tree_manifest(path)[1] == external_digest
        except (OSError, ValueError):
            return False
    manifest_path = path / 'BACKUP-MANIFEST.json'
    try:
        manifest = json.loads(manifest_path.read_text())
        apps = [item for item in path.iterdir()
                if item.is_dir() and not item.is_symlink() and item.name.endswith('.app')]
        if (manifest.get('appId') != app_id or len(apps) != 1
                or _read_bundle_id(apps[0]) != app_id):
            return False
        _tree, digest = _tree_manifest(apps[0])
        return digest == manifest.get('backupTreeSha256')
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return False


def _register_app_backup_locked(path, owner, app_id, days, root):
    path = Path(path).absolute()
    cleanup(apply=True, app_id=app_id)
    direct_bundle = path.parent == root and path.name.endswith('.app')
    _ensure_backup_slot_available(
        root, app_id, registering_existing_path=path if direct_bundle else None)
    if direct_bundle:
        if path.is_symlink() or not path.is_dir():
            raise ValueError('Application backup must be a real, non-symlink bundle')
        if _read_bundle_id(path) != app_id:
            raise ValueError('Bundle identifier mismatch')
        if os.uname().sysname == 'Darwin':
            subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(path)],
                           check=True, capture_output=True, text=True)
        _tree, digest = _tree_manifest(path)
        st = path.lstat()
        receipt = register(path, owner, days, kind=APP_BACKUP_KIND, app_id=app_id)
        receipt_path = root / (path.name + '.retention.json')
        receipt.update(externalTreeSha256=digest, rollbackRole='alternative',
                       healthStatus='unknown', healthScore=0,
                       createdAt=min(time.time(), st.st_mtime))
        receipt['expiresAt'] = receipt['createdAt'] + receipt['ttlSeconds']
        temporary = root / (receipt_path.name + f'.{os.getpid()}.register.tmp')
        try:
            with temporary.open('x') as f:
                json.dump(receipt, f, ensure_ascii=False)
            os.replace(temporary, receipt_path)
        finally:
            if temporary.exists():
                temporary.unlink()
        receipt['retentionCleanup'] = cleanup(apply=True, app_id=app_id)
        return receipt

    receipt = register(path, owner, days, kind=APP_BACKUP_KIND, app_id=app_id)
    receipt['retentionCleanup'] = cleanup(apply=True, app_id=app_id)
    _ensure_backup_slot_available(root, app_id)
    return receipt


def register(path, owner, days, completion_store=None, kind=DISPOSABLE_KIND, app_id=None):
    root = checked_root()
    path = Path(path).absolute()
    if path.parent != root or path.is_symlink() or not path.is_dir():
        raise ValueError('Register only a direct, real directory under ' + str(root))
    if not owner.strip() or not math.isfinite(days) or not 0 < days <= 30:
        raise ValueError('Owner required; TTL must be 0 < days <= 30')
    if kind not in (DISPOSABLE_KIND, APP_BACKUP_KIND):
        raise ValueError('Unsupported retention artifact kind')
    if kind == APP_BACKUP_KIND and not _valid_app_id(app_id):
        raise ValueError('Application backups require a valid bundle or product identifier')
    # A dedicated disposable output is explicit authorization, not a broad cache scan.
    if any(p.name == '.git' for p in path.rglob('*')):
        raise ValueError('Source repositories cannot be registered')
    st = path.stat()
    receipt = root / (path.name + '.retention.json')
    if receipt.exists() or receipt.is_symlink():
        raise ValueError('Receipt already exists; refusing replacement')
    created_at = time.time()
    data = dict(name=path.name, owner=owner, createdAt=created_at,
                expiresAt=created_at+days*86400, ttlSeconds=days*86400,
                device=st.st_dev, inode=st.st_ino, kind=kind)
    if app_id is not None:
        data['appId'] = app_id
    if completion_store is not None:
        data['completionStore'] = completion_store
    with receipt.open('x') as f:
        json.dump(data, f)
    return data


def register_app_backup(path, owner, app_id, days=APP_BACKUP_TTL_DAYS):
    root = checked_root()
    if not _valid_app_id(app_id):
        raise ValueError('Application backup requires a valid bundle or product identifier')
    lock_path = root / '.app-backups.lock'
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _register_app_backup_locked(Path(path).absolute(), owner, app_id, days, root)


def adopt_app_backup(path, owner, app_id, days=APP_BACKUP_TTL_DAYS):
    """Enroll an existing archived .app in place, without copying or changing it."""
    root = checked_root()
    path = _external_app_path(str(path))
    if not _valid_app_id(app_id) or not owner.strip() or not math.isfinite(days) or not 0 < days <= 30:
        raise ValueError('Owner, application ID, and TTL are invalid')
    if _read_bundle_id(path) != app_id:
        raise ValueError('Bundle identifier mismatch')
    subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(path)],
                   check=True, capture_output=True, text=True)
    _tree, digest = _tree_manifest(path)
    st = path.lstat()
    key = hashlib.sha256(str(path).encode()).hexdigest()[:16]
    name = 'app-backup-adopted-' + re.sub(r'[^A-Za-z0-9.-]', '-', app_id) + '-' + key
    receipt = root / (name + '.retention.json')
    lock_path = root / '.app-backups.lock'
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if receipt.exists() or receipt.is_symlink():
            raise ValueError('This external bundle is already enrolled')
        cleanup(apply=True, app_id=app_id)
        _ensure_backup_slot_available(root, app_id)
        created_at = time.time()
        # The grace clock follows the archived bundle's observed modification
        # time; adopting an old copy must not restart its regression window.
        created_at = min(created_at, st.st_mtime)
        data = dict(name=name, externalPath=str(path), externalTreeSha256=digest,
                    owner=owner, createdAt=created_at, expiresAt=created_at+days*86400,
                    ttlSeconds=days*86400, device=st.st_dev, inode=st.st_ino,
                    kind=APP_BACKUP_KIND, appId=app_id, healthStatus='unknown',
                    healthScore=0, rollbackRole='alternative')
        with receipt.open('x') as f:
            json.dump(data, f, ensure_ascii=False)
        cleanup_result = cleanup(apply=True, app_id=app_id)
        _ensure_backup_slot_available(root, app_id)
        return dict(path=str(path), appId=app_id, owner=owner,
                    version=_read_app_version(path), sha256=digest,
                    expiresAt=data['expiresAt'], retentionCleanup=cleanup_result)


def _read_app_version(app):
    try:
        with (app / 'Contents' / 'Info.plist').open('rb') as f:
            info = plistlib.load(f)
        return '.'.join(str(info.get(key, '')) for key in
                        ('CFBundleShortVersionString', 'CFBundleVersion')).strip('.')
    except (OSError, plistlib.InvalidFileException, ValueError, TypeError):
        return None


def _read_app_build_number(path):
    try:
        bundle = path
        if not bundle.name.endswith('.app'):
            apps = [item for item in bundle.iterdir()
                    if item.is_dir() and not item.is_symlink() and item.name.endswith('.app')]
            if len(apps) != 1:
                return None
            bundle = apps[0]
        with (bundle / 'Contents' / 'Info.plist').open('rb') as f:
            value = str(plistlib.load(f).get('CFBundleVersion', ''))
        if not re.fullmatch(r'\d+(?:\.\d+)*', value):
            return None
        return tuple(int(part) for part in value.split('.'))
    except (OSError, plistlib.InvalidFileException, ValueError, TypeError):
        return None


def set_app_backup_health(name, app_id, status, evidence=''):
    """Record post-install health evidence for rollback ranking."""
    root = checked_root()
    if not _valid_app_id(app_id) or status not in ('verified', 'failed', 'unknown'):
        raise ValueError('Application ID and health status are invalid')
    if not isinstance(name, str) or Path(name).name != name:
        raise ValueError('Backup name must be a direct managed-directory child')
    if not isinstance(evidence, str) or len(evidence) > 500:
        raise ValueError('Health evidence must be a short non-secret locator')
    lock_path = root / '.app-backups.lock'
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        receipt = root / (name + '.retention.json')
        if receipt.is_symlink() or not receipt.is_file():
            raise ValueError('Registered backup receipt not found')
        data = json.loads(receipt.read_text())
        try:
            path = _backup_path(root, data)
        except (OSError, ValueError):
            raise ValueError('Backup external path verification failed')
        st = path.lstat()
        if (data.get('kind') != APP_BACKUP_KIND or data.get('appId') != app_id or
                (st.st_dev, st.st_ino) != (data.get('device'), data.get('inode')) or
                not _matches_app_backup_manifest(path, app_id, data.get('externalTreeSha256'))):
            raise ValueError('Backup identity or manifest verification failed')
        data['healthStatus'] = status
        data['healthScore'] = {'verified': 100, 'unknown': 0, 'failed': -100}[status]
        data['healthRecordedAt'] = time.time()
        data['healthEvidence'] = evidence
        temp = root / (name + f'.{os.getpid()}.health.tmp')
        try:
            with temp.open('x') as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(temp, receipt)
        finally:
            if temp.exists():
                temp.unlink()
        return {'name': name, 'appId': app_id, 'healthStatus': status,
                'healthScore': data['healthScore'],
                'healthRecordedAt': data['healthRecordedAt']}


def set_app_backup_anchor(name, app_id):
    """Pin one manifest-verified copy as the long-lived baseline rollback."""
    root = checked_root()
    if not _valid_app_id(app_id) or not isinstance(name, str) or Path(name).name != name:
        raise ValueError('Application ID and direct backup name are required')
    lock_path = root / '.app-backups.lock'
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        matches = _app_backup_receipts(root, app_id)
        target = None
        for receipt, data in matches:
            if data.get('name') != name:
                continue
            try:
                path = _backup_path(root, data)
            except (OSError, ValueError):
                raise ValueError('Backup external path verification failed')
            st = path.lstat()
            if ((st.st_dev, st.st_ino) != (data.get('device'), data.get('inode')) or
                    not _matches_app_backup_manifest(path, app_id, data.get('externalTreeSha256'))):
                raise ValueError('Backup identity or manifest verification failed')
            target = receipt
            break
        if target is None:
            raise ValueError('Registered backup not found for this application')
        for receipt, data in matches:
            role = 'anchor' if receipt == target else (
                'alternative' if data.get('rollbackRole') == 'anchor'
                else data.get('rollbackRole', 'alternative'))
            if data.get('rollbackRole') == role:
                continue
            data['rollbackRole'] = role
            temp = root / (receipt.name + f'.{os.getpid()}.anchor.tmp')
            try:
                with temp.open('x') as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(temp, receipt)
            finally:
                if temp.exists():
                    temp.unlink()
        return {'name': name, 'appId': app_id, 'rollbackRole': 'anchor'}


def list_app_backups(app_id=None):
    root = checked_root()
    rows = []
    registered_paths = set()
    for receipt in sorted(root.glob('*.retention.json')):
        if receipt.is_symlink():
            continue
        try:
            data = json.loads(receipt.read_text())
            name = data['name']
            expires_at = data['expiresAt']
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            continue
        current_app_id = data.get('appId')
        if (data.get('kind') != APP_BACKUP_KIND or not _valid_app_id(current_app_id)
                or (app_id is not None and current_app_id != app_id)
                or not isinstance(name, str) or Path(name).name != name
                or not isinstance(expires_at, (int, float)) or not math.isfinite(expires_at)):
            continue
        try:
            path = _backup_path(root, data)
        except (OSError, ValueError):
            continue
        registered_paths.add(path)
        created_at = _app_backup_created_at(data)
        grace_until = created_at + APP_BACKUP_GRACE_SECONDS if created_at is not None else None
        receipts = [item for _, item in _app_backup_receipts(root, current_app_id)]
        legacy_anchor_at = min((_app_backup_created_at(item) or float('inf') for item in receipts),
                               default=created_at or float('inf'))
        role = data.get('rollbackRole') or (
            'anchor' if created_at is not None and created_at == legacy_anchor_at else 'alternative')
        manifest_path = path / 'BACKUP-MANIFEST.json'
        try:
            version = (json.loads(manifest_path.read_text()).get('version')
                       if manifest_path.is_file() else _read_app_version(path))
        except (OSError, json.JSONDecodeError, AttributeError):
            version = _read_app_version(path) if path.name.endswith('.app') else None
        rows.append(dict(path=str(path), appId=current_app_id, owner=data.get('owner'),
                         version=version, createdAt=created_at, graceUntil=grace_until,
                         graceActive=grace_until is not None and time.time() < grace_until,
                         rollbackRole=role, healthStatus=data.get('healthStatus', 'unknown'),
                         healthScore=data.get('healthScore', 0),
                         expiresAt=expires_at, expired=False,
                         exists=path.is_dir(), registered=True, orphan=False))
    for path in sorted(root.glob('app-backup-*')):
        if path in registered_paths or path.is_symlink() or not path.is_dir():
            continue
        if path.name.endswith('.app'):
            candidate_id = _read_bundle_id(path)
            if _valid_app_id(candidate_id) and (app_id is None or candidate_id == app_id):
                rows.append(dict(path=str(path), appId=candidate_id,
                                 version=_read_app_version(path), createdAt=path.stat().st_mtime,
                                 healthStatus='unknown', expiresAt=None, expired=False,
                                 exists=True, registered=False, orphan=True))
            continue
        bundle_ids = set()
        for child in path.iterdir():
            if child.name.endswith('.app') and child.is_dir() and not child.is_symlink():
                candidate_id = _read_bundle_id(child)
                if _valid_app_id(candidate_id):
                    bundle_ids.add(candidate_id)
        for candidate_id in sorted(bundle_ids):
            if app_id is not None and candidate_id != app_id:
                continue
            rows.append(dict(path=str(path), appId=candidate_id, owner=None,
                             expiresAt=None, expired=False, exists=True,
                             registered=False, orphan=True))
    return sorted(rows, key=lambda row: (row['appId'], row['expiresAt'] is None,
                                         row['expiresAt'] or 0))


def create_app_backup(source, owner, app_id, copy_runner=None, days=APP_BACKUP_TTL_DAYS):
    root = checked_root()
    source = Path(source).expanduser().absolute()
    if source.is_symlink() or not source.is_dir():
        raise ValueError('Application backup source must be a real directory')
    if not _valid_app_id(app_id):
        raise ValueError('Application backup requires a valid bundle or product identifier')
    source_id = _read_bundle_id(source)
    if source_id is not None and source_id != app_id:
        raise ValueError(f'Bundle identifier mismatch: source={source_id}, requested={app_id}')
    if any(item.name == '.git' for item in source.rglob('*')):
        raise ValueError('Application backup source cannot be a source repository')
    lock_path = root / '.app-backups.lock'
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cleanup(apply=True, app_id=app_id)
        _ensure_backup_slot_available(root, app_id)
        source_manifest, source_hash = _tree_manifest(source)
        size_bytes = sum(p.stat().st_size for p in source.rglob('*') if p.is_file() and not p.is_symlink())
        peak_gib = max(0.01, round((size_bytes * 1.2) / (1024 ** 3), 3))
        staging = Path(tempfile.mkdtemp(
            prefix=f"app-backup-{re.sub(r'[^A-Za-z0-9.-]', '-', app_id)}-staging-", dir=root))
        final = None
        try:
            backup_app = staging / source.name
            if copy_runner is None:
                subprocess.run(['/usr/bin/ditto', str(source), str(backup_app)], check=True)
            else:
                copy_result = copy_runner(source, backup_app, peak_gib)
                if isinstance(copy_result, int) and copy_result != 0:
                    raise subprocess.CalledProcessError(copy_result, ['app-backup-copy'])
            backup_id = _read_bundle_id(backup_app)
            if source_id is not None and backup_id != source_id:
                raise ValueError('Copied app bundle identifier did not match the source')
            _, backup_hash = _tree_manifest(backup_app)
            if backup_hash != source_hash:
                raise ValueError('Copied app contents did not match the source backup')
            if backup_app.name.endswith('.app') and os.uname().sysname == 'Darwin':
                subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(backup_app)], check=True)
            created_at = time.time()
            version = None
            info_path = backup_app / 'Contents' / 'Info.plist'
            if info_path.is_file():
                with info_path.open('rb') as f:
                    info = plistlib.load(f)
                version = '.'.join(str(info.get(key, '')) for key in ('CFBundleShortVersionString', 'CFBundleVersion')).strip('.')
            final = root / f"app-backup-{re.sub(r'[^A-Za-z0-9.-]', '-', app_id)}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(created_at))}-{os.getpid()}-{os.urandom(4).hex()}"
            manifest = dict(appId=app_id, sourcePath=str(source), createdAt=created_at,
                            version=version, sourceTreeSha256=source_hash, backupTreeSha256=backup_hash,
                            fileCount=len(source_manifest))
            (staging / 'BACKUP-MANIFEST.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
            os.replace(staging, final)
            # The slot was checked while this lock was held before copying; do not
            # count this newly completed directory as a competing backup.
            receipt = register(final, owner, days, kind=APP_BACKUP_KIND, app_id=app_id)
            retention_cleanup = cleanup(apply=True, app_id=app_id)
            _ensure_backup_slot_available(root, app_id)
            return dict(path=str(final), appId=app_id, owner=owner, version=version,
                        sha256=backup_hash, fileCount=len(source_manifest), expiresAt=receipt['expiresAt'],
                        ttlSeconds=receipt['ttlSeconds'], retentionCleanup=retention_cleanup)
        except Exception:
            if final is None and staging.exists():
                shutil.rmtree(staging)
            raise


def cleanup(apply=False, names=None, limit=100, timeout_seconds=60, app_id=None):
    root = checked_root()
    result = []
    # Bounded work per hourly pass; never inspect arbitrary project/user directories.
    if not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError('cleanup limit must be between 1 and 100')
    if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 300:
        raise ValueError('cleanup timeout must be between 0 and 300 seconds')
    deadline = time.monotonic() + timeout_seconds
    now = time.time()
    backup_prune_reasons = _app_backup_prune_reasons(root, now, app_id)
    for receipt in sorted(root.glob('*.retention.json'))[:limit]:
        if time.monotonic() >= deadline:
            result.append({'name': receipt.name.removesuffix('.retention.json'), 'status': 'preserved-time-budget'})
            break
        if names is not None and receipt.name.removesuffix('.retention.json') not in names:
            continue
        try:
            if receipt.is_symlink():
                continue
            d = json.loads(receipt.read_text())
            name = d['name']
            if not isinstance(name, str) or Path(name).name != name or name in ('.', '..'):
                continue
            try:
                path = _backup_path(root, d)
            except (OSError, ValueError):
                result.append(dict(name=name, status='preserved-backup-path-uncertain'))
                continue
            kind = d.get('kind')
            if receipt.name != name + '.retention.json' or kind not in (DISPOSABLE_KIND, APP_BACKUP_KIND):
                continue
            if kind == APP_BACKUP_KIND and not _valid_app_id(d.get('appId')):
                continue
            if app_id is not None and (kind != APP_BACKUP_KIND or d.get('appId') != app_id):
                continue
            if not math.isfinite(d['expiresAt']) or not math.isfinite(d['ttlSeconds']) or not 0 < d['ttlSeconds'] <= 30*86400:
                continue
            if 'completionStore' in d:
                ledger = json.loads(Path(d['completionStore']).read_text())
                task = ledger.get('tasks', {}).get(d.get('owner'), {})
                if task.get('state') != 'complete' or str(path) not in task.get('disposableOutputs', []):
                    result.append(dict(name=name, status='preserved-task-not-complete'))
                    continue
            backup_reason = backup_prune_reasons.get(name) if kind == APP_BACKUP_KIND else None
            if kind == APP_BACKUP_KIND:
                if backup_reason is None:
                    continue
            elif d['expiresAt'] > now:
                continue
            if not path.exists():
                if apply:
                    receipt.unlink()
                continue
            st = path.lstat()
            if (path.is_symlink() or not path.is_dir() or st.st_ino != d['inode']
                    or (kind != APP_BACKUP_KIND and st.st_dev != d['device'])):
                continue
            # Symlink leaves are safe for rmtree: it unlinks them without traversing targets.
            if any(p.name == '.git' or p.lstat().st_dev != st.st_dev
                   for p in path.rglob('*')):
                continue
            mtimes = max([st.st_mtime] + [p.lstat().st_mtime for p in path.rglob('*')])
            if kind == APP_BACKUP_KIND:
                created_at = _app_backup_created_at(d)
                current_app_id = d.get('appId')
                manifest_matches = (
                    _matches_app_backup_manifest(
                        path, current_app_id, d.get('externalTreeSha256'))
                    if _valid_app_id(current_app_id) else False
                )
                mtime_changed = (
                    created_at is not None and 'externalPath' not in d
                    and mtimes > created_at + 300
                )
                if (created_at is None or not _valid_app_id(current_app_id)
                        or (mtime_changed and current_app_id not in APP_BACKUP_LIMIT_OVERRIDES)
                        or not manifest_matches):
                    result.append(dict(name=name, status='preserved-backup-integrity-uncertain'))
                    continue
            elif mtimes + d['ttlSeconds'] > now:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result.append(dict(name=name, status='preserved-time-budget'))
                break
            usage = subprocess.run(['/usr/sbin/lsof', '+D', str(path)],
                                   capture_output=True, text=True, timeout=min(15, remaining))
            if usage.returncode != 1 or usage.stdout.strip() or usage.stderr.strip():
                result.append(dict(name=name, status='preserved-in-use-or-unknown'))
                continue
            if apply:
                shutil.rmtree(path)
                receipt.unlink()
            result.append(dict(name=name, status='deleted' if apply else 'would-delete',
                               reason=backup_reason if kind == APP_BACKUP_KIND else 'expired'))
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            # Invalid receipts and uncertain ownership fail closed.
            continue
    return result
