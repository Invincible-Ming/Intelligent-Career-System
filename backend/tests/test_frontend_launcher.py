"""Frontend mode switches must not restart backend jobs or kill manual services."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deploy import local_stack as launcher  # noqa: E402


def test_npm_title_change_preserves_process_identity():
    prefix = 'Fri Nov 13 13:57:12 2026 '
    assert launcher.normalized_identity(prefix + '/usr/bin/env node /Users/demo/.local/bin/npm run dev') == launcher.normalized_identity(prefix + 'npm run dev ')
    assert launcher.normalized_identity(prefix + 'npm run preview') != launcher.normalized_identity(prefix + 'npm run dev')


@pytest.mark.parametrize('development', [True, False])
def test_frontend_mode_switch(monkeypatch, tmp_path, development):
    root = tmp_path
    (root / 'frontend/node_modules').mkdir(parents=True)
    (root / 'frontend/package-lock.json').write_text('{}')
    (root / 'frontend/node_modules/.package-lock.json').write_text('{}')
    monkeypatch.setattr(launcher, 'ROOT', root)
    monkeypatch.setattr(launcher.shutil, 'which', lambda name: '/bin/' + name)
    monkeypatch.setattr(launcher, 'port_open', lambda _: False)
    monkeypatch.setattr(launcher, 'owned_alive', lambda r: bool(r and r.get('managed')))
    commands, stopped = [], []
    state = {'services': {'frontend': {'managed': True, 'framework': 'vue',
                                      'mode': 'preview' if development else 'dev'}}}
    def stop(name):
        stopped.append(name)
        state['services'].pop(name)
    def ensure(name, command, *_):
        commands.append(command)
        state['services'][name] = {'managed': True}
    stack = SimpleNamespace(state=state, stop_service=stop, wait_port_free=lambda _: None,
                            ensure=ensure, run=lambda command, _: commands.append(command), save=lambda: None)
    launcher.Stack.start_frontend(stack, auto_reload=development)
    assert stopped == ['frontend']
    expected = [str(Path('/bin/node').resolve()), str(root / 'frontend/node_modules/vite/bin/vite.js')]
    if not development:
        expected.append('preview')
    expected.extend(['--host', '127.0.0.1', '--port', '8501', '--strictPort'])
    assert commands[-1] == expected
    assert commands[-1][0] != '/bin/npm'
    assert any('build' in c for c in commands) is not development
    assert state['services']['frontend']['mode'] == ('dev' if development else 'preview')
    assert state['services']['frontend']['launcher'] == 'node-vite'


def test_manual_frontend_wrong_mode_is_not_stopped(monkeypatch):
    monkeypatch.setattr(launcher, 'owned_alive', lambda _: False)
    monkeypatch.setattr(launcher, 'port_open', lambda _: True)
    monkeypatch.setattr(launcher, 'fetch', lambda _: (200, b'{"mode":"preview"}'))
    stopped = []
    stack = SimpleNamespace(state={'services': {'frontend': {'managed': False}}},
                            wait_port_free=lambda _: None, stop_service=stopped.append)
    with pytest.raises(launcher.StartError, match='手工前端'):
        launcher.Stack.start_frontend(stack, auto_reload=True)
    assert stopped == []


def test_stop_containers_includes_current_single_milvus(monkeypatch):
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0 if command[-1] == 'career-milvus' else 1)
    monkeypatch.setattr(launcher.subprocess, 'run', run)
    stack = SimpleNamespace(state={}, stop_service=lambda _: None, save=lambda: None, docker_ready=lambda: True)
    launcher.Stack.stop(stack, containers=True)
    assert ['docker', 'stop', 'career-milvus'] in commands


def test_launcher_only_retires_legacy_tts_worker():
    events = []
    stack = SimpleNamespace(
        state={'services': {'tts_worker': {}}},
        start_asr_worker=lambda _: events.append('asr'),
        start_ocr_worker=lambda _: events.append('ocr'),
        stop_service=lambda name: events.append(f'stop:{name}'),
    )
    launcher.Stack.start_local_models(stack, {})
    assert events == ['asr', 'stop:tts_worker', 'ocr']


@pytest.mark.parametrize('status,body,expected', [(200,b'',True),(200,b'ok',True),(503,b'',False),(0,b'',False)])
def test_minio_liveness_accepts_http_status_without_requiring_body(monkeypatch,status,body,expected):
    monkeypatch.setattr(launcher,'fetch',lambda _: (status,body))
    assert launcher.ready_http('http://localhost/minio/health/live',expected_body=None) is expected


def test_web_and_backend_health_still_validate_application_response(monkeypatch):
    monkeypatch.setattr(launcher,'fetch',lambda _: (200,b''))
    assert not launcher.ready_http('http://localhost/_stcore/health')
    assert not launcher.ready_http('http://localhost/health',json_status=True)
    monkeypatch.setattr(launcher,'fetch',lambda _: (200,b'{"status":"ok"}'))
    assert launcher.ready_http('http://localhost/health',json_status=True)
    monkeypatch.setattr(launcher,'fetch',lambda _: (200,b'ok'))
    assert launcher.ready_http('http://localhost/_stcore/health')


@pytest.mark.parametrize(('file_region', 'shell_region', 'expected'), [
    ('', '', 'cn'), ('cn_top', '', 'cn_top'), ('cn_top', 'hk', 'hk'),
])
def test_cpolar_region_uses_project_setting_with_shell_override(
    monkeypatch, tmp_path, file_region, shell_region, expected,
):
    (tmp_path / 'backend').mkdir()
    (tmp_path / 'backend/.env').write_text(f'CAREER_CPOLAR_REGION={file_region}\n')
    monkeypatch.setattr(launcher, 'ROOT', tmp_path)
    monkeypatch.setenv('CAREER_CPOLAR_REGION', shell_region)
    monkeypatch.setattr(launcher.shutil, 'which', lambda _: '/bin/cpolar')
    stack = launcher.Stack(tmp_path / 'launcher')
    public = 'https://example.r2.cpolar.cn'

    def spawn(name, command, *_):
        assert name == 'tunnel'
        assert f'-region={expected}' in command
        return {'log': str(stack.logs / 'tunnel.log')}

    monkeypatch.setattr(stack, 'spawn', spawn)
    monkeypatch.setattr(stack, 'cpolar_log_origin', lambda _: public)
    monkeypatch.setattr(stack, 'wait', lambda predicate, *_, **__: predicate())
    assert stack.tunnel() == public


@pytest.mark.parametrize('mode', ['public', 'local', 'tunnel-timeout', 'public-lost'])
def test_tunnel_failure_keeps_local_services_and_miniprogram_address(monkeypatch, tmp_path, capsys, mode):
    (tmp_path / 'backend').mkdir()
    (tmp_path / 'backend/.env').write_text('CORS_ORIGINS=http://127.0.0.1:8080\n')
    monkeypatch.setattr(launcher, 'ROOT', tmp_path)
    stack = launcher.Stack(tmp_path / 'launcher')
    local = launcher.LOCAL_ORIGIN
    public = 'https://example.r2.cpolar.cn'
    actions = []

    def tunnel():
        actions.append('tunnel')
        if mode == 'tunnel-timeout':
            raise launcher.StartError('cpolar 公网健康检查失败')
        stack.state['public_url'] = public
        return public

    def wait(ready, label, **_):
        if label == '公网入口' and mode == 'public-lost':
            raise launcher.StartError('公网入口超时')
        assert ready()

    def stop(name):
        actions.append('stop:' + name)
        stack.state.pop('public_url', None)

    monkeypatch.setattr(launcher, 'ready_http', lambda _: True)
    monkeypatch.setattr(launcher, 'login_origin_ready', lambda origin: actions.append(('login', origin)) or True)
    monkeypatch.setattr(launcher, 'allow_origin', lambda origin: actions.append(('allow', origin)))
    monkeypatch.setattr(launcher, 'sync_miniprogram_origin', lambda origin: actions.append(('sync', origin)))
    monkeypatch.setattr(stack, 'prepare_docker', lambda: None)
    monkeypatch.setattr(stack, 'run', lambda *_: None)
    monkeypatch.setattr(stack, 'start_local_models', lambda _: None)
    monkeypatch.setattr(stack, 'ensure', lambda *_: None)
    monkeypatch.setattr(stack, 'start_frontend', lambda **_: None)
    monkeypatch.setattr(stack, 'wait', wait)
    monkeypatch.setattr(stack, 'tunnel', tunnel)
    monkeypatch.setattr(stack, 'stop_service', stop)
    monkeypatch.setattr(stack, 'start_backend', lambda _: actions.append('backend'))
    monkeypatch.setattr(stack, 'start_task_worker', lambda: actions.append('task-worker'))
    monkeypatch.setattr(stack, 'start_document_workers', lambda: actions.append('document-workers'))

    stack.start(local_only=mode == 'local', auto_reload=True)

    assert [action for action in actions if action in ('backend', 'task-worker', 'document-workers')] == [
        'backend', 'task-worker', 'document-workers',
    ]
    output = capsys.readouterr().out
    assert '启动完成' in output
    if mode == 'public':
        assert ('sync', public) in actions
        assert '公网页面' in output
    elif mode == 'local':
        assert 'tunnel' not in actions and ('sync', local) in actions
    else:
        assert 'stop:tunnel' in actions and 'public_url' not in stack.state
        assert '公网入口暂不可用' in output and '公网页面' not in output
        assert ('sync', public) not in actions and ('sync', local) not in actions


def test_service_restart_rotates_previous_log_and_keeps_stable_path(tmp_path):
    stack = launcher.Stack(tmp_path)
    current = stack.logs / 'backend.log'
    current.write_text('previous run\n')

    record = stack.spawn('backend', [sys.executable, '-c', 'import time; print("ready", flush=True); time.sleep(.3)'],
                         tmp_path)
    try:
        stack.children['backend'].wait(timeout=5)
    finally:
        stack.stop_service('backend')

    assert Path(record['log']) == current
    assert current.read_text() == 'ready\n'
    (archived,) = (stack.logs / 'archive/backend').glob('*.log')
    assert archived.read_text() == 'previous run\n'


def test_intent_log_view_filters_other_messages(tmp_path, capsys):
    stack = launcher.Stack(tmp_path)
    (stack.logs / 'backend.log').write_text(
        'worker ready\n对话意图：intent=resume source=jev duration_ms=500\nJev 意图分类未完成（TimeoutError）\n',
    )

    assert stack.show_logs('intent') == 0
    output = capsys.readouterr().out
    assert 'source=jev duration_ms=500' in output
    assert 'Jev 意图分类未完成' in output
    assert 'worker ready' not in output


@pytest.mark.parametrize('timestamp', ['2026-11-20T10:21:50+0800', '2026-11-20T02:21:50Z'])
def test_log_view_displays_shanghai_time_without_rewriting_file(tmp_path, capsys, timestamp):
    stack = launcher.Stack(tmp_path)
    log = stack.logs / 'backend.log'
    record = {'ts': timestamp, 'msg': '对话意图：source=jev'}
    original = json.dumps(record, ensure_ascii=False) + '\n'
    log.write_text(original)

    assert stack.show_logs('intent') == 0
    assert json.loads(capsys.readouterr().out) == {**record, 'ts': '2026-11-20 10:21:50'}
    assert log.read_text() == original
