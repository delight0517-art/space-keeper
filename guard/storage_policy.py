"""Single source of truth for this Mac's minimum free-space floor."""
import fcntl
import json
import os
from pathlib import Path
import tempfile

POLICY_PATH = Path.home() / '.codex/workflow/storage-policy.json'
DEFAULT_FREE_SPACE_FLOOR_GB = 13.0  # Decimal GB, matching Space Keeper's UI.
GIB = 1024 ** 3


def free_space_floor_gb():
    if not POLICY_PATH.exists():
        return DEFAULT_FREE_SPACE_FLOOR_GB
    try:
        data = json.loads(POLICY_PATH.read_text())
        value = data['freeSpaceFloorGB']
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 10_000:
            raise ValueError
        return float(value)
    except (OSError, KeyError, TypeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f'공통 저장공간 기준 설정을 읽을 수 없습니다: {POLICY_PATH}') from exc


def free_space_floor_bytes():
    return int(free_space_floor_gb() * 1_000_000_000)


def free_space_floor_gib():
    return free_space_floor_bytes() / GIB


def set_free_space_floor_gb(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 10_000:
        raise ValueError('기준 여유 공간은 1~10000GB여야 합니다.')
    POLICY_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = POLICY_PATH.with_suffix('.lock')
    with lock_path.open('a') as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        payload = {'schemaVersion': 1, 'freeSpaceFloorGB': float(value), 'unit': 'decimal-GB'}
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=POLICY_PATH.parent, delete=False) as temp:
            json.dump(payload, temp, ensure_ascii=False, indent=2)
            temp.write('\n')
            name = temp.name
        os.chmod(name, 0o600)
        os.replace(name, POLICY_PATH)
        if free_space_floor_gb() != float(value):
            raise ValueError('공통 저장공간 기준을 다시 읽어 확인하지 못했습니다.')
    return float(value)
