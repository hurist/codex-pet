import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('bridge', Path(__file__).with_name('bridge.py'))
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def event(name, session='one', turn='turn-one', **extra):
    return dict(hook_event_name=name, session_id=session, turn_id=turn, **extra)


class LifecycleTests(unittest.TestCase):
    def test_stop_keeps_other_chat_working(self):
        state = {}
        bridge.transition(state, event('UserPromptSubmit'), 1)
        bridge.transition(state, event('PreToolUse', session='two'), 2)
        self.assertEqual(bridge.transition(state, event('Stop'), 3)['state'], 'working')

    def test_closed_turn_cannot_be_revived(self):
        state = {}
        bridge.transition(state, event('Stop'), 1)
        self.assertIsNone(bridge.transition(state, event('PreToolUse'), 2))

    def test_old_stop_does_not_close_new_turn(self):
        state = {}
        bridge.transition(state, event('UserPromptSubmit', turn='new'), 2)
        self.assertIsNone(bridge.transition(state, event('Stop', turn='old'), 3))
        self.assertFalse(next(iter(state['sessions'].values()))['closed'])

    def test_continuation_stop_is_not_completion(self):
        self.assertIsNone(bridge.transition({}, event('Stop', stop_hook_active=True), 1))

    def test_parallel_tools_keep_waiting_till_approved_tool_returns(self):
        state = {}
        shell = {'tool_name': 'Bash', 'tool_use_id': 'shell',
                 'tool_input': {'command': 'git status /private/path'}}
        edit = {'tool_name': 'apply_patch', 'tool_use_id': 'edit'}
        bridge.transition(state, event('PreToolUse', **shell), 1)
        bridge.transition(state, event('PermissionRequest', **shell), 2)
        multiple = bridge.transition(state, event('PreToolUse', **edit), 3)
        self.assertEqual(multiple['state'], 'waiting')
        waiting = bridge.transition(state, event('PostToolUse', **edit), 4)
        self.assertIn('等待确认 · 检查 Git 状态\n工具返回 1/2 次', waiting['task'])
        self.assertIsNone(bridge.transition(state, event('PostToolUse', **edit), 5))
        result = bridge.transition(state, event('PostToolUse', **shell), 6)
        self.assertIn('工具返回 2/2 次', result['task'])
        self.assertNotIn('/private/path', json.dumps(state))

    def test_plan_progress_and_completion_with_legacy_turn_id(self):
        state = {}
        bridge.transition(state, event('UserPromptSubmit', turn=None), 1)
        plan = dict(tool_name='update_plan', tool_input={'plan': [
            {'step': 'PRIVATE', 'status': 'completed'},
            {'step': 'PRIVATE', 'status': 'in_progress'},
        ]})
        progress = bridge.transition(state, event('PostToolUse', turn=None, **plan), 2)
        self.assertIn('第 2 步 · 计划 1/2 步', progress['task'])
        done = bridge.transition(state, event('Stop', turn=None), 9)
        self.assertTrue(done['ended'])
        self.assertIn('本轮回复结束', done['task'])
        self.assertIn('用时 8 秒', done['task'])
        self.assertIsNone(bridge.transition(state, event('SessionEnd', turn=None), 10))
        self.assertNotIn('PRIVATE', json.dumps(state))
        new = bridge.transition(state, event('UserPromptSubmit', turn=None), 11)
        self.assertEqual(new['task'], 'Codex 正在思考')

    def test_offline_pet_records_failure_and_keeps_retry_possible(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(bridge, 'ROOT', Path(temp)), patch.object(bridge, 'post', side_effect=TimeoutError):
                bridge.handle(event('UserPromptSubmit', prompt='PRIVATE'))
            state = json.loads((Path(temp) / 'state.json').read_text())
            log = (Path(temp) / 'events.jsonl').read_text()
            self.assertNotIn('last', state)
            self.assertNotIn('PRIVATE', log)
            self.assertFalse(json.loads(log)['delivered'])


if __name__ == '__main__':
    unittest.main()
