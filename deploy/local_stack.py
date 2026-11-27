"""Start/stop this Mac development stack without putting credentials in state or output."""
from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.gateway.configure_origin import allow_origin, normalize_origin  # noqa: E402
from dotenv import dotenv_values  # noqa: E402 -- bootstrap the repository import path

LOCAL = ROOT / "deploy/.local/launcher"
PUBLIC_URL = re.compile(r"https://(?:[a-z0-9-]+\.)+cpolar\.(?:top|cn|io|com)\b")
CONTAINERS = ("career-web-gateway", "career-milvus", "milvus-standalone", "career-milvus-minio", "career-milvus-etcd",
              "career-mcp-search-broker-1", "career-rabbitmq", "career-redis", "career-minio", "career-postgres")
SERVICES = ("sandbox", "backend", "task_worker", "document_parse_worker", "document_index_worker",
            "frontend", "tunnel", "asr_worker", "tts_worker", "ocr_worker", "qwen_reranker", "ollama")
DOCKER_LOGS = {"mcp": "career-mcp-search-broker-1", "gateway": "career-web-gateway",
               **{name: 'career-' + name for name in ("postgres", "minio", "redis", "rabbitmq", "milvus")}}
HTTP = build_opener(ProxyHandler({}))  # Local checks must not go through shell proxy variables.
SHANGHAI = ZoneInfo("Asia/Shanghai")


def display_log_time(line):
    """Render timezone-aware timestamps in the terminal without changing stored logs."""
    try:
        record = json.loads(line)
        timestamp = record.get("ts") if isinstance(record, dict) else None
        if isinstance(timestamp, str):
            parsed = datetime.fromisoformat(timestamp)
            if parsed.tzinfo is not None:
                record["ts"] = parsed.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
                return json.dumps(record, ensure_ascii=False) + "\n"
    except (ValueError, OverflowError):
        pass
    return line


def sync_miniprogram_origin(origin):
    """Only public development routing, never backend keys or session tokens."""
    target = ROOT / "miniprogram/miniprogram/config.local.ts"
    if target.parent.exists():
        source = ("// 开发连接地址，由项目启动脚本同步；这里不放任何密钥。\n"
                  f"export const developmentApiBase = {json.dumps(origin.rstrip('/') + '/mini-api')}\n")
        target.write_text(source, encoding="utf-8")


class StartError(RuntimeError):
    pass


def reranker_ready(base, model):
    key = ROOT / 'deploy/.local/qwen_reranker.key'
    if not key.is_file():
        return False
    status, body = fetch(base.rstrip('/') + '/models', headers={
        'Authorization': 'Bearer ' + key.read_text().strip()})
    if status != 200:
        return False
    try:
        return any(row.get('id') == model and isinstance(row.get('status'), dict)
                   for row in json.loads(body).get('data', []))
    except (ValueError, AttributeError):
        return False


def say(message):
    print(message, flush=True)


def normalized_identity(identity):
    # cpolar intentionally replaces argv with "cpolar: master process" after
    # connecting. Preserve birth time while normalizing just its known titles.
    # This also recognizes records created before the title changed.
    identity = re.sub(r"(?<=\d{4} )(?:\S*/)?cpolar(?:\s+http\b.*|: (?:master|worker|single) process.*)$",
                      "cpolar", identity or "")
    # npm rewrites its process title after launch. Keep PID, birth time and
    # process-group validation while normalizing only this known transition.
    return re.sub(r"(?<=\d{4} )(?:/usr/bin/env node \S*/npm|(?:\S*/)?npm) run (dev|preview)\s*$",
                  r"npm run \1", identity)


def process_identity(pid):
    """PID alone is insufficient: validate creation time, command and process group."""
    if not isinstance(pid, int) or pid <= 1:
        return None
    try:
        # ps localizes lstart (Chinese dates contain a different number of
        # words). Read independent columns and never include the mutable stat
        # value in identity. Force one locale across different startup shells.
        environment = {**os.environ, "LC_ALL": "C", "LANG": "C"}
        born = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="],
                              capture_output=True, text=True, timeout=3, env=environment)
        details = subprocess.run(["ps", "-p", str(pid), "-o", "stat=,args="],
                                 capture_output=True, text=True, timeout=3, env=environment)
        if born.returncode or details.returncode or os.getpgid(pid) != pid:
            return None
        fields = details.stdout.strip().split(None, 1)
        if not born.stdout.strip() or len(fields) != 2 or fields[0].startswith("Z"):
            return None
        return normalized_identity(" ".join(born.stdout.split()) + " " + fields[1])
    except (OSError, subprocess.TimeoutExpired):
        return None


def owned_alive(record):
    return bool(record and record.get("managed") and record.get("identity")
                and process_identity(record.get("pid")) == normalized_identity(record["identity"]))


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=.5):
            return True
    except OSError:
        return False


def fetch(url, *, data=None, headers=None):
    request = Request(url, data=data, headers=headers or {})
    try:
        with HTTP.open(request, timeout=4) as response:
            return response.status, response.read(4096)
    except HTTPError as exc:
        return exc.code, exc.read(4096)
    except (OSError, URLError, TimeoutError, http.client.HTTPException):
        return 0, b""


def ready_http(url, *, json_status=False, expected_body=b"ok"):
    status, body = fetch(url)
    if status != 200:
        return False
    if json_status:
        try:
            return json.loads(body).get("status") == "ok"
        except (ValueError, AttributeError):
            return False
    return expected_body is None or body.strip() == expected_body


def runner_connected(path):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(1)
            stream.connect(str(path))
        return True
    except OSError:
        return False


def worker_status(path):
    try:
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(2)
            stream.connect(str(path))
            stream.sendall(b'{"cmd":"status"}\n')
            data = b''
            while b'\n' not in data and len(data) < 2048:
                part = stream.recv(2048)
                if not part:
                    return {}
                data += part
            status = json.loads(data)
            return status if isinstance(status, dict) else {}
    except (OSError, ValueError):
        return {}


def asr_worker_ready(path):
    return worker_status(path).get('service') == 'career-asr-v1'


def tts_worker_ready(path):
    status = worker_status(path)
    return (status.get('ok') is True and status.get('ready') is True
            and status.get('sample_rate') == 24000)


def ocr_worker_ready(path):
    return worker_status(path).get('service') == 'career-ocr-v1'


def runner_ready(path):
    connection = http.client.HTTPConnection("localhost", timeout=4)
    try:
        connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.sock.settimeout(4)
        connection.sock.connect(str(path))
        connection.request("GET", "/health")
        response = connection.getresponse()
        return response.status == 200 and json.loads(response.read(1024)).get("status") == "ok"
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def login_origin_ready(origin):
    from urllib.parse import urlsplit
    status, body = fetch(
        "http://127.0.0.1:8080/api/auth/browser-logout",
        data=urlencode({"return_to": origin + "/"}).encode(),
        headers={"Origin": origin, "Host": urlsplit(origin).netloc,
                 "X-Forwarded-Proto": urlsplit(origin).scheme,
                 "Content-Type": "application/x-www-form-urlencoded"},
    )
    # No Cookie is sent; this validates the origin without logging out any user.
    try:
        return status == 200 and json.loads(body).get("cleared") is True
    except (ValueError, AttributeError):
        return False


def atomic_state(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class Stack:
    def __init__(self, local=LOCAL, timeout=180):
        self.local = Path(local)
        self.local.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.logs = self.local / "logs"
        # parents=True makes pathlib tolerate an existing directory on overlay
        # filesystems that return EEXIST before the exist_ok check can run.
        self.logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.local / "state.json"
        self.timeout = timeout
        self.children = {}
        try:
            self.state = json.loads(self.path.read_text()) if self.path.exists() else {"services": {}}
            if not isinstance(self.state.get("services"), dict):
                raise ValueError("invalid services")
        except (ValueError, OSError) as exc:
            raise StartError(f"启动状态文件无法读取，请检查 {self.path}") from exc

    @contextmanager
    def lock(self):
        with (self.local / "launcher.lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StartError("另一条启动/停止命令正在执行，请等待它结束") from exc
            # Another launcher may have completed after this instance was constructed.
            if self.path.exists():
                self.state = json.loads(self.path.read_text())
            yield

    def save(self):
        atomic_state(self.path, self.state)

    def wait(self, predicate, label, service=None, timeout=None):
        deadline = time.monotonic() + (timeout or self.timeout)
        while time.monotonic() < deadline:
            if service and not owned_alive(self.state["services"].get(service)):
                raise StartError(f"{label}进程已退出，请查看 {self.state['services'][service]['log']}")
            if predicate():
                return
            time.sleep(1)
        raise StartError(f"等待{label}超时，请检查 {self.logs}")

    def run(self, command, label, *, timeout=240):
        log = self.logs / "setup.log"
        with log.open("a") as output:
            log.chmod(0o600)
            print(f"\n[{datetime.now().astimezone().isoformat(timespec='seconds')}] {label}", file=output, flush=True)
            try:
                result = subprocess.run(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise StartError(f"{label}超时，详情见 {log}") from exc
        if result.returncode:
            raise StartError(f"{label}失败，详情见 {log}")

    def rotate_log(self, name):
        log = self.logs / f"{name}.log"
        if log.is_file():
            history = self.logs / "archive" / name
            history.mkdir(mode=0o700, parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            log.rename(history / f"{stamp}.log")
        return log

    def spawn(self, name, command, cwd, environment=None):
        if owned_alive(self.state["services"].get(name)):
            raise StartError(f"{name} 仍在运行，不能重新打开其日志")
        log = self.rotate_log(name)
        with log.open("x") as output:
            log.chmod(0o600)
            process = subprocess.Popen(command, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        self.children[name] = process
        identity = None
        for _ in range(20):
            identity = process_identity(process.pid)
            if identity or process.poll() is not None:
                break
            time.sleep(.05)
        if identity is None:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=3)
            raise StartError(f"{name}启动失败，请查看 {log}")
        self.state["services"][name] = {"managed": True, "pid": process.pid, "identity": identity, "log": str(log)}
        self.save()
        return self.state["services"][name]

    def stop_service(self, name):
        record = self.state["services"].get(name)
        if owned_alive(record):
            pid = record["pid"]
            say(f"停止 {name}…")
            try:
                os.killpg(pid, signal.SIGTERM)
                deadline = time.monotonic() + 12
                while owned_alive(record) and time.monotonic() < deadline:
                    if name in self.children:
                        self.children[name].poll()
                    time.sleep(.1)
                if owned_alive(record):
                    os.killpg(pid, signal.SIGKILL)
                if name in self.children:
                    self.children[name].wait(timeout=3)
            except ProcessLookupError:
                pass
        elif record and not record.get("managed"):
            say(f"保留手工启动的 {name}")
        self.state["services"].pop(name, None)
        if name == "tunnel":
            previous = self.state.pop("public_url", "")
            if PUBLIC_URL.fullmatch(previous):
                self.state["cpolar_url"] = previous
        self.save()

    def service_startup_timeout(self, name, environment=None):
        if name != 'backend':
            return self.timeout
        config = {**dotenv_values(ROOT / 'backend/.env'), **os.environ, **(environment or {})}
        if (str(config.get('RERANKER_PRELOAD_ON_STARTUP', 'false')).lower() in ('false', '0', 'no')
                or str(config.get('RERANKER_ENABLED', 'true')).lower() in ('false', '0', 'no')):
            return self.timeout
        try:
            warmup = float(config.get('RERANKER_STARTUP_TIMEOUT', 120))
        except (ValueError, TypeError):
            return self.timeout  # Backend settings validation will report invalid values.
        return self.timeout + warmup if 0 < warmup <= 900 else self.timeout

    def ensure(self, name, command, cwd, ready, occupied, environment=None):
        startup_timeout = self.service_startup_timeout(name, environment)
        record = self.state["services"].get(name)
        if owned_alive(record):
            say(f"复用 {name}")
            self.wait(ready, name, service=name, timeout=startup_timeout)
            return
        if occupied():
            if not ready():
                raise StartError(f"{name}地址已被占用且健康检查失败，请先检查手工启动的服务；未终止该进程")
            say(f"复用手工启动的 {name}（停止脚本不会结束它）")
            self.state["services"][name] = {"managed": False}
            self.save()
            return
        say(f"启动 {name}…")
        self.spawn(name, command, cwd, environment)
        self.wait(ready, name, service=name, timeout=startup_timeout)

    def docker_ready(self):
        try:
            return subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
        except subprocess.TimeoutExpired:
            return False

    def prepare_docker(self):
        if not shutil.which("docker"):
            raise StartError("没有找到 docker，请先安装并启动 Docker Desktop")
        if not self.docker_ready():
            say("启动 Docker Desktop，首次启动可能需要等待…")
            self.run(["docker", "desktop", "start", "--timeout", str(self.timeout)], "启动 Docker Desktop")
            try:
                self.wait(self.docker_ready, "Docker 引擎", timeout=45)
            except StartError:
                raise StartError(
                    "Docker Desktop 界面仍在但引擎未运行（常见于引擎进程被强制结束）。"
                    "请在菜单栏彻底退出 Docker Desktop 再重新打开，"
                    "确认 docker info 正常后重试 ./start.sh start"
                ) from None
        for name in ("career-postgres", "career-minio"):
            result = subprocess.run(["docker", "container", "inspect", name],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode:
                raise StartError(f"缺少已有容器 {name}，请先按项目说明完成首次数据库/对象存储部署")
            info = json.loads(subprocess.check_output(["docker", "inspect", name]))[0]
            if any(binding.get("HostIp") not in ("127.0.0.1", "::1")
                   for bindings in (info["HostConfig"]["PortBindings"] or {}).values()
                   for binding in bindings):
                raise StartError(f"{name} 端口仍向所有网卡开放，请先运行 deploy/harden_local_storage.py")
        for image, dockerfile in (("career-document-sandbox:1", "deploy/sandbox/Dockerfile"),
                                  ("career-task-workspace:1", "deploy/sandbox/Dockerfile.workspace"),
                                  ("career-mcp:1", "deploy/mcp/Dockerfile")):
            result = subprocess.run(["docker", "image", "inspect", image],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode:
                raise StartError(f"缺少镜像 {image}，请先构建 {dockerfile} 对应的镜像")
        say("启动 PostgreSQL、MinIO、Redis、RabbitMQ、Milvus、MCP 和同域网关…")
        self.run(["docker", "start", "career-postgres", "career-minio"], "启动业务存储")
        def postgres_ready():
            try:
                result = subprocess.run(
                    ["docker", "exec", "career-postgres", "pg_isready", "-q"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
                return result.returncode == 0
            except subprocess.TimeoutExpired:
                return False
        self.wait(postgres_ready, "PostgreSQL 接受连接")
        # MinIO reports liveness through the status code and may return no body.
        self.wait(lambda: ready_http("http://127.0.0.1:9000/minio/health/live", expected_body=None), "MinIO 接受连接")
        if not (ROOT / "deploy/.local/redis.conf").is_file():
            self.run([sys.executable, "backend/scripts/setup_redis.py"], "准备 Redis 配置")
        self.run([sys.executable, "backend/scripts/setup_rabbitmq.py"], "准备 RabbitMQ 配置")
        self.run(["docker", "compose", "--env-file", "deploy/.local/rabbitmq.env", "-f",
                  "deploy/docker-compose.rabbitmq.yml", "up", "-d", "--wait", "--wait-timeout", str(self.timeout)],
                 "启动 RabbitMQ")
        for file in ("redis", "milvus", "mcp", "gateway"):
            env_file = ["--env-file", "backend/.env"] if file == "mcp" else []
            self.run(["docker", "compose", *env_file, "-f", f"deploy/docker-compose.{file}.yml", "up", "-d", "--wait",
                      "--wait-timeout", str(self.timeout)], f"启动 {file}")
        self.run(["docker", "compose", "-f", "deploy/docker-compose.gateway.yml", "exec", "-T", "gateway",
                  "nginx", "-t"], "校验网关")
        # Compose may reuse a running container after its bind-mounted config
        # changes. Syntax validation alone does not activate the new routes.
        self.run(["docker", "compose", "-f", "deploy/docker-compose.gateway.yml", "exec", "-T", "gateway",
                  "nginx", "-s", "reload"], "加载网关配置")

    def tunnel_online(self, origin=None):
        """Only reuse a HTTPS gateway that actually reaches this application."""
        url = origin or self.state.get("public_url", "")
        return bool(PUBLIC_URL.fullmatch(url)) and ready_http(url + "/_stcore/health")

    def cpolar_log_origin(self, record):
        with Path(record["log"]).open("rb") as log:
            log.seek(max(0, log.seek(0, 2) - 65536))
            urls = PUBLIC_URL.findall(log.read().decode(errors="replace"))
        for origin in reversed(list(dict.fromkeys(urls))):
            if self.tunnel_online(origin):
                return normalize_origin(origin)
        return None

    def tunnel(self):
        # Reuse an existing manual cpolar tunnel without taking ownership of it.
        # This preserves today's address and never stops a user-started process.
        record = self.state["services"].get("tunnel")
        if record and record.get("provider") == "cpolar" and self.tunnel_online():
            if owned_alive(record) or not record.get("managed"):
                say("复用已有 cpolar 公网隧道")
                return self.state["public_url"]
        if record and record.get("provider") == "cpolar" and owned_alive(record):
            # Recover a launch interrupted after cpolar connected but before
            # the public URL was saved. Do not create another random hostname.
            origin = self.cpolar_log_origin(record)
            if origin:
                self.state["public_url"] = origin
                self.save()
                say("恢复已有 cpolar 公网地址")
                return origin
        if record and record.get("managed"):
            self.stop_service("tunnel")
        candidates = []
        source = ROOT / "miniprogram/miniprogram/config.local.ts"
        if source.is_file():
            candidates = PUBLIC_URL.findall(source.read_text(encoding="utf-8"))
        previous = self.state.get("cpolar_url", "")
        if PUBLIC_URL.fullmatch(previous):
            candidates.append(previous)
        for origin in dict.fromkeys(candidates):
            if self.tunnel_online(origin):
                self.state["services"]["tunnel"] = {"managed": False, "provider": "cpolar"}
                self.state["public_url"] = origin
                self.save()
                say("复用手工启动的 cpolar（停止脚本不会结束它）")
                return origin
        if not shutil.which("cpolar"):
            raise StartError("没有找到 cpolar，请先安装并配置账号；仅本地启动可用 ./start.sh --local")
        self.state.pop("public_url", None)
        self.state.pop("ready_at", None)
        environment = {key: value for key, value in os.environ.items() if key in {
            "PATH", "HOME", "USER", "TMPDIR", "TMP", "TEMP", "SSL_CERT_FILE", "SSL_CERT_DIR",
        }}
        # cpolar reads its own account config. Do not pass application keys, or
        # expose its inspector outside the loopback interface.
        region = os.environ.get("CAREER_CPOLAR_REGION", "cn")
        if not re.fullmatch(r"[a-z_]+", region):
            raise StartError("CAREER_CPOLAR_REGION 格式错误，例如 cn、hk 或 us")
        say("创建 cpolar HTTPS 隧道…")
        record = self.spawn("tunnel", ["cpolar", "http", "-daemon=off", "-processMode=single",
                                     "-log=stdout", "-log-level=INFO",
                                     "-inspect-addr=127.0.0.1:0", "-proto=https", "-tunnelName=career-web",
                                     "-region=" + region, "127.0.0.1:8080"], ROOT, environment)
        record["provider"] = "cpolar"
        self.save()

        def found():
            # Read only our freshly created log, never unrelated dashboard or
            # documentation URLs, and validate the public route before using it.
            origin = self.cpolar_log_origin(record)
            if origin:
                self.state["public_url"] = origin
                self.save()
                return True
            return False

        self.wait(found, "cpolar 公网隧道（请确认 cpolar 账号已配置）", service="tunnel", timeout=90)
        return self.state["public_url"]

    def wait_port_free(self, port, timeout=8.0):
        deadline = time.monotonic() + timeout
        while port_open(port) and time.monotonic() < deadline:
            time.sleep(.1)

    def force_free_port(self, port):
        """Release a port held by a stray Streamlit process.

        Only LISTEN sockets are considered. A bare `lsof -ti tcp:PORT` also
        lists clients attached to that port (Docker Desktop's port forwarder,
        browsers, health checks); killing those can take down the whole Docker
        engine and leave every docker command unusable.
        """
        if not port_open(port):
            return
        try:
            result = subprocess.run(
                ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return
        pids = []
        for value in result.stdout.split():
            if not value.isdigit():
                continue
            pid = int(value)
            try:
                args = subprocess.run(["ps", "-p", str(pid), "-o", "args="],
                                      capture_output=True, text=True, timeout=3).stdout.lower()
            except (OSError, subprocess.SubprocessError):
                args = ""
            if "streamlit" in args or "app.py" in args:
                pids.append(pid)
            else:
                say(f"跳过占用 {port} 的非前端进程 {pid}，不做强制结束")
        if not pids:
            say(f"{port} 被非 Streamlit 进程占用，未自动结束；请在原终端手动停止后重试")
            return
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
                say(f"结束占用 {port} 的前端进程 {pid}")
            except (ProcessLookupError, PermissionError):
                continue
        self.wait_port_free(port, timeout=6)
        if port_open(port):
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    continue
            self.wait_port_free(port, timeout=4)

    def start_frontend(self, auto_reload=False):
        """Use Vite HMR in development; serve the built bundle otherwise."""
        record = self.state["services"].get("frontend")
        mode = 'dev' if auto_reload else 'preview'
        if owned_alive(record) and (record.get('framework') != 'vue'
                                    or record.get('mode', 'preview') != mode
                                    or record.get('launcher') != 'node-vite'):
            self.stop_service("frontend")
        if not owned_alive(self.state["services"].get("frontend")):
            self.wait_port_free(8501)
            if port_open(8501):
                status, body = fetch('http://127.0.0.1:8501/_career/health')
                try:
                    existing_mode = json.loads(body).get('mode', 'preview') if status == 200 else None
                except (ValueError, AttributeError):
                    existing_mode = None
                if existing_mode != mode:
                    raise StartError('8501 上的手工前端与目标模式不同，请先在原终端停止它，再运行本命令；未终止该进程')
        npm = shutil.which('npm')
        node = shutil.which('node')
        if not npm or not node:
            raise StartError('Vue 前端需要 Node.js 22.18+（或 24.12+）和 npm，请先安装 Node.js')
        installed_lock = ROOT / 'frontend/node_modules/.package-lock.json'
        source_lock = ROOT / 'frontend/package-lock.json'
        if not installed_lock.exists() or source_lock.stat().st_mtime > installed_lock.stat().st_mtime:
            self.run([npm, 'ci', '--prefix', str(ROOT / 'frontend'), '--no-audit', '--no-fund'], '安装 Vue 依赖')
        if not auto_reload:
            self.run([npm, 'run', 'build', '--prefix', str(ROOT / 'frontend')], '构建 Vue 前端')
        frontend_env = os.environ.copy()
        bypass = frontend_env.get("NO_PROXY") or frontend_env.get("no_proxy") or ""
        frontend_env["NO_PROXY"] = ",".join(filter(None, (bypass, "localhost", "127.0.0.1", "::1")))
        # Invoke Vite with the Node binary, not npm's title-changing wrapper.
        # This is equivalent to npm run dev/preview, with a stable tracked PID.
        command = [str(Path(node).resolve()), str(ROOT / 'frontend/node_modules/vite/bin/vite.js')]
        if not auto_reload:
            command.append('preview')
        command.extend(['--host', '127.0.0.1', '--port', '8501', '--strictPort'])
        self.ensure("frontend", command, ROOT / "frontend",
                    lambda: ready_http("http://127.0.0.1:8501/_career/health", json_status=True), lambda: port_open(8501),
                    frontend_env)
        if owned_alive(self.state["services"].get("frontend")):
            self.state["services"]["frontend"]["framework"] = 'vue'
            self.state["services"]["frontend"]["mode"] = mode
            self.state["services"]["frontend"]["launcher"] = 'node-vite'
            self.save()

    def start_backend(self, auto_reload=False):
        record = self.state["services"].get("backend")
        if auto_reload:
            import importlib.util
            if importlib.util.find_spec("watchfiles") is None:
                raise StartError('自动重载需要 watchfiles，请在 career-agent 环境安装 uvicorn[standard]')
            if port_open(8000) and not owned_alive(record):
                raise StartError('8000 端口是手工后端，无法切换自动重载；请先在原终端停止，再运行 ./start.sh --reload')
        if owned_alive(record) and bool(record.get("auto_reload")) != auto_reload:
            self.stop_service("backend")
        command = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000", "--no-access-log"]
        if auto_reload:
            command.extend(["--reload", "--reload-dir", str(ROOT / "backend/app")])
        self.ensure("backend", command, ROOT / "backend",
                    lambda: ready_http("http://127.0.0.1:8000/health", json_status=True), lambda: port_open(8000))
        if owned_alive(self.state["services"].get("backend")):
            self.state["services"]["backend"]["auto_reload"] = auto_reload
            self.save()

    def start_local_models(self, config):
        """Start and check the configured local model services."""
        self.start_asr_worker(config)
        self.start_tts_worker(config)
        self.start_ocr_worker(config)
        embedding = config.get('EMBEDDING_PROVIDER', 'bailian') == 'ollama'
        rerank = (config.get('RERANKER_PROVIDER', 'bge') == 'qwen'
                  and str(config.get('RERANKER_ENABLED', 'true')).lower() not in ('false', '0', 'no'))
        if not embedding and not rerank:
            return
        base = config.get('OLLAMA_BASE_URL') or 'http://127.0.0.1:11434'
        parts = urlsplit(base)
        if parts.hostname not in ('localhost', '127.0.0.1'):
            raise StartError('本地模型调度要求 Ollama 使用本机回环地址')
        executable = shutil.which('ollama')
        if not executable:
            raise StartError('找不到 ollama，请先安装本地模型运行时')
        self.ensure('ollama', [executable, 'serve'], ROOT,
                    lambda: fetch(base.rstrip('/') + '/api/version')[0] == 200,
                    lambda: port_open(parts.port or 11434))
        if rerank:
            url = config.get('QWEN_RERANK_URL') or 'http://127.0.0.1:8091'
            port = urlsplit(url).port or 8091
            # Resolve argv first, then spawn the final native binary. The
            # launcher can validate a stable command identity without relaxing
            # PID ownership checks for a Python -> exec() transition.
            result = subprocess.run([sys.executable, 'scripts/local_reranker.py', '--print-command'],
                                    cwd=ROOT / 'backend', capture_output=True, text=True, timeout=30)
            if result.returncode:
                raise StartError('准备本地重排服务失败，请检查 llama.cpp 和本地模型文件')
            command = json.loads(result.stdout)
            self.ensure('qwen_reranker', command, ROOT / 'backend',
                        lambda: reranker_ready(url, 'career-qwen-reranker'), lambda: port_open(port))

    def start_asr_worker(self, config):
        if str(config.get('ASR_RESIDENT_ENABLED', 'true')).lower() in ('false', '0', 'no'):
            return
        python = config.get('ASR_PYTHON') or str(ROOT / 'deploy/.local/asr/venv/bin/python')
        model = config.get('ASR_MODEL_PATH') or str(Path.home() / '.lmstudio/models/mlx-community/Qwen3-ASR-0.6B-8bit')
        if not Path(python).is_file() or not (Path(model) / 'model.safetensors').is_file():
            return
        path = config.get('ASR_WORKER_SOCKET') or str(ROOT / 'deploy/.local/asr-worker.sock')
        command = [sys.executable, str(ROOT / 'deploy/asr/worker_server.py'), '--socket', path,
                   '--python', python, '--model', model,
                   '--idle', str(config.get('ASR_RESIDENT_IDLE_SECONDS') or 300),
                   '--load-timeout', str(config.get('ASR_RESIDENT_LOAD_TIMEOUT') or 60),
                   '--timeout', str(config.get('ASR_TIMEOUT') or 90),
                   '--max-bytes', str(int(config.get('ASR_MAX_UPLOAD_MB') or 8) * 1024**2),
                   '--max-seconds', str(config.get('ASR_MAX_AUDIO_SECONDS') or 120)]
        env = {'PATH': os.defpath, 'PYTHONUNBUFFERED': '1', 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'}
        self.ensure('asr_worker', command, ROOT, lambda: asr_worker_ready(path), lambda: runner_connected(path), env)

    def start_tts_worker(self, config):
        if str(config.get('TTS_RESIDENT_ENABLED', 'true')).lower() in ('false', '0', 'no'):
            return
        python = config.get('QWEN_TTS_PYTHON') or str(ROOT / 'deploy/.local/asr/venv/bin/python')
        model = config.get('QWEN_TTS_MODEL_PATH') or str(
            Path.home() / '.lmstudio/models/mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-4bit')
        if not Path(python).is_file() or not (Path(model) / 'model.safetensors').is_file():
            return
        path = config.get('TTS_WORKER_SOCKET') or str(ROOT / 'deploy/.local/tts-worker.sock')
        instruct = config.get('QWEN_TTS_INSTRUCTION')
        if not instruct:
            instruct = "语气平和稳定，吐字清晰干脆，句间衔接紧凑流畅。"
        command = [python, str(ROOT / 'deploy/asr/synthesize.py'),
                   '--model', model, '--serve', path,
                   '--idle', str(config.get('TTS_RESIDENT_IDLE_SECONDS') or 7200),
                   '--timeout', str(int(config.get('QWEN_TTS_TIMEOUT') or 300)),
                   '--memory-mode', 'optimized' if str(
                       config.get('QWEN_TTS_LOW_MEMORY', 'true')).lower() in ('true', '1', 'yes') else 'standard',
                   '--instruct', instruct,
                   '--lang-code', config.get('QWEN_TTS_LANG_CODE') or 'auto']
        env = {'PATH': os.defpath, 'PYTHONUNBUFFERED': '1',
               'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'}
        self.ensure('tts_worker', command, ROOT, lambda: tts_worker_ready(path),
                    lambda: runner_connected(path), env)

    def start_ocr_worker(self, config):
        if str(config.get('OCR_RESIDENT_ENABLED', 'true')).lower() in ('false', '0', 'no'):
            return
        model = config.get('OCR_MODEL_PATH') or ''
        if not model or not (Path(model) / 'model.safetensors').is_file():
            return
        python = config.get('OCR_PYTHON') or str(ROOT / 'deploy/.local/asr/venv/bin/python')
        if not Path(python).is_file():
            return
        path = config.get('OCR_WORKER_SOCKET') or str(ROOT / 'deploy/.local/ocr-worker.sock')
        command = [sys.executable, str(ROOT / 'deploy/ocr/worker_server.py'), '--socket', path,
                   '--python', python, '--model', model,
                   '--prompt', config.get('OCR_PROMPT_OVERRIDE') or 'OCR',
                   '--idle', str(config.get('OCR_RESIDENT_IDLE_SECONDS') or 300),
                   '--load-timeout', str(config.get('OCR_RESIDENT_LOAD_TIMEOUT') or 120),
                   '--timeout', str(config.get('OCR_TIMEOUT') or 180),
                   '--max-bytes', str(int(config.get('OCR_MAX_IMAGE_MB') or 8) * 1024**2)]
        env = {'PATH': os.defpath, 'PYTHONUNBUFFERED': '1', 'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1'}
        self.ensure('ocr_worker', command, ROOT, lambda: ocr_worker_ready(path), lambda: runner_connected(path), env)

    def start(self, local_only=False, auto_reload=False):
        if not (ROOT / "backend/.env").is_file():
            raise StartError("backend/.env 不存在，请先完成后端配置")
        for module in ("uvicorn", "httpx", "aio_pika"):
            import importlib.util
            if importlib.util.find_spec(module) is None:
                raise StartError(f"当前 Python 缺少 {module}，请使用 career-agent 环境或设置 CAREER_PYTHON")
        self.prepare_docker()
        self.run([sys.executable, "deploy/migrate_database.py"], "使用独立管理账号迁移数据库")
        config = dotenv_values(ROOT / "backend/.env")
        self.start_local_models(config)
        runner_socket = Path(config.get("SANDBOX_RUNNER_SOCKET") or ROOT / "deploy/.local/sandbox.sock")
        runner_env = os.environ.copy()
        runner_env["SANDBOX_RUNNER_SOCKET"] = str(runner_socket)
        runner_env.setdefault("SANDBOX_AUDIT_LOG", str(self.logs / "sandbox-audit.log"))
        # Single source for API/Worker/runner limits. Do not inherit unrelated
        # shell values when the corresponding setting uses its default.
        for name, default in {"SANDBOX_MAX_CONCURRENT": "8", "SANDBOX_MAX_CONCURRENT_PER_USER": "2",
                "SANDBOX_MAX_WAITERS": "64", "SANDBOX_MAX_WAITERS_PER_USER": "8",
                "SANDBOX_QUEUE_SECONDS": "15"}.items():
            runner_env[name] = config.get(name) or default
        for name in ("MCP_IMAGE", "MCP_SEARCH_SOCKET_VOLUME"):
            if config.get(name):
                runner_env[name] = config[name]
        self.ensure("sandbox", [sys.executable, str(ROOT / "deploy/sandbox/start.py")], ROOT,
                    lambda: runner_ready(runner_socket), lambda: runner_connected(runner_socket), runner_env)
        self.start_frontend(auto_reload=auto_reload)
        self.wait(lambda: ready_http("http://127.0.0.1:8080/_stcore/health"), "网关转发")
        if local_only:
            self.stop_service("tunnel")
            origin = "http://127.0.0.1:8080"
        else:
            origin = self.tunnel()
        old_origins = (dotenv_values(ROOT / "backend/.env").get("CORS_ORIGINS") or "").split(",")
        allow_origin(origin)
        backend = self.state["services"].get("backend")
        if owned_alive(backend) and (origin not in old_origins or
                                     "document_worker" in self.state["services"]):
            self.stop_service("backend")
        self.start_backend(auto_reload)
        self.start_task_worker()
        if str(config.get("DOCUMENT_QUEUE_ENABLED", "true")).lower() not in ("false", "0", "no"):
            self.start_document_workers()
        if not login_origin_ready(origin):
            if owned_alive(self.state["services"].get("backend")):
                self.stop_service("backend")
                self.start_backend(auto_reload)
                self.wait(lambda: login_origin_ready(origin), "登录来源校验")
            else:
                raise StartError("手工启动的后端尚未加载新域名。请在原终端停止它，再运行 ./start.sh；未终止该进程")
        if not local_only:
            say("等待公网入口连通…")
            self.wait(lambda: ready_http(origin + "/_stcore/health"), "公网入口", service="tunnel" if self.state["services"].get("tunnel", {}).get("managed") else None, timeout=90)
        sync_miniprogram_origin(origin)
        self.state["ready_at"] = datetime.now(UTC).isoformat()
        self.save()
        say("\n启动完成")
        if auto_reload:
            say("开发模式已开启：Vue 前端保存后热更新，后端 app/*.py 保存后自动重启")
        say("本地页面：http://127.0.0.1:8501")
        say("统一入口：http://127.0.0.1:8080")
        if not local_only:
            say(f"公网页面：{origin}")
        say(f"查看日志：./start.sh logs backend --follow\n日志目录：{self.logs}\n查看状态：./start.sh status\n停止服务：./start.sh stop")

    def start_task_worker(self):
        ready_file = LOCAL / "task_worker.ready"
        self.ensure("task_worker", [sys.executable, "scripts/task_worker.py", "--ready-file", str(ready_file)],
                    ROOT / "backend", lambda: ready_file.is_file() and ready_file.read_text().strip() ==
                    str(self.state["services"].get("task_worker", {}).get("pid")), lambda: False)

    def start_document_workers(self):
        # Retire the old shared consumer. Outstanding jobs recover through the DB outbox.
        self.stop_service("document_worker")
        for kind in ("parse", "index"):
            name = f"document_{kind}_worker"
            ready_file = LOCAL / f"{name}.ready"
            self.ensure(name, [sys.executable, "scripts/document_worker.py", "--kind", kind,
                               "--ready-file", str(ready_file)], ROOT / "backend",
                        lambda path=ready_file, service=name: path.is_file() and
                        path.read_text().strip() == str(self.state["services"].get(service, {}).get("pid")),
                        lambda: False)

    def stop(self, containers=False):
        for name in ("tunnel", "frontend", "task_worker", "document_parse_worker",
                     "document_index_worker", "document_worker", "backend", "sandbox",
                     "asr_worker", "tts_worker", "ocr_worker", "qwen_reranker", "ollama"):
            self.stop_service(name)
        self.state.pop("ready_at", None)
        self.save()
        if containers:
            if not self.docker_ready():
                say("Docker 引擎未运行，容器状态无法确认，未执行停止；"
                    "请彻底退出并重新打开 Docker Desktop 后重试 ./start.sh stop --containers")
                return
            stopped, failed = [], []
            for name in CONTAINERS:
                exists = subprocess.run(["docker", "container", "inspect", name],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if exists.returncode:
                    continue
                try:
                    result = subprocess.run(["docker", "stop", name],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            timeout=60)
                except subprocess.TimeoutExpired:
                    failed.append(name)
                    continue
                (stopped if result.returncode == 0 else failed).append(name)
            say(f"项目容器已停止 {len(stopped)} 个，数据卷保留")
            if failed:
                say("停止失败：" + ", ".join(failed))
        else:
            say("脚本管理的进程已停止，Docker 容器保留运行")

    def status(self):
        for name in SERVICES:
            record = self.state["services"].get(name)
            value = "运行中" if owned_alive(record) else "未运行"
            if record and not record.get("managed"):
                value = "手工服务（不由脚本管理）"
            say(f"{name}: {value}")
        if self.state["services"].get("tunnel") and self.state.get("public_url"):
            say(f"公网页面：{self.state.get('public_url', '等待域名')}")
        say(f"日志目录：{self.logs}")

    def show_logs(self, name, *, follow=False):
        if name in DOCKER_LOGS:
            command = ["docker", "logs", "--tail", "100"]
            if follow:
                command.append("--follow")
            return subprocess.run([*command, DOCKER_LOGS[name]]).returncode

        service = {"intent": "backend", "audit": "sandbox-audit"}.get(name, name)
        record = self.state["services"].get(service, {})
        log = self.logs / f"{service}.log"
        if record.get("log") and owned_alive(record):
            path = Path(record["log"]).resolve()
            if path.parent == self.logs.resolve() and path.is_file():
                log = path
        if not log.is_file():
            if name == "audit":
                legacy = self.local.parent / "audit.log"
                if legacy.is_file():
                    log = legacy
            else:
                log = max(self.logs.glob(f"{service}-*.log"), default=log)
        if not log.is_file():
            say(f"{service} 暂无当前日志，路径：{log}")
            return 0

        command = ["tail", "-n", "1000" if name == "intent" else "100"]
        if follow:
            command.append("-F")
        command.append(str(log))
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, errors="replace") as process:
            try:
                for line in process.stdout:
                    if name != "intent" or "对话意图" in line or "Jev 意图分类" in line:
                        print(display_log_time(line), end="", flush=True)
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                raise
            return process.wait()


def main(argv=None):
    values = list(sys.argv[1:] if argv is None else argv)
    if not values or values[0].startswith("-"):
        values.insert(0, "start")
    parser = argparse.ArgumentParser(description="智能求职系统本地一键启动/停止")
    parser.add_argument("action", choices=("start", "stop", "status", "restart", "reload", "logs"))
    parser.add_argument("log_source", nargs="?", choices=(*SERVICES, "setup", "intent", "audit", *DOCKER_LOGS),
                        help="日志来源，默认 backend")
    parser.add_argument("-f", "--follow", action="store_true", help="持续查看新日志")
    parser.add_argument("--local", action="store_true", help="仅本地启动，关闭脚本管理的公网隧道")
    parser.add_argument("--containers", action="store_true", help="stop 时也停止项目 Docker 容器，保留数据卷")
    parser.add_argument("--reload", dest="auto_reload", action="store_true", help="开发模式：Vue 前端热更新及后端 app Python 代码自动重载")
    args = parser.parse_args(values)
    if (args.log_source or args.follow) and args.action != "logs":
        parser.error("日志来源和 --follow 仅用于 logs")
    if args.containers and args.action != "stop":
        parser.error("--containers 仅用于 stop")
    if args.local and args.action not in ("start", "restart"):
        parser.error("--local 仅用于 start 或 restart")
    if args.auto_reload and args.action not in ("start", "restart"):
        parser.error("--reload 仅用于 start 或 restart；reload 子命令只重启前端")
    os.umask(0o077)
    try:
        stack = Stack()
        if args.action == "logs":
            # A long-lived reader must never lock out start/restart/stop.
            try:
                return stack.show_logs(args.log_source or "backend", follow=args.follow)
            except KeyboardInterrupt:
                return 0
        with stack.lock():
            if args.action == "status":
                stack.status()
            elif args.action == "stop":
                stack.stop(args.containers)
            elif args.action == "reload":
                # Frontend only: no Docker, no backend, no tunnel.
                stack.rotate_log("setup")
                frontend_mode = stack.state["services"].get("frontend", {}).get('mode', 'preview')
                stack.stop_service("frontend")
                stack.force_free_port(8501)
                stack.start_frontend(auto_reload=frontend_mode == 'dev')
                say("前端已重新加载 · http://127.0.0.1:8501")
            else:
                if args.action == "restart":
                    stack.stop()
                stack.rotate_log("setup")
                stack.start(args.local, auto_reload=args.auto_reload)
    except (StartError, OSError, subprocess.SubprocessError) as exc:
        say(f"\n启动器：{exc}\n日志：{LOCAL / 'logs'}\n已启动的服务保留，可修正后重试或运行 ./start.sh stop")
        return 1
    except KeyboardInterrupt:
        say("\n启动检查已中止，已启动服务保留；可运行 ./start.sh stop")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
