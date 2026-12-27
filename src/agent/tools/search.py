import os
from typing import Annotated

import requests
from pydantic import Field, StringConstraints


def web_search(
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)],
    count: Annotated[int, Field(strict=True, ge=1, le=50)] = 5,
    freshness: str = "noLimit",
) -> dict:
    """联网搜索公开网页，获取实时信息、网页摘要和来源链接。

    Args:
        query: 搜索关键词或具体问题。
        count: 返回结果数量，范围为 1 到 50，默认 5。
        freshness: 时间范围，可使用 noLimit、oneDay、oneWeek、
            oneMonth、oneYear，或指定日期和日期范围。
    """
    api_key = os.getenv("SEARCH")
    if not api_key:
        return {"error": "请在 .env 中配置博查搜索 API Key（SEARCH）。"}

    # 直接使用 Python 函数时不会经过 LangChain 的参数模型。
    if not isinstance(query, str) or not query.strip() or type(count) is not int or not 1 <= count <= 50:
        return {"error": "搜索词不能为空，count 必须是 1 到 50 的整数。"}

    try:
        response = requests.post(
            "https://api.bocha.cn/v1/web-search",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "query": query,
                "count": count,
                "freshness": freshness,
                "summary": True,
            },
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()
    except requests.HTTPError as error:
        return {"error": f"博查搜索请求失败，HTTP {error.response.status_code}。"}
    except requests.RequestException:
        return {"error": "博查搜索服务连接失败或响应无效，请稍后重试。"}

    if str(data.get("code")) != "200":
        return {"error": f"博查搜索失败，状态码：{data.get('code')}。"}

    pages = (data.get("data") or {}).get("webPages") or {}
    results = [
        {
            "title": page.get("name"),
            "url": page.get("url"),
            "summary": page.get("summary") or page.get("snippet"),
            "site_name": page.get("siteName"),
            "published_at": page.get("datePublished"),
        }
        for page in (pages.get("value") or [])
    ]
    return {"query": query, "results": results}
