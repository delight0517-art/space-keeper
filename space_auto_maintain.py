#!/usr/bin/env python3
"""Run the same guarded capacity recovery from the existing disk checker."""
import argparse
import json
import sys

import app_version_retention
import steward


def run(*, required_bytes=None):
    state = steward.STATE
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / 'operation.lock').open('a') as lock:
        try:
            steward.acquire_operation_lock(lock)
        except ValueError as error:
            return {'status': 'busy', 'reason': str(error)}
        retired = app_version_retention.retire_pending(state)
        result = (steward.auto_reclaim() if required_bytes is None else
                  steward.auto_reclaim(required_bytes=required_bytes))
        result['appVersionRetirement'] = retired
        steward.save(state / 'automatic-recovery.json', result)
    return {
        **result,
        'freeBeforeGiB': round(result['freeBeforeBytes'] / steward.storage_guard.GIB, 2),
        'freeAfterGiB': round(result['freeAfterBytes'] / steward.storage_guard.GIB, 2),
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--required-bytes', type=int)
    args = parser.parse_args()
    if args.required_bytes is not None and not 0 < args.required_bytes <= 1000 * steward.storage_guard.GIB:
        parser.error('--required-bytes must be positive and at most 1000 GiB')
    _result = run(required_bytes=args.required_bytes)
    print(json.dumps(_result, ensure_ascii=False))
    sys.exit(0)
