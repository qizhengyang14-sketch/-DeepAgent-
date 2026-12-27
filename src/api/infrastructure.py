"""复用已有依赖，按需启动本地 Docker 容器和 WSL OpenSandbox。"""
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


def reachable(address):
    try:
        with socket.create_connection(address, timeout=1):
            return True
    except OSError:
        return False


def wait_ready(name, address, process=None):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if reachable(address):
            return
        if process is not None and process.poll() is not None:
            raise SystemExit(f"{name} 启动失败，退出码 {process.returncode}。请检查 WSL 和服务配置。")
        time.sleep(0.5)
    raise SystemExit(f"{name} 启动超时，请检查服务地址和端口映射。")


def docker_cli():
    executable = shutil.which("docker")
    if not executable and os.name == "nt":
        path = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "DockerDesktop" / "resources" / "bin" / "docker.exe"
        if path.is_file():
            executable = str(path)
    if not executable:
        raise SystemExit("未找到 Docker CLI，请检查 Docker Desktop 或 PATH。")
    return executable


def docker_command(executable, *args, timeout=15):
    try:
        return subprocess.run(
            [executable, *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"Docker 命令执行失败或超时：{args[0]}") from error


def ensure_docker():
    executable = docker_cli()
    if docker_command(executable, "info", "--format", "{{.ServerVersion}}").returncode == 0:
        return executable
    if os.name != "nt":
        raise SystemExit("Docker 服务不可用，请检查本机 Docker 引擎。")
    print("正在启动 Docker Desktop…", flush=True)
    result = docker_command(executable, "desktop", "start", "--timeout", "90", timeout=100)
    if result.returncode or docker_command(executable, "info", "--format", "{{.ServerVersion}}").returncode:
        raise SystemExit("Docker Desktop 启动失败，请检查 Docker 引擎状态。")
    return executable


def ensure_container(executable, name, container, address):
    if reachable(address):
        return
    result = docker_command(executable, "container", "inspect", "--format", "{{.State.Running}}", container)
    if result.returncode:
        raise SystemExit(f"未找到 {name} 容器 {container}，请检查 .env 中的容器名称。")
    if result.stdout.strip() == "false":
        print(f"正在启动 {name} 容器 {container}…", flush=True)
        if docker_command(executable, "start", container, timeout=45).returncode:
            raise SystemExit(f"{name} 容器 {container} 启动失败。")
    wait_ready(name, address)


def start_sandbox(root):
    if os.name == "nt":
        distro = os.getenv("OPEN_SANDBOX_WSL_DISTRO", "Ubuntu")
        command = [
            "wsl.exe", "--distribution", distro, "--cd", "~", "--exec",
            "./.local/bin/opensandbox-server", "--config", ".sandbox.toml",
        ]
        options = {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        executable = shutil.which("opensandbox-server")
        if not executable:
            raise SystemExit("未找到 opensandbox-server，请检查安装路径。")
        command = [executable]
        options = {"start_new_session": True}
    print("正在启动 OpenSandbox…", flush=True)
    try:
        return subprocess.Popen(
            command, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **options,
        )
    except OSError as error:
        raise SystemExit("无法启动 OpenSandbox，请检查服务安装和 WSL 配置。") from error


def ensure_dependencies(root):
    load_dotenv(root / ".env")
    try:
        redis = urlsplit(os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"))
        sandbox = urlsplit("//" + os.environ["OPEN_SANDBOX_DOMAIN"])
        endpoints = {
            "PostgreSQL": (os.environ["POSTGRES_HOST"], int(os.environ["POSTGRES_PORT"])),
            "Redis": (redis.hostname, redis.port or 6379),
            "OpenSandbox": (sandbox.hostname, sandbox.port or 80),
        }
    except (KeyError, ValueError) as error:
        raise SystemExit(f"请检查 .env 中的服务地址和端口：{error}") from error
    containers = {
        "PostgreSQL": os.getenv("POSTGRES_CONTAINER", "agent-postgres"),
        "Redis": os.getenv("REDIS_CONTAINER", "agent-redis"),
    }
    docker = None
    for name, address in endpoints.items():
        if not address[0]:
            raise SystemExit(f"{name} 地址为空，请检查 .env")
        if reachable(address):
            print(f"{name} 已运行，跳过启动。", flush=True)
            continue
        if address[0].lower() not in {"localhost", "127.0.0.1", "::1"}:
            raise SystemExit(f"远程 {name} 不可达，请检查服务和网络配置。")
        if not docker:
            docker = ensure_docker()
        if name in containers:
            ensure_container(docker, name, containers[name], address)
        else:
            if not reachable(address):
                wait_ready(name, address, start_sandbox(root))
