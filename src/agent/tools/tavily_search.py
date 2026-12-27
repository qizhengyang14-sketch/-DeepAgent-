import os
from typing import Literal
from urllib.parse import urlsplit

import requests

from config import SEARCH_TIMEOUT_SECONDS


def _tavily_request(endpoint: str, payload: dict) -> dict:
    api_key = os.getenv("TAVILY_API_KEY") or os.getenv("TAVILY")
    if not api_key:
        return {"error": "请在 .env 中配置 Tavily API Key（TAVILY_API_KEY）。"}

    try:
        response = requests.post(
            f"https://api.tavily.com/{endpoint}",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=SEARCH_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()
    except requests.HTTPError as error:
        status = error.response.status_code
        if status in (401, 403):
            return {"error": f"Tavily 身份认证失败（HTTP {status}），请检查 API Key。"}
        if status in (429, 432, 433):
            return {"error": f"Tavily 请求受限或额度不足（HTTP {status}）。"}
        return {"error": f"Tavily 请求失败，HTTP {status}。"}
    except requests.RequestException:
        return {"error": "Tavily 服务连接失败或响应无效，请稍后重试。"}


def tavily_search(
    query: str,
    count: int = 5,
    include_domains: list[str] | None = None,
    search_depth: Literal["basic", "advanced"] = "basic",
) -> dict:
    """使用 Tavily 搜索网页和技术文档，可限定官网域名。

    Args:
        query: 搜索关键词或具体问题，英文技术文档可使用准确的英文关键词。
        count: 返回结果数量，范围为 1 到 20，默认 5。
        include_domains: 仅搜索指定域名，例如 ["docs.langchain.com", "langchain.com"]。
        search_depth: basic 为常规检索，advanced 为深入检索。
    """
    if not query.strip() or not 1 <= count <= 20:
        return {"error": "搜索词不能为空，count 必须在 1 到 20 之间。"}

    payload = {
        "query": query,
        "max_results": count,
        "search_depth": search_depth,
        "include_answer": False,
        "include_raw_content": False,
        "include_published_date": True,
    }
    if include_domains:
        payload["include_domains"] = include_domains
        payload["include_domains_mode"] = "restrict"

    data = _tavily_request("search", payload)
    if "error" in data:
        return data

    return {
        "query": query,
        "results": [
            {
                "title": item.get("title"),
                "url": item.get("url"),
                "content": (item.get("content") or "")[:2000],
                "published_at": item.get("published_date"),
                "score": item.get("score"),
            }
            for item in data.get("results", [])
        ],
    }


def tavily_extract(
    url: str,
    query: str,
    extract_depth: Literal["basic", "advanced"] = "basic",
) -> dict:
    """读取指定公开网页的相关正文，用于核验产品信息和技术文档。

    Args:
        url: 已知的官网或公开文档完整 HTTP/HTTPS 链接。
        query: 需要在网页中核验的具体事实或主题。
        extract_depth: basic 为常规提取，advanced 可提取更多页面内容和表格。
    """
    try:
        parsed_url = urlsplit(url)
    except ValueError:
        return {"error": "请提供有效的 HTTP 或 HTTPS 网页链接。"}
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        return {"error": "请提供有效的 HTTP 或 HTTPS 网页链接。"}
    if not query.strip():
        return {"error": "请明确需要从网页核验的主题。"}

    data = _tavily_request(
        "extract",
        {
            "urls": [url],
            "query": query,
            "chunks_per_source": 3,
            "extract_depth": extract_depth,
            "format": "markdown",
        },
    )
    if "error" in data:
        return data

    results = []
    for item in data.get("results", []):
        content = item.get("raw_content") or ""
        results.append({
            "url": item.get("url"),
            "content": content[:5000],
            "truncated": len(content) > 5000,
        })

    return {
        "results": results,
        "failed_results": data.get("failed_results", []),
    }
