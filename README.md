# DeepAgent · 竞品分析智能体

DeepAgent 是一个基于 **DeepAgents + LangGraph** 的本地竞品分析工作台。输入要比较的产品和关注的维度，系统会先给出调研计划。你可以修改范围、确认执行或拒绝计划。调研完成后，可以下载报告、追问数据来源，或沿用已有资料生成图表和演示文稿。

![竞品分析工作台，已填入飞书与企业微信的对比需求](docs/workspace.png)

## 一次调研如何完成

> 对比飞书与企业微信的协作功能和定价。请区分免费版与付费版，列出官方来源，生成 Markdown 报告和 Excel 对比表。

1. **确认计划**。主智能体将需求拆成调研步骤。用户可以在工作台修改待办，例如把定价范围限定为中国大陆。首次提交和变更方案都会暂停执行，等待审核。
2. **并行取证**。研究子智能体按产品和维度检索公开网页，每批默认最多并行 3 个调研任务，可在 `.env` 中设置 `RESEARCH_PARALLELISM` 调整。开源项目还可以通过 GitHub API 查询仓库、代码和 Issues。遇到限流时，研究子智能体停止检索并整理已有证据。系统优先复用当前会话已有的调研结果，补查缺失信息并标明来源。
3. **分析与交付**。主智能体将分析任务提交到后台，分析子智能体在独立沙箱中计算指标、生成表格或图表。报告子智能体可先根据已有调研资料撰写报告。后台分析结束后，工作台自动显示结果，用户可以继续要求整合到报告中。
4. **追问与修订**。可以继续询问某项价格的依据，或要求补充一个竞品。系统支持按任务 ID 分页回查原始消息和工具结果，修订后的报告另存为新文件。

## 系统架构

```mermaid
flowchart LR
    UI["Orbit 工作台"] -->|提交需求与审批| API["FastAPI"]
    API -->|SSE 推送进度| UI
    API -->|登记任务| PG[("PostgreSQL")]
    API -->|入队| R[("Redis")]
    R -->|领取任务| W["Agent Worker"]
    W -->|发布事件| R
    R -->|读取事件流| API
    W -->|认领任务与读写记忆| PG
    W --> A["主智能体"]
    A --> B["研究 · 网页与 GitHub"]
    A -->|start_async_task| S["LangGraph Agent Server"]
    S --> C["分析 · OpenSandbox"]
    API -->|按 task_id 查询| S
    A --> D["报告 · Markdown"]
    B --> F["共享工作区"]
    C --> F
    D --> F
```

接入层负责提交任务和转发事件，Worker 负责模型调用。PostgreSQL 通过条件更新保证同一任务只有一个 Worker 能认领。Redis 会话锁在执行期间自动续期，避免同一会话并发修改状态。工作台通过 SSE 接收文本、待办、审批和后台任务 ID。主智能体结束回复后，工作台仍会每 2 秒查询后台分析状态。

## 核心机制

| 机制 | 实现 |
| --- | --- |
| [计划审批](src/agent/middleware/plan_review.py) | 基于 LangGraph 中断与恢复机制。若模型在同一批调用中提交新计划并尝试执行，先拦截执行请求，等待用户确认。 |
| [调用限额](src/agent/middleware/call_limits.py)与[错误处理](src/agent/middleware/tool_errors.py) | 主智能体每轮最多调用模型 25 次、工具 35 次。并行调用提前预留额度。工具异常转为脱敏提示，同一工具以相同参数连续失败 3 次后拦截重复调用。 |
| [短期记忆与上下文压缩](src/agent/middleware/task_compaction.py) | PostgreSQL 按会话保存检查点。切换任务时后台生成摘要，后续模型调用使用摘要替换已交付任务的消息，原文仍可回查。 |
| [长期记忆](src/agent/backends/workspace.py) | 按组织、助手和用户划分命名空间。用户空间按目录保存偏好、项目技术栈和研究笔记。每轮刷新固定记忆，按问题检索相关笔记，最多注入 6,000 字符。 |
| [沙箱预热](src/agent/backends/sandbox_pool.py) | 分析服务默认预热 2 个容器并预装 Skills。领取时检查空闲时长、技能版本和健康状态。每次分析独占一个容器，结束后销毁并异步补充。 |

## 本地实测

以下结果来自特定测试场景，延迟和用量随模型、任务复杂度及服务环境变化。

| 场景 | 测试条件 | 结果 |
| --- | --- | --- |
| 端到端评测 | 50 条独立请求，真实模型与工具，脚本模拟审批 | 49 条通过交付核验，27 条需审批的请求均先提交计划。最终答复耗时 P50 为 7.10 秒，P95 为 76.27 秒 |
| 上下文压缩 | 同一份 23 条消息的历史，连续 5 轮短请求，计入摘要生成成本 | 总用量从 68,650 降至 51,636 token，节省 24.78% |
| 沙箱预热 | 相同脚本单次对照，预热在任务开始前完成 | 任务耗时从 33.37 秒降至 1.58 秒，CSV 和 PNG 文件哈希一致 |
| 调度压测 | 4 个异步 Worker，分离 Redis 连接池，两轮各 256 条突发请求，模拟执行 50 毫秒 | 512 条全部完成，吞吐量 61.06 请求/秒，P50 为 2.10 秒，P99 为 4.16 秒 |

沙箱预热本身耗时 38.97 秒。调度压测使用独立测试配置，接入层 Redis 连接上限为 256。延迟从发起请求计至 SSE 结束，包含排队时间。默认启动 3 个 Worker，可并行处理 3 个不同会话。

## 本地启动

使用 Python 3.11。首次配置时准备 PostgreSQL、Redis 和 OpenSandbox Server。PostgreSQL 用户需要有建表权限。在 OpenSandbox 使用的 Docker 环境中构建分析镜像。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
docker build -t analysis-sandbox:1.0 -f src/agent/backends/Dockerfile src/agent/backends
```

按 [配置模板](.env.example) 填写模型名称、接口地址、密钥、数据库连接和 OpenSandbox 服务密钥。网页搜索使用博查的 `SEARCH`。GitHub 搜索可配置 `GITHUB_TOKEN`，Langfuse 追踪按需启用。

```powershell
python main.py
```

主入口先检查端口，再检测 PostgreSQL、Redis 和 OpenSandbox。已经运行的服务直接复用。若本地服务未运行，Windows 默认启动 Docker Desktop、已有的 `agent-postgres` 与 `agent-redis` 容器及 Ubuntu WSL 中的 `~/.local/bin/opensandbox-server --config ~/.sandbox.toml`。容器名称和 WSL 发行版可在 `.env` 中配置。远程服务只检查连接。首次使用前需要创建好容器并配置 OpenSandbox。按 Ctrl+C 时只停止应用服务，数据库、缓存与 OpenSandbox 继续运行。

依赖就绪后依次启动 LangGraph 分析服务（2024）、FastAPI（8000）、3 个 Worker 和静态前端（5173）。打开 [工作台](http://127.0.0.1:5173/) 或 [API 文档](http://127.0.0.1:8000/docs)。

每个 Worker 同时执行一个任务。多个浏览器窗口共用后端队列，同一会话一次只执行一个主任务。新要求默认排队，可点击「立即执行」中断当前执行，保留已完成的对话和调研资料。使用 `python main.py --workers 4` 可调整完整启动时的 Worker 数量。

分析服务共享沙箱池，可在 `.env` 中调整 `SANDBOX_POOL_SIZE`。不同会话仍共用模型和搜索服务的请求额度。

### 后台分析

完整启动会在本地 2024 端口运行 LangGraph Agent Server。主智能体在取得用户批准后通过 `start_async_task` 提交分析任务，随即返回任务 ID。工作台按任务 ID 轮询状态，自动展示结果和下载链接。主智能体可以继续处理其他需求。

后台分析卡片支持单独停止。点击「补充需求」可以在原会话追加要求。确认新计划后，`update_async_task` 使用 `interrupt` 策略中断仍在执行的分析，沿用子任务 ID 和对话历史启动新执行。

LangGraph 使用本地开发模式，仅注册异步分析图。主智能体、调研和报告子智能体由 Worker 直接加载。分析图通过 LangGraph 自定义检查点接口将完整检查点、通道数据和待处理写入保存到 PostgreSQL 的 `analysis_checkpoints` schema。首次启动需有创建 schema 的权限。线程和运行记录仍由本地 `.langgraph_api/` 管理。历史 SQLite 检查点不会自动迁移。

## 项目目录

| 路径 | 用途 |
| --- | --- |
| [main.py](main.py) | 统一启动入口 |
| [frontend/](frontend/) | 原生 HTML、CSS 和 JavaScript 工作台 |
| [src/api/](src/api/) | FastAPI、会话管理、审批、SSE、文件下载和 Worker |
| [src/agent/](src/agent/) | 主智能体、子智能体、工具、中间件和存储后端 |
| [src/skills/](src/skills/) | 分析、图表、表格和演示文稿所需的技能及许可证 |
| [src/download/](src/download/) | 本地调研资料及交付文件，沿用原路径以便历史会话继续下载 |
| [langgraph.json](langgraph.json) | LangGraph 分析图和服务配置 |
| [src/agent/evaluation/](src/agent/evaluation/) | 独立评测脚本，运行结果仅保存在本地 |
| [docs/](docs/) | 项目截图和设计资料 |

主任务运行中或待审批时，点击「排队发送」追加要求。消息默认按顺序执行。点击排队消息旁的「立即执行」可优先处理该条消息，其他消息保持原顺序。Worker 会取消旧执行并释放资源，随后在原会话中根据已有对话和最新要求继续。原审批失效，涉及调研、分析或交付的新计划仍需审批。点击「停止任务」会结束当前执行。排队中的任务会被跳过，执行中的任务由 Worker 取消并释放资源。显示「已停止」后，可以在原会话继续提问。已生成的文件仍保留。

工作台和 API 默认仅监听本机地址，面向本地单用户使用。删除会话需二次确认，清理对应的短期记忆和运行记录，保留长期记忆和已生成的文件。
