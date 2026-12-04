"""
原生子代理工作进程测试模块
==========================

通过回环地址的 OpenAI SSE 假模型启动真实 Python 子进程，验证派发配置、
权限策略、续聊历史和工作树产出的完整执行链路，不调用外部服务。

主要夹具：
    - local_model: 可记录请求并返回确定性工具调用的本地 HTTP 服务

覆盖范围：
    - 工作目录、模型引用、计划模式与显式拒绝规则实际生效
    - 执行和续聊不修改全局配置，代理不能递归派发或切换父工作树
    - 隔离产出正确保留，续聊重新获取占用，接管后拒绝旧任务继续执行
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from illusion.config.paths import get_config_file_path
from illusion.config.settings import PermissionSettings, Settings, save_settings
from illusion.permissions import PermissionChecker, PermissionMode
from illusion.swarm.agent_executor import AgentSpawnConfig, run_agent_subprocess
from illusion.tasks.manager import BackgroundTaskManager


@pytest.fixture
def local_model():
    """只接受回环 HTTP 请求的 OpenAI SSE 假模型，不调用外部服务。"""
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(request)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            tool_result = any(message.get('role') == 'tool' for message in request['messages'])
            if tool_result:
                choice = {'delta': {'content': 'done locally'}, 'finish_reason': 'stop'}
            else:
                choice = {'delta': {'tool_calls': [{
                    'index': 0, 'id': 'write-result', 'type': 'function',
                    'function': {'name': 'write_file', 'arguments': json.dumps({'file_path': 'result.txt', 'content': 'from child'})},
                }]}, 'finish_reason': 'tool_calls'}
            chunk = {'id': 'local-test', 'object': 'chat.completion.chunk', 'created': 1,
                     'model': request['model'], 'choices': [{'index': 0, **choice}]}
            self.wfile.write(('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n').encode())
            self.wfile.flush()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/v1', requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize('mode,denied', [('full_auto', False), ('plan', False), ('full_auto', True)])
async def test_actual_worker_applies_cwd_policy_and_model(tmp_path, monkeypatch, local_model, mode, denied):
    """真实启动 Python 模块，验证写入、只读和显式 deny，而非只验证传参。"""
    endpoint, requests = local_model
    settings = Settings(model='env_1.model_1', env_1={
        'api_format': 'openai', 'base_url': endpoint, 'api_key': 'test-only',
        'model_1': {'name': 'local-fake-model'},
    }, max_turns=4)
    save_settings(settings)
    config_path = get_config_file_path()
    before = config_path.read_bytes()
    child = tmp_path / 'child with spaces'
    child.mkdir()
    permission = PermissionSettings(mode=PermissionMode(mode), denied_tools=['write_file'] if denied else [])
    checker = PermissionChecker(permission)
    manager = BackgroundTaskManager()
    monkeypatch.setattr('illusion.swarm.agent_executor.get_task_manager', lambda: manager)
    result = await run_agent_subprocess(AgentSpawnConfig(
        name='null', prompt='Write result and report.', cwd=str(child),
        model='env_1.model_1', permission_mode=mode, permissions=checker.agent_policy(),
    ))
    assert result.success, result.error
    record = next(iter(manager._tasks.values()))
    await asyncio.wait_for(asyncio.shield(manager._waiters[record.id]), 45)
    report = manager.read_task_output(record.id)
    assert record.return_code == 0, report
    assert 'done locally' in report
    assert bool((child / 'result.txt').exists()) == (mode == 'full_auto' and not denied)
    assert requests and all(request['model'] == 'local-fake-model' for request in requests)
    tools = {tool['function']['name'] for tool in requests[0]['tools']}
    assert 'agent' not in tools and 'enter_worktree' not in tools
    assert config_path.read_bytes() == before
    if mode == 'plan' or denied:
        result_text = json.dumps(requests[-1]['messages'], ensure_ascii=False)
        assert 'Permission' in result_text or 'denied' in result_text
    if mode == 'full_auto' and not denied:
        await manager.write_to_task(record.id, 'What did you do previously?')
        await asyncio.wait_for(asyncio.shield(manager._waiters[record.id]), 45)
        assert record.return_code == 0, manager.read_task_output(record.id)
        last = requests[-1]['messages']
        assert sum(message['role'] == 'user' for message in last) >= 2
        assert record.metadata['restart_count'] == '1'


async def test_worker_worktree_retention_and_reentry_protects_followup(tmp_path, monkeypatch, local_model):
    """子进程产出被保留，释放 lease 后续聊重获占用；接管后旧任务不得再执行。"""
    import subprocess
    from illusion.swarm.worktree import WorktreeManager, release_worktree, worktree_holder
    endpoint, _ = local_model
    save_settings(Settings(model='env_1.model_1', env_1={
        'api_format': 'openai', 'base_url': endpoint, 'api_key': 'test-only',
        'model_1': {'name': 'local-fake-model'},
    }, max_turns=4))
    repo = tmp_path / 'repo'
    repo.mkdir()
    for args in (['init'], ['config', 'user.name', 'Tests'], ['config', 'user.email', 'test@example.com']):
        subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True)
    (repo / 'base.txt').write_text('base', encoding='utf-8')
    subprocess.run(['git', 'add', 'base.txt'], cwd=repo, check=True, capture_output=True)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, check=True, capture_output=True)
    worktrees = WorktreeManager()
    info = await worktrees.create_worktree(repo, 'worker-output', owner_id='agent:worker')
    manager = BackgroundTaskManager()
    monkeypatch.setattr('illusion.swarm.agent_executor.get_task_manager', lambda: manager)
    policy = PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO)).agent_policy()
    result = await run_agent_subprocess(AgentSpawnConfig(
        name='worker', prompt='Write output', cwd=str(info.path), model='env_1.model_1',
        permission_mode='full_auto', permissions=policy, worktree=info.to_dict(),
    ))
    assert result.success
    record = next(iter(manager._tasks.values()))
    await asyncio.wait_for(asyncio.shield(manager._waiters[record.id]), 45)
    assert record.status == 'completed', manager.read_task_output(record.id)
    assert (info.path / 'result.txt').exists() and worktree_holder(info.path) is None
    assert 'Worktree preserved' in record.result
    await manager.write_to_task(record.id, 'Summarize the result')
    await asyncio.wait_for(asyncio.shield(manager._waiters[record.id]), 45)
    assert record.status == 'completed' and worktree_holder(info.path) is None
    latest = await worktrees.attach_worktree(info.slug, 'user-session')
    release_worktree(latest.path, latest.owner_id)
    with pytest.raises(ValueError, match='changed'):
        await manager.write_to_task(record.id, 'Stale task must not touch retaken work')
    assert (info.path / 'result.txt').read_text() == 'from child'


@pytest.mark.parametrize('target_kind', ['name', 'agent_id', 'task_id'])
async def test_send_message_restores_completed_worker_via_exact_target(tmp_path, monkeypatch, local_model, target_kind):
    from illusion.tools.agent_tool import AgentTool, AgentToolInput
    from illusion.tools.base import ToolExecutionContext, ToolRegistry
    from illusion.tools.send_message_tool import SendMessageTool, SendMessageToolInput
    from illusion.tasks.manager import get_task_manager
    endpoint, requests = local_model
    save_settings(Settings(model='env_1.model_1', env_1={
        'api_format': 'openai', 'base_url': endpoint, 'api_key': 'test-only',
        'model_1': {'name': 'local-fake-model'},
    }, max_turns=4))
    checker = PermissionChecker(PermissionSettings(mode=PermissionMode.FULL_AUTO))
    context = ToolExecutionContext(cwd=tmp_path, metadata={
        'tool_registry': ToolRegistry(), 'permission_checker': checker, 'session_id': 'parent',
    })
    before = get_config_file_path().read_bytes()
    created = await AgentTool().execute(AgentToolInput(description='worker', prompt='write', name='worker', model='env_1.model_1'), context)
    assert not created.is_error, created.output
    manager = get_task_manager()
    record = manager.list_tasks()[0]
    await asyncio.wait_for(asyncio.shield(manager._waiters[record.id]), 45)
    assert record.status == 'completed', manager.read_task_output(record.id)
    target = {'name': 'worker', 'agent_id': record.metadata['agent_id'], 'task_id': record.id}[target_kind]
    other = ToolExecutionContext(cwd=tmp_path, metadata={'session_id': 'other'})
    refused = await SendMessageTool().execute(SendMessageToolInput(to=target, message='must not cross sessions'), other)
    assert refused.is_error
    context.metadata['permission_checker'] = PermissionChecker(PermissionSettings(mode=PermissionMode.PLAN, denied_tools=['write_file']))
    sent = await SendMessageTool().execute(SendMessageToolInput(to=target, message='What did you do?'), context)
    assert not sent.is_error, sent.output
    await asyncio.wait_for(asyncio.shield(manager._waiters[record.id]), 45)
    assert record.status == 'completed', manager.read_task_output(record.id)
    assert sum(message['role'] == 'user' for message in requests[-1]['messages']) >= 2
    assert manager._agent_payloads[record.id]['permission_mode'] == 'plan'
    assert manager._agent_payloads[record.id]['permissions']['settings']['denied_tools'] == ['write_file']
    assert get_config_file_path().read_bytes() == before


async def test_clean_worker_worktree_recreated_at_original_commit(tmp_path):
    import subprocess
    import sys
    from illusion.swarm.worktree import WorktreeManager, worktree_holder
    repo = tmp_path / 'clean-repo'
    repo.mkdir()
    for args in (['init'], ['-c', 'user.name=Tests', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-m', 'base']):
        subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True)
    manager = BackgroundTaskManager()
    worktrees = WorktreeManager()
    info = await worktrees.create_worktree(repo, 'clean-worker', owner_id='agent:clean')
    import shlex
    command = shlex.join([sys.executable, '-c', "import sys; print(sys.stdin.readline())"])
    record = await manager.create_agent_task(prompt='one', description='worker', cwd=info.path, command=command, worktree=info.to_dict())
    await asyncio.wait_for(asyncio.shield(manager._waiters[record.id]), 10)
    assert not info.path.exists()
    subprocess.run(['git', '-c', 'user.name=Tests', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-m', 'new HEAD'], cwd=repo, check=True, capture_output=True)
    await manager.write_to_task(record.id, 'two')
    await asyncio.wait_for(asyncio.shield(manager._waiters[record.id]), 10)
    assert record.status == 'completed', manager.read_task_output(record.id)
    assert not info.path.exists() and worktree_holder(info.path) is None
    assert info.base_commit in manager._tasks[record.id].metadata['retained_worktree']
