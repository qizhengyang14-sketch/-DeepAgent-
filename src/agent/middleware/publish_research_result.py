import json
import logging
import re
from typing import Annotated

from langchain.agents.middleware import after_agent
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel, Field, ValidationError
from src.agent.backends.workspace import artifact_path, create_workspace_backend
from src.agent.model import model

logger = logging.getLogger(__name__)
backend = create_workspace_backend()


class ResearchFact(BaseModel):
    fact: str = Field(max_length=60, description="一条精炼事实，包含关键数值、单位和时间（如适用）")
    source_url: str = Field(description="支持该事实的主要来源链接")


class ResearchResult(BaseModel):
    product: str = Field(max_length=50, description="调研产品")
    dimension: str = Field(max_length=50, description="本次调研的唯一维度")
    facts: list[ResearchFact] = Field(max_length=5, description="最多五条核心事实")
    information_gaps: list[Annotated[str, Field(max_length=60)]] = Field(
        max_length=2, description="最多两项未核实或缺失的信息"
    )


class ResearchArtifact(ResearchResult):
    research_path: str | None = None
    storage_error: str | None = None


def _repository_evidence(messages, request: str) -> dict | None:
    """只采用委派中明确指定、且工具实际返回的唯一仓库。"""
    repositories = {}
    for message in messages:
        if not isinstance(message, ToolMessage) or message.name != "github_search" or message.status == "error":
            continue
        try:
            data = json.loads(message.text)
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get("search_type") != "repositories":
            continue
        results = data.get("results")
        if not isinstance(results, list):
            continue
        for item in results:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            name = item["name"]
            if not re.fullmatch(r"[\w.-]+/[\w.-]+", name):
                continue
            if not re.search(
                rf"(?<![\w.-]){re.escape(name)}(?![\w-]|\.[\w-])", request, re.IGNORECASE | re.ASCII
            ):
                continue
            if str(item.get("url", "")).rstrip("/").casefold() != f"https://github.com/{name}".casefold():
                continue
            repositories[name.casefold()] = item
    return next(iter(repositories.values())) if len(repositories) == 1 else None


def _source_urls(messages) -> set[str]:
    """只接受本次检索实际返回的来源，忽略失败调用和无效结果。"""
    urls = set()
    for message in messages:
        if not isinstance(message, ToolMessage) or message.name not in {"web_search", "github_search", "tavily_search", "tavily_extract"}:
            continue
        if message.status == "error":
            continue
        try:
            data = json.loads(message.text)
        except ValueError:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            continue
        for item in data["results"]:
            url = item.get("url") if isinstance(item, dict) else None
            if isinstance(url, str) and url.startswith(("https://", "http://")):
                urls.add(url.strip().rstrip("/"))
    return urls


def verify_research_result(result: ResearchResult, messages) -> ResearchResult:
    """回传前核对委派要求的仓库字段，补回结构化提取遗漏的事实。"""
    request = next((message.text for message in messages if isinstance(message, HumanMessage)), "")
    fields = {
        "license": (r"license|spdx|许可证|许可协议|开源协议", "许可证"),
        "language": (r"主要语言|主要编程语言|编程语言|primary language|main language", "主要语言"),
    }
    requested = [key for key, (pattern, _) in fields.items() if re.search(pattern, request, re.IGNORECASE)]
    if not requested:
        return result
    repository = _repository_evidence(messages, request)
    if not repository:
        return result

    facts = list(result.facts)
    additions = []
    for key in requested:
        value = repository.get(key)
        if not isinstance(value, str) or value.strip().upper() in {"", "NOASSERTION", "NONE"}:
            continue
        pattern, label = fields[key]
        value = value.strip()
        if any(
            fact.source_url.rstrip("/").casefold() == repository["url"].rstrip("/").casefold()
            and re.search(pattern, fact.fact, re.IGNORECASE)
            and re.search(rf"(?<![\w-]){re.escape(value)}(?![\w-])", fact.fact, re.IGNORECASE | re.ASCII)
            for fact in facts
        ):
            continue
        text = f"GitHub 仓库元数据中的{label}为 {value}"
        if len(text) <= 60:
            additions.append(ResearchFact(fact=text, source_url=repository["url"]))
    if not additions:
        return result
    # 用户明确要求的字段优先于额外背景，保留原有事实及来源。
    return result.model_copy(update={"facts": [*additions, *facts][:5]})


def recover_research_result(arguments: dict) -> ResearchResult:
    """保留校验通过的核心事实，简化过长的信息缺口，避免格式问题中断完成通知。"""
    facts = []
    skipped = False
    for item in arguments.get("facts") or []:
        try:
            facts.append(ResearchFact.model_validate(item))
        except ValidationError:
            skipped = True

    gaps = [str(item) for item in arguments.get("information_gaps") or []]
    if skipped:
        gaps.insert(0, "部分事实不符合输出格式，未纳入结论。")
    if not facts and not gaps:
        gaps.append("结构化提取未成功，暂无可确认的核心事实。")

    return ResearchResult(
        product=str(arguments.get("product") or "未提取")[:50],
        dimension=str(arguments.get("dimension") or "调研维度未提取")[:50],
        facts=facts[:5],
        information_gaps=[gap if len(gap) <= 60 else gap[:59] + "…" for gap in gaps[:2]],
    )


@after_agent
async def publish_research_result(state, runtime):
    """调研结束时保存结构化 JSON，并以最终消息回传核心结论和资料路径。"""
    result = state.get("structured_response")
    if result is None and state.get("jump_to") == "end":
        # 超限时直接报告缺口，避免结构化提取再次调用模型。
        payload = {"status": "error", "error": "调研已达到调用上限，未获得完整的结构化结果。"}
        return {"messages": [AIMessage(content=json.dumps(payload, ensure_ascii=False))]}
    if result is None:
        # 部分模型会直接返回文本，补一次结构化提取以满足既定输出约束。
        last_message = state["messages"][-1]
        try:
            extracted = await model.with_structured_output(
                ResearchResult, method="function_calling", include_raw=True
            ).ainvoke([
                SystemMessage(content="根据已有调研结论提取核心事实及其来源，遵守输出字段限制。不得补充原文未提供的信息。"),
                HumanMessage(content=last_message.content),
            ])
            result = extracted["parsed"]
            if result is None:
                raw_calls = extracted["raw"].tool_calls
                arguments = raw_calls[0]["args"] if raw_calls else {}
                result = recover_research_result(arguments)
        except Exception as error:
            logger.warning("结构化提取失败：%s", type(error).__name__)
            result = recover_research_result({})
    result = verify_research_result(ResearchResult.model_validate(result), state["messages"])
    urls = _source_urls(state["messages"])
    facts = [fact for fact in result.facts if fact.source_url.strip().rstrip("/") in urls]
    if not facts:
        payload = {"status": "error", "error": "调研未取得可核实的来源。"}
        return {"messages": [AIMessage(content=json.dumps(payload, ensure_ascii=False))]}
    if len(facts) != len(result.facts):
        gaps = ["部分结论缺少本次检索返回的来源，已省略。", *result.information_gaps]
        result = result.model_copy(update={"facts": facts, "information_gaps": gaps[:2]})
    research_path = artifact_path("research", "json")
    saved = await backend.awrite(research_path, result.model_dump_json(indent=2))
    payload = ResearchArtifact(
        **result.model_dump(),
        research_path=saved.path if not saved.error else None,
        storage_error=saved.error,
    )
    return {
        "structured_response": payload,
        "messages": [AIMessage(content=payload.model_dump_json(exclude_none=True))],
    }
