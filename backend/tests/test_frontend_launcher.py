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


@pytest.mark.parametrize(('status', 'ready'), [
    ({'ok': True, 'ready': True, 'sample_rate': 24000}, True),
    ({'ok': True, 'ready': False, 'sample_rate': 24000}, False),
    ({'service': 'career-asr-v1'}, False),
])
def test_launcher_checks_tts_workers_own_status(tmp_path, monkeypatch, status, ready):
    python = tmp_path / 'python'
    python.touch()
    (tmp_path / 'model.safetensors').touch()
    path = tmp_path / 'tts.sock'
    monkeypatch.setattr(launcher, 'worker_status', lambda _: status)

    def ensure(name, command, cwd, check_ready, occupied, env):
        assert name == 'tts_worker'
        assert command[command.index('--serve') + 1] == str(path)
        assert check_ready() is ready

    launcher.Stack.start_tts_worker(SimpleNamespace(ensure=ensure), {
        'QWEN_TTS_PYTHON': str(python),
        'QWEN_TTS_MODEL_PATH': str(tmp_path),
        'TTS_WORKER_SOCKET': str(path),
    })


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
