#!/usr/bin/env python3
"""Space Keeper MCP tools for scheduling a new Codex chat after capacity is ready."""
from __future__ import annotations

import fcntl
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from queue import Empty, Queue
from pathlib import Path

DISK_CLEANUP = Path(__file__).resolve().parent / 'guard'
sys.path.insert(0, str(DISK_CLEANUP))
import storage_guard  # noqa: E402

SERVER_INFO = {'name': 'spacekeeper-agent-wait', 'version': '1.0.0'}
PROTOCOL_VERSION = '2024-11-05'
CONSUMER = 'spacekeeper-agent-chat'
POLL_SECONDS = 20
START_TIMEOUT_SECONDS = 30
TURN_TIMEOUT_SECONDS = 6 * 60 * 60
LOCK_PATH = Path.home() / 'Library/Application Support/StorageGuard/agent-chat-monitor.lock'
CODEX = shutil.which('codex') or '/opt/homebrew/bin/codex'

TOOLS = [
    {
        'name': 'spacekeeper_schedule_new_chat',
        'description': (
            'Schedule one new Codex chat with a saved prompt to run when the requested minimum free space is met. '
            'Use this when a task is blocked on disk capacity. Space Keeper monitors the existing StorageGuard '
            'capacity wait and creates exactly one new Codex thread when ready; that thread inherits configured '
            'MCP tools so its AI agent can inspect current capacity and continue the supplied task. The Codex profile '
            'and app-server CLI must remain available. A single task-scoped monitor continues after this tool returns '
            'and exits when its queue is empty. Do not include credentials or secrets in the prompt.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'title': {'type': 'string', 'minLength': 1, 'maxLength': 120},
                'prompt': {'type': 'string', 'minLength': 1, 'maxLength': 20000},
                'min_free_gib': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 1024},
                'workspace': {'type': 'string', 'description': 'Optional existing directory for the new Codex chat.'},
            },
            'required': ['title', 'prompt', 'min_free_gib'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'spacekeeper_scheduled_chats',
        'description': 'List Space Keeper capacity waits that will create a new Codex chat, including ready/running/completed status and the new thread ID.',
        'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'name': 'spacekeeper_cancel_scheduled_chat',
        'description': 'Cancel a scheduled new Codex chat while it is still waiting. This does not stop a chat that has already started.',
        'inputSchema': {
            'type': 'object',
            'properties': {'id': {'type': 'string', 'minLength': 1, 'maxLength': 64}},
            'required': ['id'],
            'additionalProperties': False,
        },
    },
]


def _state_snapshot():
    path = storage_guard.STATE_DIR / 'state.json'
    try:
        state = json.loads(path.read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _public_wait(wait_id, row):
    agent = row.get('spacekeeperAgentChat') or {}
    return {
        'id': wait_id,
        'title': agent.get('title', row.get('task', '')),
        'task': row.get('task', ''),
        'minFreeGiB': agent.get('minFreeGiB'),
        'requiredGiB': row.get('requiredGiB'),
        'freeGiB': row.get('freeGiB'),
        'capacityState': row.get('state'),
        'chatState': agent.get('state', 'waiting'),
        'threadId': agent.get('threadId'),
        'error': agent.get('error'),
        'createdAt': row.get('createdAt'),
        'readyAt': row.get('readyAt'),
    }


def schedule_new_chat(args):
    title = str(args.get('title', '')).strip()
    prompt = str(args.get('prompt', '')).strip()
    min_free = args.get('min_free_gib')
    if not title or not prompt or len(title) > 120 or len(prompt) > 20000:
        raise ValueError('title과 prompt를 입력하세요. title은 120자, prompt는 20,000자까지 가능합니다.')
    if isinstance(min_free, bool) or not isinstance(min_free, (int, float)) or not math.isfinite(min_free) or not 0 < min_free <= 1024:
        raise ValueError('min_free_gib은 0보다 크고 1024 이하인 숫자여야 합니다.')
    workspace = args.get('workspace')
    if workspace:
        root = Path(str(workspace)).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise ValueError('workspace는 존재하는 폴더여야 합니다.')
        workspace = str(root)

    target = '/System/Volumes/Data'
    floor = storage_guard.storage_policy.free_space_floor_bytes()
    requested_bytes = math.ceil(float(min_free) * storage_guard.GIB)
    peak_bytes = max(1, requested_bytes - floor)
    peak_gib = peak_bytes / storage_guard.GIB
    key = uuid.uuid4().hex
    wait = storage_guard.register_wait(CONSUMER, key, peak_gib, target, title[:120])
    try:
        with storage_guard.locked_state() as state:
            row = state.setdefault('capacityWaits', {}).get(wait['id'])
            if not isinstance(row, dict):
                raise RuntimeError('StorageGuard에 대기 항목을 저장하지 못했습니다.')
            row['spacekeeperAgentChat'] = {
                'title': title,
                'prompt': prompt,
                'workspace': workspace,
                'minFreeGiB': float(min_free),
                'state': 'waiting',
                'createdAt': time.time(),
            }
        result = _public_wait(wait['id'], row)
        result['monitorStarted'] = _ensure_monitor()
        return result
    except Exception:
        storage_guard.cancel_wait(CONSUMER, key)
        raise


def list_scheduled_chats():
    waits = _state_snapshot().get('capacityWaits', {})
    return {'items': [_public_wait(wait_id, row) for wait_id, row in waits.items()
                      if isinstance(row, dict) and row.get('consumer') == CONSUMER]}


def cancel_scheduled_chat(wait_id):
    with storage_guard.locked_state() as state:
        row = state.setdefault('capacityWaits', {}).get(wait_id)
        if not isinstance(row, dict) or row.get('consumer') != CONSUMER:
            return {'removed': False}
        agent = row.get('spacekeeperAgentChat') or {}
        if agent.get('state') not in ('waiting', 'scheduled'):
            raise ValueError('대화 생성이 시작된 항목은 취소할 수 없습니다.')
        state['capacityWaits'].pop(wait_id, None)
    return {'removed': True, 'id': wait_id}


def _update_agent(wait_id, **fields):
    with storage_guard.locked_state() as state:
        row = state.setdefault('capacityWaits', {}).get(wait_id)
        if not isinstance(row, dict):
            return False
        agent = row.setdefault('spacekeeperAgentChat', {})
        agent.update(fields)
        return True


def _rpc(process, messages, pending, request_id, method, params, timeout):
    process.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params}) + '\n')
    process.stdin.flush()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pending:
            message = pending.pop(0)
        else:
            try:
                line = messages.get(timeout=max(0.0, deadline - time.monotonic()))
            except Empty:
                break
            if line is None:
                raise RuntimeError('Codex app-server 연결이 예기치 않게 종료되었습니다.')
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
        if message.get('id') != request_id:
            if message.get('method') == 'turn/completed':
                pending.append(message)
            continue
        if 'error' in message:
            raise RuntimeError(str(message['error'])[:500])
        return message.get('result') or {}
    raise TimeoutError(f'Codex app-server {method} 응답 시간이 초과됐습니다.')


def _wait_for_turn(process, messages, pending, turn_id):
    deadline = time.monotonic() + TURN_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if pending:
            event = pending.pop(0)
        else:
            try:
                line = messages.get(timeout=min(30.0, deadline - time.monotonic()))
            except Empty:
                if process.poll() is not None:
                    raise RuntimeError('Codex app-server가 실행 중 대화를 종료했습니다.')
                continue
            if line is None:
                raise RuntimeError('Codex app-server가 완료 이벤트 전에 종료됐습니다.')
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
        if event.get('method') != 'turn/completed':
            continue
        turn = (event.get('params') or {}).get('turn') or {}
        if not turn_id or turn.get('id') == turn_id:
            return turn
    raise TimeoutError('Codex 새 채팅이 6시간 안에 완료되지 않았습니다.')


def _start_codex_chat(wait_id, row):
    agent = row['spacekeeperAgentChat']
    process = subprocess.Popen(
        [CODEX, 'app-server', '--listen', 'stdio://'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, bufsize=1, start_new_session=True,
    )
    thread_id = None
    messages = Queue()
    pending = []
    def read_messages():
        for line in process.stdout:
            messages.put(line)
        messages.put(None)
    threading.Thread(target=read_messages, daemon=True).start()
    try:
        _rpc(process, messages, pending, 1, 'initialize', {'clientInfo': {
            'name': 'space_keeper', 'title': 'Space Keeper', 'version': SERVER_INFO['version']
        }}, START_TIMEOUT_SECONDS)
        process.stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'initialized', 'params': {}}) + '\n')
        process.stdin.flush()
        params = {'cwd': agent.get('workspace')} if agent.get('workspace') else {}
        created = _rpc(process, messages, pending, 2, 'thread/start', params, START_TIMEOUT_SECONDS)
        thread_id = ((created.get('thread') or {}).get('id'))
        if not thread_id:
            raise RuntimeError('Codex app-server가 새 채팅 ID를 돌려주지 않았습니다.')
        prompt = (
            f'[Space Keeper 예약 작업: {agent["title"]}]\n\n{agent["prompt"]}\n\n'
            'Space Keeper가 지정한 저장 공간 조건 충족을 확인한 뒤 만든 새 Codex 채팅입니다. '
            '시작할 때 Space Keeper의 현재 용량과 이 작업의 최신 체크포인트를 다시 확인하고, '
            '사용 가능한 Space Keeper MCP 도구를 적극 활용하세요. 원래 승인 범위를 지키고, '
            '새로운 외부 쓰기·게시·결제·포맷 권한을 추론하지 마세요.'
        )
        started = _rpc(process, messages, pending, 3, 'turn/start', {
            'threadId': thread_id,
            'input': [{'type': 'text', 'text': prompt}],
        }, START_TIMEOUT_SECONDS)
        turn_id = ((started.get('turn') or {}).get('id'))
        _update_agent(wait_id, state='running', threadId=thread_id,
                      turnId=turn_id, promptStartedAt=time.time())
        result = _wait_for_turn(process, messages, pending, turn_id)
        status = result.get('status', 'unknown')
        _update_agent(wait_id, state='completed' if status == 'completed' else 'failed',
                      threadId=thread_id, turnId=turn_id, completedAt=time.time(),
                      error=None if status == 'completed' else f'Codex turn status: {status}')
    except Exception as exc:
        _update_agent(wait_id, state='failed', threadId=thread_id,
                      error=str(exc)[:500], failedAt=time.time())
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _claim_ready():
    state = _state_snapshot()
    waits = state.get('capacityWaits', {})
    if not isinstance(waits, dict):
        return []
    # Refresh a copy first, avoiding state-file writes on every idle monitor pass.
    storage_guard.refresh_waits(state)
    ready = [key for key, row in state.get('capacityWaits', {}).items()
             if isinstance(row, dict) and row.get('consumer') == CONSUMER
             and row.get('state') == 'ready'
             and (row.get('spacekeeperAgentChat') or {}).get('state') in ('waiting', 'scheduled')]
    claimed = []
    for wait_id in ready:
        with storage_guard.locked_state() as current:
            row = current.setdefault('capacityWaits', {}).get(wait_id)
            if not isinstance(row, dict) or row.get('consumer') != CONSUMER:
                continue
            storage_guard.refresh_waits(current)
            row = current['capacityWaits'].get(wait_id)
            agent = (row or {}).get('spacekeeperAgentChat') or {}
            if row and row.get('state') == 'ready' and agent.get('state') in ('waiting', 'scheduled'):
                agent.update(state='dispatching', readyObservedAt=time.time())
                claimed.append((wait_id, dict(row)))
    return claimed


def _monitor():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock = LOCK_PATH.open('a')
    fcntl.flock(lock, fcntl.LOCK_EX)
    pool = threading.BoundedSemaphore(3)
    while True:
        try:
            before = _state_snapshot()
            active = any(
                isinstance(row, dict) and row.get('consumer') == CONSUMER
                and (row.get('spacekeeperAgentChat') or {}).get('state')
                in ('waiting', 'scheduled', 'dispatching', 'running')
                for row in before.get('capacityWaits', {}).values()
            )
            if not active:
                return
            for wait_id, row in _claim_ready():
                pool.acquire()
                threading.Thread(target=lambda i=wait_id, r=row: _run_releasing(pool, i, r), daemon=True).start()
        except Exception as exc:
            print(f'Space Keeper wait monitor: {exc}', file=sys.stderr, flush=True)
        time.sleep(POLL_SECONDS)


def _ensure_monitor():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock = LOCK_PATH.open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return True
    try:
        child = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--monitor'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        raise
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()
    return child.poll() is None


def _run_releasing(pool, wait_id, row):
    try:
        _start_codex_chat(wait_id, row)
    finally:
        pool.release()


def _call_tool(name, args):
    if name == 'spacekeeper_schedule_new_chat':
        return schedule_new_chat(args)
    if name == 'spacekeeper_scheduled_chats':
        return list_scheduled_chats()
    if name == 'spacekeeper_cancel_scheduled_chat':
        return cancel_scheduled_chat(str(args.get('id', '')))
    raise ValueError(f'Unknown tool: {name}')


def _reply(request_id, result=None, error=None):
    message = {'jsonrpc': '2.0', 'id': request_id}
    if error is None:
        message['result'] = result
    else:
        message['error'] = error
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def main():
    if any(row.get('consumer') == CONSUMER and
           (row.get('spacekeeperAgentChat') or {}).get('state') in ('waiting', 'scheduled')
           for row in _state_snapshot().get('capacityWaits', {}).values() if isinstance(row, dict)):
        _ensure_monitor()
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        request_id = request.get('id')
        method = request.get('method')
        params = request.get('params') or {}
        if method == 'initialize':
            _reply(request_id, {'protocolVersion': PROTOCOL_VERSION, 'capabilities': {'tools': {}},
                                'serverInfo': SERVER_INFO})
        elif method == 'notifications/initialized':
            continue
        elif method == 'tools/list':
            _reply(request_id, {'tools': TOOLS})
        elif method == 'tools/call':
            try:
                result = _call_tool(params.get('name'), params.get('arguments') or {})
                _reply(request_id, {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}],
                                    'isError': False})
            except Exception as exc:
                _reply(request_id, {'content': [{'type': 'text', 'text': f'Error: {exc}'}], 'isError': True})
        elif request_id is not None:
            _reply(request_id, error={'code': -32601, 'message': f'Method not found: {method}'})


if __name__ == '__main__':
    if sys.argv[1:] == ['--monitor']:
        _monitor()
    else:
        main()
