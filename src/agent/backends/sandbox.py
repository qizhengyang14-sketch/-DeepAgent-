import os
from datetime import timedelta

from dotenv import load_dotenv
from opensandbox import SandboxSync
from opensandbox.config.connection_sync import ConnectionConfigSync

load_dotenv()


def create_sandbox() -> SandboxSync:
    """连接本地 OpenSandbox Server，创建一个 Python 沙箱。"""
    connection = ConnectionConfigSync(
        domain=os.environ["OPEN_SANDBOX_DOMAIN"],
        api_key=os.environ["OPEN_SANDBOX_API_KEY"],
        protocol="http",
        request_timeout=timedelta(minutes=5),
    )

    return SandboxSync.create(
        image="analysis-sandbox:1.0",
        connection_config=connection,
        timeout=timedelta(minutes=30),
        ready_timeout=timedelta(minutes=3),
    )
