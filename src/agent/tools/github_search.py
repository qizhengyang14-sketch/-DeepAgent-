import os
from datetime import datetime, timezone
from typing import Annotated, Literal

import requests
from pydantic import Field, StringConstraints


def github_search(
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)],
    search_type: Literal["repositories", "code", "issues"] = "repositories",
    count: Annotated[int, Field(strict=True, ge=1, le=20)] = 5,
) -> dict:
    """使用 GitHub 官方 API 搜索开源仓库、源代码、Issues 和 Pull Requests。

    Args:
        query: GitHub 搜索关键词和限定条件，例如 deepagents org:langchain-ai，
            或 middleware repo:langchain-ai/deepagents language:Python，
            或 checkpoint repo:langchain-ai/deepagents is:issue。
        search_type: repositories 查询仓库指标，code 检索代码片段，
            issues 检索问题反馈和 Pull Requests。
        count: 返回结果数量，范围为 1 到 20，默认 5。
    """
    # 直接使用 Python 函数时不会经过 LangChain 的参数模型。
    if not isinstance(query, str) or not query.strip() or type(count) is not int or not 1 <= count <= 20:
        return {"error": "搜索词不能为空，count 必须是 1 到 20 的整数。"}
    if search_type not in ("repositories", "code", "issues"):
        return {"error": "search_type 必须是 repositories、code 或 issues。"}

    headers = {"Accept": "application/vnd.github+json"}
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if search_type == "code":
        headers["Accept"] = "application/vnd.github.text-match+json"

    try:
        response = requests.get(
            f"https://api.github.com/search/{search_type}",
            headers=headers,
            params={"q": query, "per_page": count},
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()
    except requests.HTTPError as error:
        status = error.response.status_code
        if status == 401:
            return {"error": "GitHub API 需要有效的身份认证，请配置 GITHUB_TOKEN。"}
        if status in (403, 429) and error.response.headers.get("X-RateLimit-Remaining") == "0":
            return {"error": "GitHub API 请求额度已用完。请配置 GITHUB_TOKEN，或等待额度重置。"}
        if status in (403, 429):
            return {"error": f"GitHub API 拒绝访问或达到限额（HTTP {status}），请检查权限和额度。"}
        if status == 422:
            return {"error": "GitHub 搜索条件无效（HTTP 422），请检查搜索关键词和限定条件。"}
        return {"error": f"GitHub 搜索请求失败，HTTP {status}。"}
    except requests.RequestException:
        return {"error": "GitHub API 连接失败或响应无效，请稍后重试。"}

    results = []
    for item in data.get("items", []):
        if search_type == "repositories":
            result = {
                "name": item["full_name"],
                "url": item["html_url"],
                "description": item.get("description"),
                "stars": item.get("stargazers_count"),
                "forks": item.get("forks_count"),
                "open_issues_count": item.get("open_issues_count"),
                "license": (item.get("license") or {}).get("spdx_id"),
                "language": item.get("language"),
                "homepage": item.get("homepage"),
                "updated_at": item.get("updated_at"),
                "pushed_at": item.get("pushed_at"),
                "archived": item.get("archived"),
                "fork": item.get("fork"),
            }
        elif search_type == "code":
            result = {
                "repository": item["repository"]["full_name"],
                "path": item["path"],
                "url": item["html_url"],
                "matched_fragments": [
                    match.get("fragment", "")[:1000]
                    for match in item.get("text_matches", [])[:3]
                ],
            }
        else:
            result = {
                "title": item["title"],
                "url": item["html_url"],
                "type": "pull_request" if "pull_request" in item else "issue",
                "state": item.get("state"),
                "body": (item.get("body") or "")[:1000],
                "comments": item.get("comments"),
                "created_at": item.get("created_at"),
                "updated_at": item.get("updated_at"),
            }
        results.append(result)

    return {
        "query": query,
        "search_type": search_type,
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "total_count": data.get("total_count"),
        "incomplete_results": data.get("incomplete_results", False),
        "results": results,
    }
