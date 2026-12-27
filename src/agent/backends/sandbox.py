import os
from datetime import timedelta

from dotenv import load_dotenv
from opensandbox import SandboxSync
from opensandbox.config.connection_sync import ConnectionConfigSync

from config import SANDBOX_IMAGE, SANDBOX_LIFETIME_SECONDS, SANDBOX_READY_TIMEOUT_SECONDS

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
        image=SANDBOX_IMAGE,
        connection_config=connection,
        timeout=timedelta(seconds=SANDBOX_LIFETIME_SECONDS),
        ready_timeout=timedelta(seconds=SANDBOX_READY_TIMEOUT_SECONDS),
    )
