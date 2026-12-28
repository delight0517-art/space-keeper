#!/usr/bin/env python3
"""MCP (Model Context Protocol) stdio server for Space Steward / Space Keeper."""
import json
import os
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import app_version_retention
import backup_ledger
import build_cache_scanner
import generated_cleanup
import recovery_scan
import space_watchdog
import stale_offload
import steward

SERVER_INFO = {'name': 'space-steward', 'version': '1.0.0'}
PROTOCOL_VERSION = '2024-11-05'

TOOLS = [
    {
        'name': 'space_backup_ledger',
        'description': 'Read Space Keeper backup status, upload and SHA-256 read back one user-selected file, preview verified Trash candidates, or move a previously previewed plan to Finder Trash. Trash requires plan ID, exact manifest revision/hash and confirmed=true; arbitrary paths are never accepted for Trash.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'operation': {'type': 'string', 'enum': ['status', 'register', 'backup', 'preview', 'trash']},
                'source_path': {'type': 'string', 'description': 'Only for backup: exact local file selected by the user.'},
                'plan_id': {'type': 'string'},
                'manifest_revision': {'type': 'integer', 'minimum': 0},
                'manifest_hash': {'type': 'string'},
                'confirmed': {'type': 'boolean', 'default': False},
            },
            'required': ['operation'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_retire_app_version',
        'description': 'Retire one exact superseded Mac app bundle after verifying the running current app, signed rollback and idle candidate.',
        'inputSchema': {
            'type': 'object',
            'properties': {key: {'type': 'string'} for key in ('current', 'rollback', 'retire')},
            'required': ['current', 'rollback', 'retire'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_status',
        'description': 'Get current Mac disk free space, saved goal, safe build peak GiB, and StorageGuard status.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'space_watchdog',
        'description': 'Check emptied-space baselines and detect abnormal storage regrowth or surges.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'space_cleanup_preview',
        'description': 'Preview regeneratable cache cleanup candidates and preservation reasons (read-only).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 20},
                'compiler_only': {'type': 'boolean', 'default': False,
                                  'description': 'Preview Xcode and Gradle compiler caches without a project-wide scan'},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_cleanup_apply',
        'description': 'Safely clean one verified regeneratable cache path from the latest generated-review.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': 'Exact candidate path from space_cleanup_preview'},
                'compiler_only': {'type': 'boolean', 'default': False,
                                  'description': 'Use the compiler-only preview'},
            },
            'required': ['path'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_large_paths',
        'description': 'Inspect large directories under ~/appDev and ~/Documents/Codex.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'refresh': {'type': 'boolean', 'default': False},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 20},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_drill',
        'description': 'Drill down one level into a directory returned by space_large_paths.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string'},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 20},
            },
            'required': ['path'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_recovery_scan',
        'description': 'Scan simulator devices, runtimes, and Google Drive local cache sizes (read-only).',
        'inputSchema': {
            'type': 'object',
            'properties': {'refresh': {'type': 'boolean', 'default': False}},
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_drive_evict',
        'description': 'Safely evict verified local cached copies of synced Google Drive files via NSFileProviderManager (cloud originals remain intact).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': 'Verified Google Drive path or candidate id from space_recovery_scan'},
            },
            'required': ['path'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_stale_offload_scan',
        'description': 'Judge and classify stale closed logs, idle Codex sessions, and large idle media for Google Drive backup vs preservation (read-only).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'active_hours': {'type': 'number', 'minimum': 0, 'default': 72},
                'log_min_mb': {'type': 'number', 'minimum': 1, 'default': 50},
                'codex_days': {'type': 'integer', 'minimum': 1, 'default': 14},
                'media_min_mb': {'type': 'number', 'minimum': 1, 'default': 50},
                'media_days': {'type': 'integer', 'minimum': 1, 'default': 7},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 50},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_stale_offload_apply',
        'description': 'Back up verified stale logs/Codex sessions/media to Google Drive (tar -tzf or byte-compare verified), update AI_RESTORE_INDEX.md, and free local space.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'paths': {'type': 'array', 'items': {'type': 'string'}},
                'max_items': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'default': 10},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_build_caches_scan',
        'description': 'Deep-scan project build caches (build, .build, .dart_tool, Pods, node_modules, .gradle, target, moasis-cargo-target*) and global developer caches (DerivedData, Codex, CocoaPods, Gradle, pnpm) with a 6h active-project guard.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'active_hours': {'type': 'number', 'minimum': 0, 'default': 6},
                'min_mb': {'type': 'number', 'minimum': 0.1, 'default': 1},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200, 'default': 50},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_build_caches_clean',
        'description': 'Safely clean scanned regeneratable project/global build caches (with allowlist, active-project guard, and lsof open-file check) and record freed space in space_watchdog.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'paths': {'type': 'array', 'items': {'type': 'string'}},
                'target_gb': {'type': 'number', 'minimum': 0, 'default': 0},
                'active_hours': {'type': 'number', 'minimum': 0, 'default': 6},
                'max_items': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 50},
                'clean_simulators': {'type': 'boolean', 'default': True},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_backup_scope',
        'description': 'Show or change which home paths the developer-only backup (format-backup --dev) copies, only as the user asks. Also lists git projects outside the scope. Does not run a backup or format anything.',
        'inputSchema': {
            'type': 'object',
            'properties': {'action': {'type': 'string', 'enum': ['show', 'add', 'remove'], 'default': 'show'},
                           'path': {'type': 'string'}},
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_repo_migrate',
        'description': 'Copy GitHub repositories from one of the user\'s accounts to another, originals untouched, with a checklist of what a git copy does not carry (secrets names, Pages, releases, D1/R2/KV data). apply=false is a preview; apply=true only after the user asked for the copy. Needs gh logged in to both accounts.',
        'inputSchema': {
            'type': 'object',
            'properties': {'source': {'type': 'string'}, 'destination': {'type': 'string'},
                           'only': {'type': 'array', 'items': {'type': 'string'}},
                           'apply': {'type': 'boolean', 'default': False}},
            'required': ['source', 'destination'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'space_memory_relieve',
        'description': 'Free RAM before builds: unload idle Ollama models and gracefully quit allowlisted idle apps (Chrome, Cursor, Slack...). Protected apps (Xcode, Antigravity, Terminal, Delete Fix...) are never touched. apply=false is a dry run.',
        'inputSchema': {
            'type': 'object',
            'properties': {'apply': {'type': 'boolean', 'default': False}},
            'additionalProperties': False,
        },
    },
]


def _call_tool(name, args):
    if name == 'space_backup_ledger':
        operation = args['operation']
        steward.STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (steward.STATE / 'operation.lock').open('a') as lock:
            steward.acquire_operation_lock(lock)
            if operation == 'status':
                result = backup_ledger.status(steward.STATE, rclone_config=steward.drive_config())
                return {'revision': result['revision'], 'counts': result['counts'],
                        'reclaimableBytes': result['reclaimableBytes'],
                        'lastReadbackAt': result['lastReadbackAt'],
                        'itemCount': len(result['items']),
                        'items': [{key: row.get(key) for key in ('status', 'sourcePath', 'manifestRevision',
                                  'excludedReason', 'trashEligible', 'trashExcludedReasons', 'sourceSnapshot', 'remote')}
                                  for row in result['items'][:50]]}
            if operation == 'register':
                if not args.get('source_path'):
                    raise ValueError('원장에 기록할 사용자 선택 파일이 필요합니다.')
                return backup_ledger.register(args['source_path'], state_dir=steward.STATE)
            if operation == 'backup':
                if not args.get('source_path') or steward.DRIVE_BACKUP_REMOTE not in steward.drive_remotes():
                    raise ValueError('Space Keeper 전용 Google Drive 연결과 사용자 선택 파일이 필요합니다.')
                drive_state = steward.read(steward.STATE / 'drive.json', {})
                return backup_ledger.add_and_backup(args['source_path'], state_dir=steward.STATE,
                                                    rclone_config=steward.drive_config(),
                                                    drive_path=drive_state.get('path'), upload=steward.drive_upload)
            if operation == 'preview':
                result = backup_ledger.preview(steward.STATE, rclone_config=steward.drive_config())
                result['items'] = [{key: row.get(key) for key in ('path', 'bytes', 'sha256')}
                                   for row in result['items']]
                return result
            if operation != 'trash':
                raise ValueError('지원하지 않는 백업 원장 작업입니다.')
            return backup_ledger.trash(
                steward.STATE, plan_id=args.get('plan_id'), revision=args.get('manifest_revision'),
                manifest_hash=args.get('manifest_hash'), confirmed=args.get('confirmed') is True,
                rclone_config=steward.drive_config())
    if name == 'space_backup_scope':
        import format_backup
        return format_backup.backup_scope(args.get('action', 'show'), args.get('path'))
    if name == 'space_repo_migrate':
        import repo_migrate
        return repo_migrate.migrate(args['source'], args['destination'], only=args.get('only'),
                                    apply=args.get('apply') is True)
    if name == 'space_memory_relieve':
        import memory_relief
        return memory_relief.relieve(apply=bool(args.get('apply', False)))
    if name == 'space_status':
        data = steward.capacity_status()
        return {
            'freeGB': round(float(data.get('freeGB') or 0), 2),
            'goalGB': float(data.get('goalGB') or 0),
            'safePeakGiB': data.get('safePeakGiB'),
            'reservedGiB': data.get('reservedGiB'),
            'reserveGiB': data.get('reserveGiB'),
            'capturedAt': data.get('capturedAt'),
            'issues': data.get('issues', []),
        }
    if name == 'space_retire_app_version':
        steward.STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (steward.STATE / 'operation.lock').open('a') as lock:
            steward.acquire_operation_lock(lock)
            receipt = app_version_retention.register(steward.STATE, args['current'],
                                                     args['rollback'], args['retire'])
            return {'receipt': receipt, 'results': app_version_retention.retire_pending(steward.STATE)}
    if name == 'space_watchdog':
        return space_watchdog.observe(steward.STATE)
    if name == 'space_cleanup_preview':
        limit = int(args.get('limit') or 20)
        if args.get('compiler_only') is True:
            report = steward.compiler_cleanup_preview()
            steward.save(steward.STATE / 'compiler-generated-review.json', report)
        else:
            tasks = steward.task_checkpoints()
            if tasks.get('status') != 'ok':
                raise RuntimeError('현재 작업 목록을 읽지 못했습니다.')
            inventory = generated_cleanup.refresh_inventory([row.get('repo', '') for row in tasks.get('items', [])])
            steward.save(steward.STATE / 'candidate-roots.json', inventory)
            report = generated_cleanup.review(tasks)
            report['inventory'] = inventory
            steward.save(steward.STATE / 'generated-review.json', report)
        return {
            'observedAt': report.get('observedAt'),
            'estimatedBytes': report.get('estimatedBytes', 0),
            'candidateCount': len(report.get('items', [])),
            'items': report.get('items', [])[:limit],
            'preserved': report.get('preserved', [])[:limit],
        }
    if name == 'space_cleanup_apply':
        steward.STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (steward.STATE / 'operation.lock').open('a') as lock:
            steward.acquire_operation_lock(lock)
            target_path = str(args['path'])
            tasks = steward.task_checkpoints()
            if tasks.get('status') != 'ok':
                raise RuntimeError('현재 작업 목록을 읽지 못해 정리하지 않았습니다.')
            filename = 'compiler-generated-review.json' if args.get('compiler_only') is True else 'generated-review.json'
            report = steward.read(steward.STATE / filename, {})
            result = generated_cleanup.apply(target_path, report, tasks)
            steward.invalidate_path_sizes()
            report['items'] = [row for row in report.get('items', []) if row['path'] != target_path]
            report['lastCleanup'] = result
            steward.save(steward.STATE / filename, report)
            space_watchdog.record_emptied(steward.STATE, target_path, reason='MCP 생성 캐시 정리')
            return result
    if name == 'space_large_paths':
        refresh = bool(args.get('refresh', False))
        limit = int(args.get('limit') or 20)
        report = steward.cached_review('paths.json', steward.path_review, refresh=refresh)
        return {
            'status': report.get('status'),
            'observedAt': report.get('observedAt'),
            'reused': report.get('reused', False),
            'items': report.get('items', [])[:limit],
        }
    if name == 'space_drill':
        limit = int(args.get('limit') or 20)
        report = steward.path_drill(str(args['path']))
        steward.save(steward.STATE / 'path-drill.json', report)
        report['items'] = report.get('items', [])[:limit]
        return report
    if name == 'space_recovery_scan':
        refresh = bool(args.get('refresh', False))
        state = steward.STATE / 'recovery-scan.json'
        result = recovery_scan.scan(steward.read(state, None), refresh=refresh)
        steward.save(state, result)
        return result
    if name == 'space_drive_evict':
        plan = recovery_scan.scan_drive_cache()
        result = recovery_scan.evict_drive_cache(
            str(args['path']),
            plan,
            confirmed=True,
            state_dir=steward.STATE,
        )
        steward.invalidate_path_sizes()
        return result
    if name == 'space_stale_offload_scan':
        return stale_offload.scan_stale_offload(
            active_hours=float(args.get('active_hours') if args.get('active_hours') is not None else 72.0),
            log_min_mb=float(args.get('log_min_mb') if args.get('log_min_mb') is not None else 50.0),
            codex_days=int(args.get('codex_days') or 14),
            media_min_mb=float(args.get('media_min_mb') if args.get('media_min_mb') is not None else 50.0),
            media_days=int(args.get('media_days') or 7),
            limit=int(args.get('limit') or 50),
        )
    if name == 'space_stale_offload_apply':
        result = stale_offload.apply_stale_offload(
            paths=args.get('paths'),
            max_items=int(args.get('max_items') or 10),
        )
        steward.invalidate_path_sizes()
        for row in result.get('backedUp', []):
            space_watchdog.record_emptied(steward.STATE, row['path'], reason=f"MCP Google Drive 백업 ({row['judgment']})")
        for row in result.get('deletedDirect', []):
            space_watchdog.record_emptied(steward.STATE, row['path'], reason=f"MCP 백업 불필요 직접 삭제 ({row['judgment']})")
        return result
    if name == 'space_build_caches_scan':
        return build_cache_scanner.scan_build_caches(
            active_hours=float(args.get('active_hours') if args.get('active_hours') is not None else 6.0),
            min_mb=float(args.get('min_mb') if args.get('min_mb') is not None else 1.0),
            limit=int(args.get('limit') or 50),
        )
    if name == 'space_build_caches_clean':
        result = build_cache_scanner.clean_build_caches(
            paths=args.get('paths'),
            target_gb=float(args.get('target_gb') or 0.0),
            active_hours=float(args.get('active_hours') if args.get('active_hours') is not None else 6.0),
            max_items=int(args.get('max_items') or 50),
            clean_simulators=bool(args.get('clean_simulators', True)),
        )
        steward.invalidate_path_sizes()
        for row in result.get('cleaned', []):
            space_watchdog.record_emptied(steward.STATE, row['path'], reason='MCP 빌드/전역 캐시 정리')
        return result
    raise ValueError(f'Unknown tool: {name}')


def _reply(req_id, result=None, error=None):
    msg = {'jsonrpc': '2.0', 'id': req_id}
    if error is not None:
        msg['error'] = error
    else:
        msg['result'] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params') or {}
        if method == 'initialize':
            _reply(req_id, {
                'protocolVersion': PROTOCOL_VERSION,
                'capabilities': {'tools': {}},
                'serverInfo': SERVER_INFO,
            })
        elif method == 'notifications/initialized':
            continue
        elif method == 'tools/list':
            _reply(req_id, {'tools': TOOLS})
        elif method == 'tools/call':
            tool_name = params.get('name')
            tool_args = params.get('arguments') or {}
            try:
                out = _call_tool(tool_name, tool_args)
                _reply(req_id, {
                    'content': [{'type': 'text', 'text': json.dumps(out, ensure_ascii=False, indent=2)}],
                    'isError': False,
                })
            except Exception as exc:
                _reply(req_id, {
                    'content': [{'type': 'text', 'text': f'Error: {exc}'}],
                    'isError': True,
                })
        elif req_id is not None:
            _reply(req_id, error={'code': -32601, 'message': f'Method not found: {method}'})


if __name__ == '__main__':
    main()
