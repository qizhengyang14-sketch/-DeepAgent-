from deepagents.middleware.memory import MemoryMiddleware


class RefreshMemoryMiddleware(MemoryMiddleware):
    """每次对话开始时重新加载持久化记忆，支持恢复旧会话和跨会话更新。"""

    @property
    def name(self) -> str:
        """沿用内置中间件名称，让 Deep Agents 用当前实现替换默认实现。"""
        return "MemoryMiddleware"

    def before_agent(self, state, runtime, config):
        """同步执行前清除旧的加载结果，交给内置加载逻辑重新读取固定记忆。"""
        state = state.copy()
        state.pop("memory_contents", None)
        return super().before_agent(state, runtime, config)

    async def abefore_agent(self, state, runtime, config):
        """异步执行前清除旧的加载结果，交给内置加载逻辑重新读取固定记忆。"""
        state = state.copy()
        state.pop("memory_contents", None)
        return await super().abefore_agent(state, runtime, config)
