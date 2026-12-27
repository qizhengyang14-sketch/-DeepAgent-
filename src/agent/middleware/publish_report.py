import json
from langchain.agents.middleware import after_agent
from langchain_core.messages import AIMessage, ToolMessage

@after_agent
async def publish_report(state, runtime):
    """撰写结束时读取 save_report 的工具结果，并以最终消息回传路径或错误。"""
    result = {"status": "error", "error": "未调用 save_report 保存报告。"}
    if state.get("jump_to") == "end":
        result["error"] = "报告撰写已达到调用上限，未完成保存。"
    for message in reversed(state["messages"]):
        if isinstance(message, ToolMessage) and message.name == "save_report":
            if message.status == "error":
                result = {"status": "error", "error": message.text}
            else:
                result = json.loads(message.content)
            break
    return {"messages": [AIMessage(content=json.dumps(result, ensure_ascii=False))]}
