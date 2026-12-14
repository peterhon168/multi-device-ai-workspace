# 跨平台多 Agent 统一 AI 工作区

一套可自托管、可审计的跨设备协作骨架：把规则、技能、模型选择、项目交接和对话索引分开管理。目标是避免切机丢上下文、工具规则分叉，以及敏感数据在本地模型离线时误发云端。

```mermaid
flowchart LR
  W[Windows] --> G[Git / refs-wip]
  M[macOS] --> G
  C[ChromeOS] --> G
  G --> N[NAS 隔离存储]
  W --> V[Memory Vault MCP]
  M --> V
  V --> I[inbox 分片]
  I --> R[只读审阅 / 人工合并]
  C --> X[Linux 算力池]
  X --> Q[角色槽位 / 隐私门禁]
  Q --> L[本地模型]
  Q --> O[已授权云模型]
```

| 维度 | 支持方式 | 边界 |
|---|---|---|
| Windows / macOS / ChromeOS / Linux | Python 标准库、Git、SSH；ChromeOS 可走浏览器或 Linux 容器 | 需本机 Python 和 Git |
| Antigravity / Codex / Claude Code / PiAgent / Hermes | 通用规则和技能目录，归档按各源格式适配 | 各客户端功能和数据格式可能变化 |
| 多模型 | 角色配置、模型配置、隐私选择分开 | 门禁脚本只返回决策，不自动约束其他客户端 |

## 文件
- `AGENTS.md`、`START_HERE.md`：协作与接入。
- `docs/`：架构、长期记忆、归档方案。
- `models/`、`standards/`：示例配置与可生成项目视图。
- `skills/`、`scripts/`：四个技能与标准库工具。
- `archive/`：只读采集、在线备份与 FTS 搜索。

## Quick Start

需要 Python 3.9+、Git，以及启用 FTS5 的 SQLite。配置使用 **JSON 语法的 YAML 子集**，可由 Python 标准库读取；不要直接改成普通 YAML。配置示例不是自动加载的服务配置。

```sh
python scripts/skill_sync.py --update-lock
python scripts/render_console.py
python scripts/skill_sync.py --dry-run --target ./local-skills
python scripts/wake_sync_check.py --workspace .
python scripts/model_router_guard.py --role private-fast --privacy P2
python -m unittest discover -s archive -p test_chat_harvester.py
python -m unittest discover -s tests
```

路由命令在本地服务未启动时返回 `QUEUE_LOCAL_WAIT`（退出码 2），这是预期阻断。启动自己授权的本地服务后，可调整 `models/models.example.yaml` 或传 `--models`。白名单通过 `ALLOWED_LOCAL_HOSTS` 或 `--allowed-local-hosts` 设置。

## 重要安全边界
- 门禁不是防火墙或代理；业务调用必须强制执行其决策。白名单域名仅做名称匹配，不验证 DNS 归属或服务身份；生产应使用可信 IP、TLS 身份验证与网络出口隔离。避免私密内容发送到不可信端点。
- `handoff_now.py` 按文件名排除部分常见密钥，并不能发现所有秘密。推送前必须自行审阅快照；脚本默认只在本地创建 `refs/wip` 引用，仅在显式传入 `--push` 时才推送到远端。
- 归档可能包含敏感对话，即使进行了规则脱敏仍需加密、访问控制和人工复核。不要把归档或数据库提交 Git。
- 示例不部署 MCP、Syncthing、模型服务、NAS ACL 或 Web UI；这些是集成设计，不应误认为本仓库已经提供。
