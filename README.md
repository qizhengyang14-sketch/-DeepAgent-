# 基于DeepAgent架构的竞品分析智能体

本项目是一个基于 **DeepAgents + LangGraph** 的本地竞品分析工作台。输入要比较的产品和关注的维度，系统会先给出调研计划。你可以修改范围、确认执行或拒绝计划。调研完成后，可以下载报告、追问数据来源，或沿用已有资料生成图表和演示文稿，有不足处还请指正。

![竞品分析工作台，已填入飞书与企业微信的对比需求](workspace.png)

## 一次调研如何完成

> 对比飞书与企业微信的协作功能和定价。请区分免费版与付费版，列出官方来源，生成 Markdown 报告和 Excel 对比表。

1. **确认计划**。主智能体将需求拆成调研步骤。用户可以在工作台修改待办，例如把定价范围限定为中国大陆。首次提交和变更方案都会暂停执行，等待审核。
2. **并行取证**。研究子智能体按产品和维度检索公开网页，每批默认最多并行 3 个调研任务，可在 `config.py` 中设置 `RESEARCH_PARALLELISM` 调整。开源项目还可以通过 GitHub API 查询仓库、代码和 Issues。遇到限流时，研究子智能体停止检索并整理已有证据。系统优先复用当前会话已有的调研结果，补查缺失信息并标明来源。
3. **分析与交付**。主智能体将分析任务提交到后台，分析子智能体在独立沙箱中计算指标、生成表格或图表。报告子智能体可先根据已有调研资料撰写报告。后台分析结束后，工作台自动显示结果，用户可以继续要求整合到报告中。
4. **追问与修订**。可以继续询问某项价格的依据，或要求补充一个竞品。系统支持按任务 ID 分页回查原始消息和工具结果，修订后的报告另存为新文件。

## 系统架构

```mermaid
flowchart TB
    UI["Orbit 工作台 · 5173"] -->|提交需求、审批、轮询| API["FastAPI · 8000"]
    API -->|SSE 进度与结果、文件下载| UI
    API -->|登记任务、查询子任务关联| PG[("PostgreSQL")]
    API -->|入队、读取事件| R[("Redis · 队列与会话锁")]

    subgraph W["Agent Worker · 默认 3 个"]
        A["主智能体"]
        A -->|task| B["researcher · 网页与 GitHub 调研"]
        A -->|task| D["report_writer · Markdown 报告"]
    end
    R -->|任务通知| A
    A -->|发布事件| R
    A <-->|认领任务、读写长短期记忆| PG

    subgraph Server["LangGraph Agent Server · 2024"]
        S["Agent Protocol 接口"]
        S --> C["analysis · 异步分析"]
        S -. 注册 .-> BR["researcher"]
        S -. 注册 .-> DR["report_writer"]
    end
    A -->|start_async_task / update_async_task| S
    API -->|查询与停止后台分析| S
    S -->|线程与运行记录| DB[(".langgraph_api · SQLite")]
    S -->|完整检查点 · analysis_checkpoints| PG
    C -->|独占预热沙箱| Sandbox["OpenSandbox"]
    Sandbox -->|图表、表格、演示文稿| F["共享工作区 · src/download"]
    B -->|调研资料| F
    D -->|报告| F
    API -->|读取交付文件| F
```

图中实线表示实际调用或数据流，虚线表示图注册。调研和报告子智能体由 Worker 直接调用，后台分析通过 Agent Server 执行。PostgreSQL 通过条件更新保证同一任务只有一个 Worker 能认领。Redis 会话锁在执行期间自动续期，避免同一会话并发修改状态。工作台通过 SSE 接收文本、待办、审批和后台任务 ID。主智能体结束回复后，工作台仍会每 2 秒查询后台分析状态。

## 核心机制

| 机制 | 实现 |
| --- | --- |
| [计划审批](src/agent/middleware/plan_review.py) | 基于 LangGraph 中断与恢复机制。若模型在同一批调用中提交新计划并尝试执行，先拦截执行请求，等待用户确认。 |
| [调用限额](src/agent/middleware/call_limits.py)与[错误处理](src/agent/middleware/tool_errors.py) | 主智能体每轮最多调用模型 25 次、工具 35 次。并行调用提前预留额度。工具异常转为脱敏提示，同一工具以相同参数连续失败 3 次后拦截重复调用。 |
| [短期记忆与上下文压缩](src/agent/middleware/task_compaction.py) | PostgreSQL 按会话保存检查点。切换任务时后台生成摘要，后续模型调用使用摘要替换已交付任务的消息，原文仍可回查。 |
| [长期记忆](src/agent/backends/workspace.py) | 按组织、助手和用户划分命名空间。用户空间按目录保存偏好、项目技术栈和研究笔记。每轮刷新固定记忆，按问题检索相关笔记，最多注入 6,000 字符。 |
| [沙箱预热](src/agent/backends/sandbox_pool.py) | 分析服务默认预热 2 个容器并预装 Skills。领取时检查空闲时长、技能版本和健康状态。每次分析独占一个容器，结束后销毁并异步补充。 |

## 分析 Skills

后台分析智能体 `analysis` 从 [src/skills/](src/skills/) 加载技能。预热时，系统把每个含 `SKILL.md` 的一级子目录完整上传到沙箱的 `/skills/`。智能体根据任务和技能描述选择合适的说明与脚本。

| 本地 Skill | 用途 | 来源 | 本地许可证 |
| --- | --- | --- | --- |
| [data-analysis](src/skills/data-analysis/SKILL.md) | 清洗表格和 JSON 数据，做统计分析、时间序列分析和可视化 | [Skill Foundry · JPeetz/agent-skills](https://github.com/JPeetz/agent-skills/tree/main/skills/data/data-analysis) | [MIT](src/skills/data-analysis/LICENSE) |
| [chart](src/skills/chart/SKILL.md) | 设计和检查科学图表，处理多面板布局、缺失值、色彩对比和导出 | [K-Dense Inc. · scientific-visualization](https://github.com/K-Dense-AI/scientific-agent-skills/tree/main/skills/scientific-visualization) | [MIT](src/skills/chart/LICENSE.md) |
| [chart-generation](src/skills/chart-generation/SKILL.md) | 用 Python 生成折线图、柱状图、定位矩阵和对比图，导出 PNG 或 SVG | [michaelboeding/skills 中的对应版本](https://github.com/michaelboeding/skills/tree/master/skills/chart-generation) | [MIT](src/skills/chart-generation/LICENSE) |
| [xlsx](src/skills/xlsx/SKILL.md) | 创建、编辑和校验电子表格，处理公式、格式和图表 | [Anthropic · skills/xlsx](https://github.com/anthropics/skills/tree/main/skills/xlsx) | [Apache 2.0](src/skills/xlsx/LICENSE.txt) |
| [pptx](src/skills/pptx/SKILL.md) | 读取、生成和编辑演示文稿，检查版面和文件结构 | [Anthropic · skills/pptx](https://github.com/anthropics/skills/tree/main/skills/pptx) | [Apache 2.0](src/skills/pptx/LICENSE.txt) |

### 添加或替换 Skill

1. 将新技能放在 `src/skills/<技能名>/`。替换已有技能时，把旧目录移出 `src/skills/`，避免两个版本同时加载。
2. 在目录根部保留 `SKILL.md`，填写 `name` 和 `description`，并保留说明中引用的脚本、资源及许可证。若需要新增系统依赖或 Python 包，更新 [沙箱 Dockerfile](src/agent/backends/Dockerfile) 并重新构建镜像。
3. [沙箱池](src/agent/backends/sandbox_pool.py) 在领取容器时会检查技能文件列表和修改时间。技能有变动时会淘汰旧的预热容器。更换镜像后重启 `main.py`，让新容器使用更新后的依赖。

## 本地启动

使用 Python 3.11。首次配置时准备 PostgreSQL、Redis 和 OpenSandbox Server。PostgreSQL 用户需要有建表权限。在 OpenSandbox 使用的 Docker 环境中构建分析镜像。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
docker build -t analysis-sandbox:1.0 -f src/agent/backends/Dockerfile src/agent/backends
```

在 [config.py](config.py) 中设置 Worker 数量、调研并发、沙箱预热和调用预算。修改后重启服务生效。

按 [连接配置模板](.env.example) 填写模型名称、接口地址、密钥、数据库连接和 OpenSandbox 服务密钥。网页搜索使用博查的 `SEARCH`。GitHub 搜索可配置 `GITHUB_TOKEN`，Langfuse 追踪按需启用。

Tavily 默认关闭。需要网页搜索和正文提取时，在 `.env` 填写 `TAVILY_API_KEY`，将 `config.py` 中的 `ENABLE_TAVILY` 设为 `True`，重启后调研智能体会加载 `tavily_search` 和 `tavily_extract`。

```powershell
python main.py
```

主入口先检查端口，再检测 PostgreSQL、Redis 和 OpenSandbox。已经运行的服务直接复用。若本地服务未运行，Windows 默认启动 Docker Desktop、已有的 `agent-postgres` 与 `agent-redis` 容器及 Ubuntu WSL 中的 `~/.local/bin/opensandbox-server --config ~/.sandbox.toml`。容器名称和 WSL 发行版可在 `config.py` 中配置。远程服务只检查连接。首次使用前需要创建好容器并配置 OpenSandbox。按 Ctrl+C 时只停止应用服务，数据库、缓存与 OpenSandbox 继续运行。

依赖就绪后依次启动 LangGraph 分析服务（2024）、FastAPI（8000）、3 个 Worker 和静态前端（5173）。打开 [工作台](http://127.0.0.1:5173/) 或 [API 文档](http://127.0.0.1:8000/docs)。

每个 Worker 同时执行一个任务。多个浏览器窗口共用后端队列，同一会话一次只执行一个主任务。新要求默认排队，可点击「立即执行」中断当前执行，保留已完成的对话和调研资料。使用 `python main.py --workers 4` 可调整完整启动时的 Worker 数量。

分析服务共享沙箱池，可在 `config.py` 中调整 `SANDBOX_POOL_SIZE`。不同会话仍共用模型和搜索服务的请求额度。

### 后台分析

完整启动会在本地 2024 端口运行 LangGraph Agent Server。主智能体在取得用户批准后通过 `start_async_task` 提交分析任务，随即返回任务 ID。工作台按任务 ID 轮询状态，自动展示结果和下载链接。主智能体可以继续处理其他需求。

后台分析卡片支持单独停止。点击「补充需求」可以在原会话追加要求。确认新计划后，`update_async_task` 使用 `interrupt` 策略中断仍在执行的分析，沿用子任务 ID 和对话历史启动新执行。

LangGraph 使用本地开发模式，注册分析、调研和报告三个子智能体。主智能体由 Worker 运行，调研和报告仍由 Worker 直接调用，后台分析通过 Agent Server 执行。分析图通过 LangGraph 自定义检查点接口将完整检查点、通道数据和待处理写入保存到 PostgreSQL 的 `analysis_checkpoints` schema。首次启动需有创建 schema 的权限。线程和运行记录仍由本地 `.langgraph_api/` 管理。历史 SQLite 检查点不会自动迁移。

主任务运行中或待审批时，点击「排队发送」追加要求。消息默认按顺序执行。点击排队消息旁的「立即执行」可优先处理该条消息，其他消息保持原顺序。Worker 会取消旧执行并释放资源，随后在原会话中根据已有对话和最新要求继续。原审批失效，涉及调研、分析或交付的新计划仍需审批。点击「停止任务」会结束当前执行。排队中的任务会被跳过，执行中的任务由 Worker 取消并释放资源。显示「已停止」后，可以在原会话继续提问。已生成的文件仍保留。

工作台和 API 默认仅监听本机地址，面向本地单用户使用。删除会话需二次确认，清理对应的短期记忆和运行记录，保留长期记忆和已生成的文件。
