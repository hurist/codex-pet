#!/usr/bin/python3
"""Codex lifecycle → local dsh-pet. No model calls or approval decisions."""
import contextlib
import hashlib
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
ROOT = PROJECT / '.local'


def settings():
    try:
        return json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'port': 31870}


@contextlib.contextmanager
def state_lock():
    """Use an OS lock because hooks from different chats run concurrently."""
    with (ROOT / 'state.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0, 2)
            if lock.tell() == 0:
                lock.write(b'0')
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == 'nt':
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
EVENTS = {
    'UserPromptSubmit': 'thinking', 'PreToolUse': 'working',
    'PermissionRequest': 'waiting', 'PostToolUse': 'thinking',
    'PreCompact': 'compact', 'PostCompact': 'thinking',
    'Stop': 'done', 'Interrupt': 'idle', 'SessionEnd': 'idle',
}
PRIORITY = {'thinking': 1, 'result': 2, 'compact': 3, 'working': 4, 'waiting': 5}
TOOL_LABELS = {
    'apply_patch': '编辑文件', 'edit': '编辑文件', 'write': '写入文件',
    'read': '读取文件', 'grep': '搜索文件', 'glob': '查找文件',
    'web_search': '搜索网页', 'web_fetch': '读取网页', 'web__run': '查阅网页',
    'update_plan': '更新计划', 'todo_write': '更新计划',
    'spawn_agent': '启动子代理', 'wait_agent': '等待子代理',
    'ask_user_question': '等待你的回答', 'request_user_input': '等待你的回答',
    'request_user_input_async': '等待你的回答',
}
SHELL_LABELS = {
    'rg': '搜索文件', 'grep': '搜索文件', 'find': '查找文件',
    'cat': '读取文件', 'head': '读取文件', 'tail': '读取文件',
    'ls': '查看目录', 'pwd': '查看当前目录', 'curl': '请求网络资源',
    'git status': '检查 Git 状态', 'git diff': '检查代码改动',
    'git log': '查看提交记录', 'pytest': '运行测试',
    'npm test': '运行测试', 'npm run test': '运行测试',
    'python3 -m unittest': '运行测试', 'python -m unittest': '运行测试',
}


def tool_name(event):
    return str(event.get('tool_name') or '').lower().rsplit('.', 1)[-1].removeprefix('functions__')


def describe_tool(event):
    name = tool_name(event)
    if name in ('bash', 'exec_command', 'shell', 'shell_command', 'terminal'):
        args = event.get('tool_input')
        command = args.get('command', '') if isinstance(args, dict) else ''
        if isinstance(command, str):
            # Only display fixed category labels, never paths, arguments or output.
            command = command.lstrip()
            for prefix, label in SHELL_LABELS.items():
                if command.startswith(prefix) and (len(command) == len(prefix) or command[len(prefix)] in ' \t\r\n;|&'):
                    return label
        return '执行终端命令'
    if name == 'write_stdin':
        return '查看命令进度'
    if name.startswith('mcp__'):
        return '调用连接器'
    return TOOL_LABELS.get(name, '调用工具')


def plan_progress(event):
    if tool_name(event) not in ('update_plan', 'todo_write'):
        return None
    args = event.get('tool_input')
    items = args.get('plan', args.get('todos')) if isinstance(args, dict) else None
    if not isinstance(items, list) or not all(
        isinstance(item, dict) and item.get('status') in ('pending', 'in_progress', 'completed')
        for item in items
    ):
        return None
    return {
        'done': sum(item['status'] == 'completed' for item in items),
        'total': len(items),
        'current': next((index for index, item in enumerate(items, 1)
                         if item['status'] == 'in_progress'), None),
    }


def tool_key(event):
    call_id = event.get('tool_use_id') or event.get('tool_call_id') or event.get('call_id')
    if isinstance(call_id, str) and call_id:
        return hashlib.sha256(call_id.encode()).hexdigest()[:20]
    return None


def elapsed(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    if minutes:
        return f'{minutes} 分 {seconds:02d} 秒'
    return f'{seconds} 秒'


def snapshot(entry, active_count, now):
    phase = entry['phase']
    pending = entry['pending']
    plan = entry.get('plan')
    summary = []
    if plan and plan['total']:
        summary.append(f"计划 {plan['done']}/{plan['total']} 步")
    if entry['calls']:
        summary.append(f"工具返回 {entry['finished']}/{entry['calls']} 次")
    if active_count > 1:
        summary.append(f'{active_count} 个会话进行中')
    if phase == 'waiting':
        title = '等待你的回答' if entry.get('tool') == '等待你的回答' else f"等待确认 · {entry.get('tool', '工具操作')}"
    elif phase == 'working':
        title = f"正在{entry.get('tool', '调用工具')}"
        if len(pending) > 1:
            title += f'（{len(pending)} 项并行）'
    elif phase == 'compact':
        title = '正在整理上下文'
    elif phase == 'done' or phase == 'idle':
        title = {'done': '本轮回复结束', 'idle': '本轮已中断'}[phase]
        summary.append(f"用时 {elapsed(now - entry['started'])}")
    elif phase == 'result':
        title = f"{entry.get('tool', '工具')}已返回 · 继续处理"
    else:
        title = 'Codex 正在思考'
    if plan and plan['current'] and not entry['closed']:
        summary.insert(0, f"第 {plan['current']} 步")
    return {
        'state': 'result' if phase in ('compact', 'done', 'idle') else phase,
        'task': '\n'.join([title, ' · '.join(summary)]).rstrip(),
        'ended': entry['closed'],
    }


def transition(state, event, now):
    """Keep concurrent turns separate; late events cannot revive a closed turn."""
    name = event.get('hook_event_name')
    if name not in EVENTS:
        return None
    session = str(event.get('session_id', 'unknown'))
    key = hashlib.sha256(session.encode()).hexdigest()[:20]
    turn = str(event.get('turn_id') or 'session')
    sessions = state.setdefault('sessions', {})
    # Expire abandoned sessions so a killed Codex cannot pin the pet forever.
    sessions = {k: v for k, v in sessions.items() if now - v['at'] < 3600}
    state['sessions'] = sessions
    old = sessions.get(key)
    terminal = name in ('Stop', 'Interrupt', 'SessionEnd')
    if name == 'SessionEnd' and (not old or old['closed']):
        return None
    # Older hook payloads omit turn_id and reuse "session" for successive prompts.
    if old and old['turn'] == turn and old['closed'] and (name != 'UserPromptSubmit' or turn != 'session'):
        return None
    if old and old['turn'] != turn and terminal and name != 'SessionEnd':
        return None
    if name == 'Stop' and event.get('stop_hook_active'):
        return None
    entry = {
        'started': now, 'calls': 0, 'finished': 0, 'pending': [], 'completed_ids': [],
    }
    if old and (old['turn'] == turn or name == 'SessionEnd') and name != 'UserPromptSubmit':
        entry.update(old)
    phase = EVENTS[name]
    if name in ('PreToolUse', 'PostToolUse', 'PermissionRequest'):
        tool = describe_tool(event)
        call_id = tool_key(event)
        kind = hashlib.sha256(tool_name(event).encode()).hexdigest()[:20]
        pending = entry['pending']
        completed_ids = entry['completed_ids']
        if call_id and call_id in completed_ids:
            return None
        index = next((index for index, item in enumerate(pending)
                      if item['id'] == call_id and (call_id or item['kind'] == kind)), None)
        if name == 'PreToolUse':
            if not call_id or index is None:
                entry['calls'] += 1
                pending.append({'id': call_id, 'kind': kind, 'label': tool,
                                'waiting': tool == '等待你的回答'})
        elif name == 'PostToolUse':
            if index is None:
                # A session may already be running when the hooks are loaded.
                entry['calls'] += 1
            else:
                tool = pending.pop(index)['label']
            entry['finished'] += 1
            if call_id:
                entry['completed_ids'] = (completed_ids + [call_id])[-128:]
            plan = plan_progress(event)
            if plan is not None:
                entry['plan'] = plan
            phase = 'result'
        if name == 'PermissionRequest' and index is not None:
            pending[index]['waiting'] = True
        if pending:
            waiting = next((item for item in pending if item['waiting']), None)
            phase = 'waiting' if waiting or name == 'PermissionRequest' else 'working'
            if name != 'PermissionRequest' or waiting:
                tool = (waiting or pending[-1])['label']
        entry['tool'] = tool
    entry.update(turn=turn, phase=phase, closed=terminal, at=now)
    sessions[key] = entry
    active = [value for value in sessions.values() if not value['closed']]
    chosen = max(active, key=lambda value: (PRIORITY[value['phase']], value['at']), default=entry)
    # State files from earlier versions lack the counters above.
    chosen = dict({'pending': [], 'started': chosen['at'], 'finished': 0, 'calls': 0}, **chosen)
    return snapshot(chosen, len(active), now)


def post(route, body):
    port = int(settings()['port'])
    if not 1024 <= port <= 65535:
        raise ValueError('Invalid local port')
    request = urllib.request.Request(
        f'http://127.0.0.1:{port}/dsh-pet-7340/{route}?pet=main',
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={'Content-Type': 'application/json'}, method='POST')
    # Ignore proxy settings: lifecycle data stays on loopback.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=0.35) as response:
        result = json.load(response)
    if result.get('ok') is not True:
        raise RuntimeError(result.get('reason', 'pet rejected request'))


def handle(event):
    ROOT.mkdir(parents=True, exist_ok=True)
    with state_lock():
        path = ROOT / 'state.json'
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            state = {}
        now = time.time()
        status = transition(state, event, now)
        record = {'time': now, 'event': event.get('hook_event_name'), 'phase': status and status['state']}
        if status:
            try:
                post('codex-progress', status)
                record['delivered'] = True
            except Exception as error:
                record.update(delivered=False, error=type(error).__name__)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
        # No prompts, tool arguments, or assistant responses are stored here.
        log = ROOT / 'events.jsonl'
        if log.exists() and log.stat().st_size > 1_000_000:
            log.replace(ROOT / 'events.previous.jsonl')
        with log.open('a', encoding='utf-8') as output:
            output.write(json.dumps(record, ensure_ascii=False) + '\n')


if __name__ == '__main__':
    try:
        handle(json.loads(sys.stdin.buffer.read(1_048_576)))
    except Exception:
        pass
    # Empty stdout and exit 0: never change model context or approval behavior.
    sys.exit(0)
