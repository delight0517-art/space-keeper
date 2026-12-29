"""Write a small storage report to the user's own Drive for the phone page (mobile/)."""
import datetime
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile

import steward

FOLDER = 'Space Keeper Mobile'
MAX_PATHS = 30


def build(state_dir=None, home=None, computer=None):
    state = Path(state_dir or steward.STATE)
    home = str(home or Path.home())
    status = steward.capacity_status()
    # Uses the last saved large-path review; publishing never starts a new scan.
    review = steward.read(state / 'paths.json', {})
    rows = []
    for item in review.get('items', [])[:MAX_PATHS]:
        path = str(item.get('path', ''))
        if path.startswith(home + os.sep):
            path = '~' + path[len(home):]
        rows.append({'path': path, 'bytes': item.get('logicalBytes', 0), 'reason': item.get('reason', '')})
    return {'schemaVersion': 1, 'computer': computer or socket.gethostname().split('.')[0],
            'capturedAt': status['capturedAt'], 'freeGB': round(status['freeGB'], 2),
            'goalGB': status['goalGB'], 'pathsObservedAt': review.get('observedAt'), 'largePaths': rows}


def publish():
    if steward.DRIVE_BACKUP_REMOTE not in steward.drive_remotes():
        raise ValueError('Space Keeper 전용 Google Drive 연결이 없습니다. 앱에서 Drive를 먼저 연결하세요.')
    report = build()
    name = 'spacekeeper-report-' + (re.sub(r'[^A-Za-z0-9_-]+', '-', report['computer']) or 'computer') + '.json'
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / name
        source.write_text(json.dumps(report, ensure_ascii=False), encoding='utf-8')
        done = subprocess.run(
            [steward.RCLONE, '--config', str(steward.drive_config()), 'copyto', str(source),
             f'{steward.DRIVE_BACKUP_REMOTE}:{FOLDER}/{name}'],
            capture_output=True, text=True, timeout=120)
    if done.returncode:
        raise ValueError('Drive에 보고서를 올리지 못했습니다. rclone 연결을 확인하세요.')
    return {'status': 'ok', 'file': f'{FOLDER}/{name}', 'paths': len(report['largePaths']),
            'capturedAt': report['capturedAt'], 'publishedAt': datetime.datetime.now().astimezone().isoformat()}
