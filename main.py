"""统一启动本地工作台、FastAPI、Agent Worker 和分析服务。"""
import argparse
import asyncio
import logging
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from functools import partial
from http.client import HTTPConnection, HTTPException
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from src.api.infrastructure import ensure_dependencies


ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
API_PORT = 8000
ANALYSIS_PORT = 2024
FRONTEND_PORT = 5173


def check_ports(*ports):
    """启动任何子进程之前检查端口，避免重复启动 Worker 和预热沙箱。"""
    occupied = []
    for port in ports:
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if probe.connect_ex((HOST, port)) == 0:
                occupied.append(str(port))
    if occupied:
        raise SystemExit(
            f"端口 {', '.join(occupied)} 已被占用。请检查已有服务，"
            f"工作台地址 http://{HOST}:{FRONTEND_PORT}/"
        )


def wait_for_http(process, name, port, path):
    """等待服务就绪，进程提前退出时立即报告。"""
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise SystemExit(f"{name} 启动失败，退出码 {process.returncode}")
        connection = HTTPConnection(HOST, port, timeout=1)
        try:
            connection.request("GET", path)
            if connection.getresponse().status == 200:
                return
        except (OSError, HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.2)
    raise SystemExit(f"{name} 启动超时")


def run_service(service):
    """子进程共享配置，前端只提供静态文件。"""
    if service == "frontend":
        handler = partial(SimpleHTTPRequestHandler, directory=ROOT / "frontend")
        with ThreadingHTTPServer((HOST, FRONTEND_PORT), handler) as server:
            server.serve_forever()
        return

    # Psycopg 在 Windows 上需要 Selector 事件循环。
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        if service == "api":
            import uvicorn
            from src.api.main import app

            server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=API_PORT))
            runner.run(server.serve())
        else:
            from src.api.worker import main as worker

            runner.run(worker())


def stop_process(process):
    if process.poll() is not None:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def serve_all(worker_count):
    check_ports(API_PORT, FRONTEND_PORT, ANALYSIS_PORT)
    ensure_dependencies(ROOT)
    python = [sys.executable, "-B", "-X", "utf8"]
    processes = []
    with ExitStack() as stack:
        def start(name, command, port=None, path="/"):
            process = subprocess.Popen([*python, *command], cwd=ROOT)
            stack.callback(stop_process, process)
            processes.append((name, process))
            if port is not None:
                wait_for_http(process, name, port, path)

        start("LangGraph 分析服务", [
            "-m", "langgraph_cli", "dev", "--host", HOST, "--port", str(ANALYSIS_PORT),
            "--no-browser", "--no-reload",
        ], ANALYSIS_PORT, "/ok")
        start("FastAPI", [str(ROOT / "main.py"), "--service", "api"], API_PORT, "/health")
        for index in range(worker_count):
            start(f"Worker {index + 1}", [str(ROOT / "main.py"), "--service", "worker"])
        start("工作台", [str(ROOT / "main.py"), "--service", "frontend"], FRONTEND_PORT)
        print(f"工作台 http://{HOST}:{FRONTEND_PORT}/  Worker 数量 {worker_count}  按 Ctrl+C 停止", flush=True)
        while True:
            for name, process in processes:
                if process.poll() is not None:
                    raise SystemExit(f"{name} 已退出，退出码 {process.returncode}")
            time.sleep(0.5)


def main():
    # Windows 管道输出与子进程统一使用 UTF-8。
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="启动本地竞品分析工作台及全部应用服务")
    parser.add_argument("--workers", type=int, default=3, help="Worker 数量，默认 3")
    parser.add_argument("--service", choices=("api", "worker", "frontend"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers 必须是正整数")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if args.service:
            run_service(args.service)
        else:
            serve_all(args.workers)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
