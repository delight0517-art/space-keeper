"""Retire exact bundle paths reported by an installer after verified replacement."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
from xml.parsers.expat import ExpatError

import steward
import verified_recovery


def bundle(path):
    path = Path(path)
    if (path.parent not in {Path('/Applications'), Path.home() / 'Applications'}
            or path.resolve(strict=True) != path or not path.is_dir()):
        raise ValueError('Bundle must be a real, direct child of an Applications directory.')
    info = plistlib.loads((path / 'Contents/Info.plist').read_bytes())
    identity = info['CFBundleIdentifier']
    build = info['CFBundleVersion']
    executable = info['CFBundleExecutable']
    if (not re.fullmatch(r'[A-Za-z0-9.-]+', identity)
            or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)*', build)
            or not executable or Path(executable).name != executable):
        raise ValueError('Invalid bundle identity, build or executable.')
    subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(path)],
                   capture_output=True, check=True, timeout=30)
    display = subprocess.run(['/usr/bin/codesign', '-dv', '--verbose=4', str(path)],
                             capture_output=True, text=True, check=True, timeout=15).stderr
    signing = dict(line.split('=', 1) for line in display.splitlines() if '=' in line)
    team, digest = signing.get('TeamIdentifier'), signing.get('CDHash')
    if not team or team == 'not set' or not digest:
        raise ValueError('A verified team signature is required.')
    stat = path.stat()
    return dict(path=str(path), id=identity, build=build, executable=executable,
                team=team, cdhash=digest, device=stat.st_dev, inode=stat.st_ino)


def build_key(bundle_info):
    return tuple(int(part) for part in bundle_info['build'].split('.'))


def check_group(current, rollback, old):
    if len({item['path'] for item in (current, rollback, old)}) != 3:
        raise ValueError('Current, rollback and retirement candidate must be distinct.')
    if len({(item['id'], item['team']) for item in (current, rollback, old)}) != 1:
        raise ValueError('Bundle identifier or signing team differs.')
    if build_key(rollback) > build_key(current) or build_key(old) > build_key(rollback):
        raise ValueError('The candidate is newer than the designated rollback.')
    if build_key(old) == build_key(rollback) and old['cdhash'] != rollback['cdhash']:
        raise ValueError('Equal build numbers with different signatures require review.')


def check_references(candidate):
    path = candidate['path']
    home = Path.home()
    leases = subprocess.run([str(home / '.codex/bin/agent-coord'), 'status', '--json'],
                            capture_output=True, check=True, text=True, timeout=10)
    for lease in json.loads(leases.stdout)['active_leases']:
        paths = lease['paths'] or [lease['workspace']]
        if any(Path(path) == Path(item) or Path(item) in Path(path).parents
               or Path(path) in Path(item).parents for item in paths):
            raise ValueError('An active file lease overlaps this bundle.')
    config = steward.read(home / '.codex/workflow/work-share.json', {})
    tasks = Path(config['root']) / 'tasks'
    if not tasks.is_dir():
        raise ValueError('The task reference directory is unavailable.')
    rg = shutil.which('rg') or '/Applications/ChatGPT.app/Contents/Resources/codex-cli/codex-path/rg'
    escaped = json.dumps(path, ensure_ascii=True)[1:-1]
    references = subprocess.run([rg, '--no-config', '--no-ignore', '--hidden', '-l', '-F',
                                 '-e', path, '-e', escaped, '-g', '*.json', '--', str(tasks)],
                                capture_output=True, text=True, timeout=20)
    if references.returncode not in (0, 1) or references.stderr:
        raise ValueError('Unable to verify task references.')
    for directory in {Path(match).parent for match in references.stdout.splitlines()}:
        # Check every update for a matching task, in timestamp order as written by work-share.
        for update in sorted(directory.glob('*.json'), reverse=True):
            row = json.loads(update.read_text(encoding='utf-8-sig'))
            if not row.get('task') or not row.get('state'):
                continue
            if row['state'] not in ('complete', 'completed', 'cancelled', 'canceled'):
                raise ValueError('A task with a reference to this bundle is still open.')
            break
    for root in (Path.home() / 'Library/LaunchAgents', Path('/Library/LaunchAgents'),
                 Path('/Library/LaunchDaemons')):
        for plist in root.glob('*.plist'):
            try:
                data = plistlib.loads(plist.read_bytes())
            except (OSError, ValueError, plistlib.InvalidFileException, ExpatError):
                if path.encode() in plist.read_bytes():
                    raise ValueError('A service configuration references this bundle.')
                continue
            if path in str(data):
                raise ValueError('A service configuration references this bundle.')
    verified_recovery.unused(path)


def receipt_dir(state):
    directory = state / 'app-version-retirement'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError('The retirement receipt directory must not be a symlink.')
    return directory


def require_running(current):
    exe = str(Path(current['path']) / 'Contents/MacOS' / current['executable'])
    running = subprocess.run(['/usr/sbin/lsof', '-a', '-d', 'txt', '-t', exe],
                             capture_output=True, text=True, timeout=10)
    if running.returncode != 0 or not running.stdout.strip():
        raise ValueError('Verified installation needs a running executable at the current bundle path.')

def register(state, current_path, rollback_path, old_path, *, defer_until_running=False):
    current, rollback, old = map(bundle, (current_path, rollback_path, old_path))
    check_group(current, rollback, old)
    if not defer_until_running:
        require_running(current)
    receipt = receipt_dir(state) / f"{old['device']}-{old['inode']}.json"
    steward.save(receipt, dict(current=current, rollback=rollback, candidate=old, status='pending',
                               requiresRunning=defer_until_running))
    return str(receipt)


def retire_pending(state):
    results = []
    for receipt in sorted(receipt_dir(state).glob('*.json')):
        if receipt.is_symlink():
            continue
        data = steward.read(receipt, {})
        if data.get('status') != 'pending':
            continue
        if len(results) >= 25:
            break
        candidate = data.get('candidate', {}).get('path')
        before = verified_recovery.free_bytes()
        try:
            current, rollback, old = (bundle(data[key]['path']) for key in
                                      ('current', 'rollback', 'candidate'))
            if (current, rollback, old) != (data['current'], data['rollback'], data['candidate']):
                raise ValueError('Bundle identity has changed since installation verification.')
            check_group(current, rollback, old)
            if data.get('requiresRunning'):
                require_running(current)
            check_references(old)
            # Recheck the retirement identity immediately before removing the bundle.
            stat = Path(candidate).lstat()
            if (stat.st_dev, stat.st_ino) != (old['device'], old['inode']):
                raise ValueError('Retirement path changed during verification.')
            shutil.rmtree(candidate)
            data.update(status='retired', freeBeforeBytes=before,
                        freeAfterBytes=verified_recovery.free_bytes())
            steward.save(receipt, data)
            results.append(dict(path=candidate, status='retired', freeBeforeBytes=before,
                                freeAfterBytes=data['freeAfterBytes']))
        except (OSError, ValueError, KeyError, plistlib.InvalidFileException, ExpatError, subprocess.SubprocessError) as exc:
            results.append(dict(path=candidate, status='preserved', reason=str(exc)))
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--current', required=True)
    parser.add_argument('--rollback', required=True)
    parser.add_argument('--retire', required=True)
    args = parser.parse_args()
    steward.STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (steward.STATE / 'operation.lock').open('a') as lock:
        steward.acquire_operation_lock(lock)
        print(register(steward.STATE, args.current, args.rollback, args.retire))
        print(json.dumps(retire_pending(steward.STATE), ensure_ascii=False))
