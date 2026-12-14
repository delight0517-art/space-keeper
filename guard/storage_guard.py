#!/usr/bin/env python3
"""Bounded disk checks and reserved build budgets. Never deletes project or app data."""
import artifact_retention
import storage_policy
import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager

GIB = 1024 ** 3
SPACE_KEEPER_RECOVERY = Path.home() / (
    "Documents/Codex/2026-10-20/new-chat-3/space-steward/space_auto_maintain.py")
STATE_DIR = Path.home() / 'Library/Application Support/StorageGuard'
CANDIDATES = Path.home() / 'Library/Application Support/M-Oasis/QA-Candidates'


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
            name = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


@contextmanager
def locked_state(directory=STATE_DIR):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'guard.lock').open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        state_file = directory / 'state.json'
        # Corrupt reservation state must fail closed rather than erase active budgets.
        state = json.loads(state_file.read_text()) if state_file.exists() else {}
        yield state
        atomic_json(state_file, state)


def live_reservations(state):
    live = {}
    for key, value in state.get('reservations', {}).items():
        try:
            os.kill(int(value['pid']), 0)
            live[key] = value
        except ProcessLookupError:
            pass
        except PermissionError:
            live[key] = value
    return live


def budget(free, peak_gib, reserved=0, *, minimum_reserve=0):
    if not math.isfinite(peak_gib) or peak_gib < 0:
        raise ValueError('peak-gib must be a finite nonnegative number')
    reserve_bytes = max(minimum_reserve, storage_policy.free_space_floor_bytes())
    reserve_gib = reserve_bytes / GIB
    needed = math.ceil(peak_gib * GIB) + reserved + reserve_bytes
    return {'ok': free >= needed, 'freeGiB': round(free / GIB, 2),
            'peakGiB': peak_gib, 'reservedGiB': round(reserved / GIB, 2),
            'requiredGiB': round(needed / GIB, 2), 'reserveGiB': reserve_gib}


def available_peak_gib(free, reserved=0):
    return round(max(0, free - reserved - storage_policy.free_space_floor_bytes()) / GIB, 2)


def wait_id(consumer, key):
    if not consumer or len(consumer) > 80 or not key or len(key) > 4096:
        raise ValueError('capacity wait requires a bounded consumer and key')
    return hashlib.sha256((consumer + '\n' + key).encode()).hexdigest()


def refresh_waits(state):
    live = live_reservations(state)
    for row in state.get('capacityWaits', {}).values():
        try:
            target = Path(row['target']).resolve(strict=True)
            reserved = sum(v['bytes'] for v in live.values() if v['device'] == target.stat().st_dev)
            result = budget(shutil.disk_usage(target).free, row['peakGiB'], reserved)
            ready = result['ok']
            if ready and row.get('state') != 'ready':
                row['readyAt'] = time.time()
            row.update(state='ready' if ready else 'waiting', requiredGiB=result['requiredGiB'], freeGiB=result['freeGiB'])
            row.pop('error', None)
        except (OSError, ValueError) as exc:
            row.update(state='waiting', error=str(exc)[:240])


def register_wait(consumer, key, peak, target, task, directory=STATE_DIR):
    budget(0, peak)
    if peak <= 0:
        raise ValueError('capacity wait requires a positive peak')
    target = str(Path(target).expanduser().resolve(strict=True))
    identity = wait_id(consumer, key)
    with locked_state(directory) as state:
        waits = state.setdefault('capacityWaits', {})
        if identity not in waits and len(waits) >= 100:
            raise ValueError('capacity wait queue is full; cancel obsolete waits first')
        waits[identity] = dict(consumer=consumer, key=key, task=task[:120], target=target,
                               peakGiB=peak, state='waiting', createdAt=time.time())
        refresh_waits(state)
        result = dict(id=identity, **waits[identity])
    return result


def cancel_wait(consumer, key, directory=STATE_DIR):
    with locked_state(directory) as state:
        removed = state.setdefault('capacityWaits', {}).pop(wait_id(consumer, key), None)
    return {'removed': removed is not None}


def candidate_count(directory):
    if not directory.exists():
        return 0
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('candidate directory must be a real directory')
    return sum(p.name.endswith(('.app', '.candidate-pending')) for p in directory.iterdir())


def assessment(free, count, previous_free=None):
    reserve_gib = storage_policy.free_space_floor_gib()
    reserve_bytes = storage_policy.free_space_floor_bytes()
    issues = []
    severity = 'critical' if free < 15 * GIB else 'warning' if free < 25 * GIB else 'ok'
    if severity != 'ok':
        issues.append('여유 공간 %.1fGiB. 큰 빌드는 예상 사용량과 %.2fGiB 여유를 확보한 뒤 진행하세요.' % (free / GIB, reserve_gib))
    if free < reserve_bytes:
        issues.append('%.2fGiB 공통 안전 여유선 아래입니다. 저장공간을 쓰는 새 작업을 시작하지 말고 진행 중인 빌드·다운로드를 확인하세요.' % reserve_gib)
    if count >= 4:
        issues.append('M-Oasis 후보 앱 %d개. 새 후보 생성 전에 이전 후보의 사용·복구 필요 여부를 확인하세요.' % count)
    if previous_free is not None and previous_free - free >= 5 * GIB:
        issues.append('지난 검사 이후 여유 공간이 5GiB 이상 줄었습니다. 진행 중인 빌드·다운로드를 확인하세요.')
    if issues and severity == 'ok':
        severity = 'warning'
    return severity, issues


def notification_signature(severity, free, count, previous_free=None):
    reserve_bytes = storage_policy.free_space_floor_bytes()
    return '|'.join(part for part in (
        severity,
        'reserve-breach' if free < reserve_bytes else '',
        'candidate-limit' if count >= 4 else '',
        'rapid-drop' if previous_free is not None and previous_free - free >= 5 * GIB else '') if part)


def notify(body):
    # No sound name, speech, volume changes, or repeated auth handoffs.
    script = 'on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run'
    r = subprocess.run(['/usr/bin/osascript', '-e', script, 'Mac 저장 공간', body],
                       capture_output=True, timeout=10)
    return r.returncode == 0


def check(send=False, directory=STATE_DIR):
    expired = artifact_retention.cleanup(apply=True)
    free = shutil.disk_usage('/System/Volumes/Data').free
    count = candidate_count(CANDIDATES)
    with locked_state(directory) as state:
        severity, issues = assessment(free, count, state.get('freeBytes'))
        previous_free = state.get('freeBytes')
        signature = notification_signature(severity, free, count, previous_free)
        now = time.time()
        due = (signature != state.get('notificationSignature') or now - state.get('notifiedAt', 0) >= 21600)
        sent = False
        if send and issues and due:
            sent = notify('\n'.join(issues))
            if sent:
                state.update(notificationSignature=signature, notifiedAt=now)
        state.update(checkedAt=now, freeBytes=free, candidateCount=count,
                     severity=severity, issues=issues, reservations=live_reservations(state))
        state['retentionHistory'] = (state.get('retentionHistory', []) +
                                     [dict(item, checkedAt=now) for item in expired])[-100:]
        refresh_waits(state)
        result = {'severity': severity, 'freeBytes': free, 'freeGiB': round(free/GIB, 2),
                  'candidateCount': count, 'issues': issues, 'notificationAccepted': sent,
                  'expiredArtifacts': expired}
    return result


def acquire(peak, target, directory=STATE_DIR, task=None, *, minimum_reserve=0):
    volume = Path(target).expanduser().resolve(strict=True)
    failure = None
    with locked_state(directory) as state:
        live = live_reservations(state)
        # Each reservation names its target volume; do not charge unrelated disks.
        device = volume.stat().st_dev
        volume_reservations = [v for v in live.values() if v['device'] == device]
        reserved = sum(v['bytes'] for v in volume_reservations)
        free_before = shutil.disk_usage(volume).free
        result = budget(free_before, peak, reserved, minimum_reserve=minimum_reserve)
        if not result['ok']:
            cleanup_result = []
            cleanup_error = ''
            try:
                cleanup_result = artifact_retention.cleanup(apply=True, limit=10, timeout_seconds=10)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                cleanup_error = str(exc)[:240]
            free_after = shutil.disk_usage(volume).free
            result = budget(free_after, peak, reserved, minimum_reserve=minimum_reserve)
            event = {
                'at': time.time(), 'task': (task or 'unlabelled')[:120],
                'requestedPeakGiB': peak, 'freeBeforeGiB': round(free_before/GIB, 2),
                'freeAfterGiB': round(free_after/GIB, 2),
                'requiredGiB': result['requiredGiB'],
                'shortfallGiB': round(max(0, result['requiredGiB']-result['freeGiB']), 2),
                'observedChangeGiB': round((free_after-free_before)/GIB, 2),
                'deletedCount': sum(row.get('status') == 'deleted' for row in cleanup_result),
                'preservedCount': sum(row.get('status', '').startswith('preserved-') for row in cleanup_result),
                'cleanupError': cleanup_error,
                'outcome': 'recovered' if result['ok'] else 'blocked'
            }
            state['capacityRecoveryHistory'] = (state.get('capacityRecoveryHistory', []) + [event])[-50:]
            if not result['ok']:
                result.update(
                    autoCleanupAttempted=True,
                    deletedExpiredOutputs=event['deletedCount'],
                    cleanupError=cleanup_error or None,
                    shortfallGiB=round(max(0, result['requiredGiB']-result['freeGiB']), 2))
                failure = '용량 부족: ' + json.dumps(result, ensure_ascii=False)
        if failure is None:
            key = uuid.uuid4().hex
            live[key] = {'pid': os.getpid(), 'bytes': math.ceil(peak * GIB), 'device': device,
                         'createdAt': time.time()}
            state['reservations'] = live
    if failure:
        raise ValueError(failure)
    return key, result


def release(key, directory=STATE_DIR):
    with locked_state(directory) as state:
        state.setdefault('reservations', {}).pop(key, None)
        refresh_waits(state)


def run_budgeted(peak, target, command, directory=STATE_DIR, task=None, *, minimum_reserve=0):
    if peak <= 0 or not command:
        raise ValueError('run requires a positive --peak-gib and a command after --')
    key, result = acquire(peak, target, directory, task=task, minimum_reserve=minimum_reserve)
    child = None
    started = time.time()
    lowest_free = result['freeGiB'] * GIB
    handlers = {}
    try:
        print(json.dumps(result), flush=True)
        child_env = os.environ.copy()
        child_env['SAFE_BUILD_ACTIVE'] = '1'
        child = subprocess.Popen(command, start_new_session=True, env=child_env)
        def forward(sig, _frame):
            if child.poll() is None:
                os.killpg(child.pid, sig)
        for sig in (signal.SIGTERM, signal.SIGINT):
            handlers[sig] = signal.signal(sig, forward)
        while child.poll() is None:
            current_free = shutil.disk_usage(target).free
            lowest_free = min(lowest_free, current_free)
            reserve_bytes = max(minimum_reserve, storage_policy.free_space_floor_bytes())
            reserve_gib = reserve_bytes / GIB
            if current_free < reserve_bytes:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
                notify('빌드를 중단했습니다. %.3gGiB 여유 공간 아래로 내려갔습니다. 부분 산출물을 확인하세요.' % reserve_gib)
                return 3
            time.sleep(1)
        return child.returncode
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        if child is not None and child.poll() is None:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
        release(key, directory)
        if child is not None:
            # Global free-space deltas include concurrent writers; do not claim per-process attribution.
            free_after = shutil.disk_usage(target).free
            lowest_free = min(lowest_free, free_after)
            entry = dict(id=key, task=(task or 'unlabelled')[:120], executable=Path(command[0]).name,
                         startedAt=started, finishedAt=time.time(), peakGiB=peak,
                         freeBeforeGiB=result['freeGiB'], freeAfterGiB=round(free_after/GIB, 2),
                         observedVolumePeakGiB=round(max(0, result['freeGiB']-lowest_free/GIB), 2),
                         exitCode=child.returncode)
            with locked_state(directory) as state:
                state['operationHistory'] = (state.get('operationHistory', []) + [entry])[-100:]


def recover_build_headroom(peak, target):
    """Ask Space Keeper once, without holding StorageGuard's reservation lock."""
    volume = Path(target).expanduser().resolve(strict=True)
    if not math.isfinite(peak) or peak < 0:
        raise ValueError('peak-gib must be a finite nonnegative number')
    device = volume.stat().st_dev
    if device != Path('/System/Volumes/Data').stat().st_dev:
        return
    with locked_state() as state:
        reserved = sum(item['bytes'] for item in live_reservations(state).values()
                       if item['device'] == device)
    required = (math.ceil(peak * GIB) + reserved
                + storage_policy.free_space_floor_bytes())
    if shutil.disk_usage(volume).free >= required:
        return
    try:
        completed = subprocess.run(
            ['/usr/bin/python3', '-B', str(SPACE_KEEPER_RECOVERY),
             '--required-bytes', str(required)], capture_output=True, text=True,
            check=True, timeout=90)
        report = json.loads(completed.stdout)
        print(json.dumps({'spaceKeeperRecovery': report}, ensure_ascii=False),
              file=sys.stderr, flush=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({'spaceKeeperRecovery': {'status': 'unavailable',
                         'reason': str(exc)[:240]}}, ensure_ascii=False),
              file=sys.stderr, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    c = sub.add_parser('check'); c.add_argument('--notify', action='store_true')
    for name in ('preflight', 'run'):
        p = sub.add_parser(name)
        p.add_argument('--peak-gib', type=float, required=True)
        p.add_argument('--target', default='/System/Volumes/Data')
        p.add_argument('--task', help='Non-secret task/product label for storage attribution')
        if name == 'run':
            p.add_argument('command', nargs=argparse.REMAINDER)
    p = sub.add_parser('register-artifact')
    p.add_argument('path'); p.add_argument('--owner', required=True)
    p.add_argument('--days', type=float, default=7)
    p = sub.add_parser('app-backup-create')
    p.add_argument('source')
    p.add_argument('--app-id', required=True)
    p.add_argument('--owner', required=True)
    p.add_argument('--target', default='/System/Volumes/Data')
    p = sub.add_parser('app-backup-register')
    p.add_argument('path')
    p.add_argument('--app-id', required=True)
    p.add_argument('--owner', required=True)
    p = sub.add_parser('app-backup-adopt')
    p.add_argument('path', help='Existing archived .app under ~/Documents/Codex; enrolled in place')
    p.add_argument('--app-id', required=True)
    p.add_argument('--owner', required=True)
    p = sub.add_parser('app-backup-list')
    p.add_argument('--app-id')
    p = sub.add_parser('app-backup-health')
    p.add_argument('name')
    p.add_argument('--app-id', required=True)
    p.add_argument('--status', choices=('verified', 'failed', 'unknown'), required=True)
    p.add_argument('--evidence', default='', help='Short non-secret verification locator')
    p = sub.add_parser('app-backup-anchor')
    p.add_argument('name')
    p.add_argument('--app-id', required=True)
    p = sub.add_parser('cleanup-artifacts')
    p.add_argument('--apply', action='store_true')
    p.add_argument('--app-id', help='Limit cleanup to registered backups for one app ID')
    for name in ('wait-register', 'wait-cancel'):
        p = sub.add_parser(name)
        p.add_argument('--consumer', required=True)
        p.add_argument('--key', required=True)
        if name == 'wait-register':
            p.add_argument('--peak-gib', type=float, required=True)
            p.add_argument('--target', required=True)
            p.add_argument('--task', required=True)
    args = parser.parse_args()
    try:
        if args.action == 'wait-register':
            result = register_wait(args.consumer, args.key, args.peak_gib, args.target, args.task)
        elif args.action == 'wait-cancel':
            result = cancel_wait(args.consumer, args.key)
        elif args.action == 'register-artifact':
            result = artifact_retention.register(args.path, args.owner, args.days)
        elif args.action == 'app-backup-create':
            def copy_runner(source, destination, peak_gib):
                return run_budgeted(peak_gib, args.target,
                                    ['/usr/bin/ditto', str(source), str(destination)],
                                    task='app-backup-' + args.app_id)
            result = artifact_retention.create_app_backup(
                args.source, args.owner, args.app_id, copy_runner=copy_runner)
        elif args.action == 'app-backup-register':
            result = artifact_retention.register_app_backup(args.path, args.owner, args.app_id)
        elif args.action == 'app-backup-adopt':
            result = artifact_retention.adopt_app_backup(args.path, args.owner, args.app_id)
        elif args.action == 'app-backup-list':
            result = artifact_retention.list_app_backups(args.app_id)
        elif args.action == 'app-backup-health':
            result = artifact_retention.set_app_backup_health(
                args.name, args.app_id, args.status, args.evidence)
        elif args.action == 'app-backup-anchor':
            result = artifact_retention.set_app_backup_anchor(args.name, args.app_id)
        elif args.action == 'cleanup-artifacts':
            result = artifact_retention.cleanup(args.apply, app_id=args.app_id)
            if args.apply:
                with locked_state() as state:
                    refresh_waits(state)
        elif args.action == 'check':
            result = check(args.notify)
        elif args.action == 'run':
            command = args.command[1:] if args.command[:1] == ['--'] else args.command
            if args.peak_gib > 0 and command:
                recover_build_headroom(args.peak_gib, args.target)
            return run_budgeted(args.peak_gib, args.target, command, task=args.task)
        else:
            recover_build_headroom(args.peak_gib, args.target)
            key, result = acquire(args.peak_gib, args.target, task=args.task)
            release(key)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as e:
        print(json.dumps({'ok': False, 'error': str(e)}, ensure_ascii=False))
        return 3


if __name__ == '__main__':
    raise SystemExit(main())
