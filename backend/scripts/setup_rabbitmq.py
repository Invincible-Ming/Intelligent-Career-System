"""Create local RabbitMQ credentials once; never prints passwords."""
import os
import secrets
from pathlib import Path
from urllib.parse import quote, urlsplit

from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parents[2]


def setup():
    path = ROOT / "deploy/.local/rabbitmq.env"
    backend = ROOT / "backend/.env"
    current = dotenv_values(backend).get("RABBITMQ_URL")
    if not path.exists():
        username, password = "career", secrets.token_urlsafe(32)
        if current:
            parsed = urlsplit(current)
            if parsed.hostname not in ("127.0.0.1", "localhost") or parsed.port not in (None, 5672):
                raise RuntimeError("已配置外部 RabbitMQ，请自行部署；本地脚本不会覆盖该配置")
            from urllib.parse import unquote
            username, password = unquote(parsed.username or ""), unquote(parsed.password or "")
            if not username or not password:
                raise RuntimeError("RABBITMQ_URL 缺少用户名或密码")
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as output:
            # dotenv quote/escape arbitrary user-provided credentials safely.
            output.write("")
        set_key(path, "CAREER_RABBITMQ_USER", username)
        set_key(path, "CAREER_RABBITMQ_PASSWORD", password)
    values = dotenv_values(path)
    if not current:
        url = "amqp://{}:{}@127.0.0.1:5672/".format(
            quote(values["CAREER_RABBITMQ_USER"], safe=""), quote(values["CAREER_RABBITMQ_PASSWORD"], safe=""))
        set_key(backend, "RABBITMQ_URL", url)
    print("RabbitMQ 本地配置已就绪（凭据未输出）")


if __name__ == "__main__":
    setup()
