"""Local one-time hardening: preserve volumes, restrict ports, separate DB credentials.

Run with career-agent Python. No model requests or user-data deletion. Private
backups remain in deploy/.local/security; never use docker rm -v here.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import psycopg
from dotenv import dotenv_values, set_key
from psycopg import sql
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ROOT / "deploy/.local"
ADMIN = LOCAL / "database-admin.env"
RUNTIME = "career_app"


def private_write(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        output.write(content)
        staging = Path(output.name)
    os.replace(staging, path)


def docker(*args):
    result = subprocess.run(["docker", *args], capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError("Docker operation failed")
    return result.stdout


def inspect(name):
    return json.loads(docker("inspect", name))[0]


def confine(name, backup, *, postgres_password=None):
    old = inspect(name)
    private_write(backup / f"{name}.json", json.dumps(old))
    ports = old["HostConfig"]["PortBindings"] or {}
    safe = all(p.get("HostIp") in ("127.0.0.1", "::1") for bindings in ports.values() for p in bindings)
    if safe and postgres_password is None:
        return
    # Refuse unfamiliar deployments instead of silently discarding their setup.
    if list(old["NetworkSettings"]["Networks"]) != ["bridge"] or any(
        m["Type"] != "volume" for m in old["Mounts"]
    ):
        raise RuntimeError("Nonstandard storage deployment requires manual port migration")
    env = dict(value.split("=", 1) for value in old["Config"]["Env"])
    if postgres_password is not None:
        env["POSTGRES_PASSWORD"] = postgres_password
    env_file = backup / f"{name}.env"
    private_write(env_file, "\n".join(f"{k}={v}" for k, v in env.items()) + "\n")
    candidate = name + "-restricted"
    saved = name + "-before-hardening-" + backup.name
    args = ["create", "--name", candidate, "--env-file", str(env_file),
            "--restart", old["HostConfig"]["RestartPolicy"]["Name"] or "no"]
    for port, bindings in ports.items():
        for binding in bindings:
            args.extend(["-p", f"127.0.0.1:{binding['HostPort']}:{port}"])
    for mount in old["Mounts"]:
        args.extend(["--mount", f"type=volume,src={mount['Name']},dst={mount['Destination']}" + ("" if mount["RW"] else ",readonly")])
    if old["Config"].get("User"):
        args.extend(["--user", old["Config"]["User"]])
    health = old["Config"].get("Healthcheck")
    if health and health["Test"][0] == "CMD-SHELL":
        args.extend(["--health-cmd", health["Test"][1]])
        for field, flag in (("Interval", "interval"), ("Timeout", "timeout"), ("StartPeriod", "start-period")):
            if health.get(field):
                args.extend([f"--health-{flag}", f"{health[field]}ns"])
        if health.get("Retries"):
            args.extend(["--health-retries", str(health["Retries"])])
    # Pin the already-installed image ID; never pull a changed latest image.
    args.extend([old["Image"], *(old["Config"]["Cmd"] or [])])
    docker(*args)
    try:
        docker("stop", name)
        docker("rename", name, saved)
        docker("rename", candidate, name)
        docker("start", name)
        for _ in range(30):
            current = inspect(name)
            state = current["State"]
            if state["Running"] and state.get("Health", {}).get("Status", "healthy") == "healthy":
                assert {(m["Name"], m["Destination"]) for m in current["Mounts"]} == {
                    (m["Name"], m["Destination"]) for m in old["Mounts"]}
                break
            time.sleep(1)
        else:
            raise RuntimeError("Replacement storage did not become healthy")
    except BaseException:
        # Roll back the container identity, preserving the original volumes.
        if subprocess.run(["docker", "inspect", saved], capture_output=True).returncode == 0:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
            docker("rename", saved, name)
            if old["State"]["Running"]:
                docker("start", name)
        else:
            subprocess.run(["docker", "rm", "-f", candidate], capture_output=True)
        raise
    # Keep no stopped container with old credentials. Inspect + dump are private backups.
    docker("rm", saved)


def object_inventory(config):
    """Compare all object names/sizes without printing private filenames."""
    from minio import Minio
    client = Minio(config.get("MINIO_ENDPOINT", "localhost:9000"),
                   access_key=config.get("MINIO_ACCESS_KEY", "career_minio"),
                   secret_key=config.get("MINIO_SECRET_KEY", "career_minio_password"),
                   secure=str(config.get("MINIO_SECURE", "false")).lower() == "true")
    return {(bucket.name, obj.object_name, obj.size) for bucket in client.list_buckets()
            for obj in client.list_objects(bucket.name, recursive=True)}


def main():
    config = dotenv_values(ROOT / "backend/.env")
    url = make_url(config["DATABASE_URL"])
    if url.host not in ("localhost", "127.0.0.1") or (url.port or 5432) != 5432:
        raise RuntimeError("This helper only handles the project's local PostgreSQL")
    backup = LOCAL / "security" / datetime.now().strftime("%Y%m%dT%H%M%S")
    backup.mkdir(mode=0o700, parents=True)
    private_write(backup / "backend.env", (ROOT / "backend/.env").read_text())
    old_admin = dotenv_values(ADMIN) if ADMIN.is_file() else {}
    admin_url = make_url(old_admin.get("DATABASE_URL") or config["DATABASE_URL"])
    db = admin_url.database
    # Database dump uses container-local authentication; no password in argv or output.
    dump = docker("exec", "career-postgres", "pg_dump", "-U", admin_url.username, "-d", db, "-Fc")
    private_write(backup / "database.dump", "")
    (backup / "database.dump").write_bytes(dump)
    checked = subprocess.run(["docker", "exec", "-i", "career-postgres", "pg_restore", "--list"],
                             input=dump, capture_output=True, timeout=30)
    if checked.returncode:
        raise RuntimeError("Database backup could not be verified")
    objects_before = object_inventory(config)
    admin_password = admin_url.password if old_admin else secrets.token_urlsafe(36)
    app_password = url.password if url.username == RUNTIME else secrets.token_urlsafe(36)
    next_admin = admin_url.set(password=admin_password)
    # Save recovery credentials before changing the DB. No admin key goes into backend/.env.
    private_write(ADMIN, f"DATABASE_URL='{next_admin.render_as_string(hide_password=False)}'\nRUNTIME_ROLE={RUNTIME}\n")
    conninfo = admin_url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(conninfo, autocommit=True) as connection:
        before = connection.execute("SELECT count(*) FROM public.users").fetchone()[0]
        if not connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (RUNTIME,)).fetchone():
            connection.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(RUNTIME)))
        connection.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(RUNTIME), sql.Literal(app_password)))
        connection.execute(sql.SQL("ALTER ROLE {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT").format(sql.Identifier(RUNTIME)))
        connection.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(db), sql.Identifier(RUNTIME)))
        connection.execute(sql.SQL("REVOKE CREATE ON DATABASE {} FROM PUBLIC").format(sql.Identifier(db)))
        connection.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        connection.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(admin_url.username), sql.Literal(admin_password)))
    # Migrate and re-grant every additive table before testing the new runtime URL.
    result = subprocess.run([sys.executable, str(ROOT / "deploy/migrate_database.py")], capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError("Administrative migration failed; private recovery file was preserved")
    runtime_url = url.set(username=RUNTIME, password=app_password)
    with psycopg.connect(runtime_url.set(drivername="postgresql").render_as_string(hide_password=False)) as connection:
        actual = connection.execute("SELECT count(*) FROM public.users").fetchone()[0]
        assert actual == before
        assert not connection.execute("SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls FROM pg_roles WHERE rolname=current_user").fetchone()[0]
        assert not connection.execute("SELECT has_schema_privilege(current_user,'public','CREATE')").fetchone()[0]
    env = ROOT / "backend/.env"
    set_key(env, "DATABASE_URL", runtime_url.render_as_string(hide_password=False))
    set_key(env, "DATABASE_AUTO_MIGRATE", "false")
    if not config.get("TTS_TICKET_SECRET"):
        set_key(env, "TTS_TICKET_SECRET", secrets.token_urlsafe(48))
    env.chmod(0o600)
    confine("career-postgres", backup, postgres_password=admin_password)
    confine("career-minio", backup)
    for attempt in range(30):
        try:
            assert object_inventory(config) == objects_before
            break
        except Exception:
            if attempt == 29:
                raise
            time.sleep(1)
    print("已保留数据库和对象存储卷，端口限定为 127.0.0.1，应用已切换为非超级用户。")
    print(f"私有备份：{backup.relative_to(ROOT)}（0600）；迁移凭证仅供独立维护脚本使用。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"本地存储加固未完成（{type(exc).__name__}）；未打印任何凭证，请检查私有备份后恢复。", file=sys.stderr)
        sys.exit(1)
