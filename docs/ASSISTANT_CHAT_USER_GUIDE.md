# 智能助手「问小悟」使用说明

本文说明：**用户在已登录前提下**，通过 dashboard 的「问小悟」抽屉（`AssistantDrawer`）发起对话时，系统能提供哪些能力，以及哪些问题会 **自动附带本站后台数据**。

当前默认后端是 **DSH（方案 A）**：请求经 quant-api BFF `/api/assistant/*` 以内部 key 转发到 orchestrator，
再进入**当前用户自己的常驻 DSH 租户容器**（`dsh-w-*`），复用该用户的 DSH 原生会话、工具、MCP、
额度（`dsh_llm`）与权限配置。也就是说，在页面上问「问小悟」和直接打开 DSH 前端使用是同一套能力、
同一份会话历史，权限上不做区分。Hermes 仅作为回退：设置 `ASSISTANT_BACKEND=hermes` 时恢复旧路径。

---

## 1. 通用对话（任意话题）

助手会基于当前用户 DSH workspace 的配置回答任意问题：解读概念、梳理逻辑、写作辅助、使用 DSH 工具等。
普通问答不保证自动附带本站数据库中的行情或个股专有数据；需要数据时由 DSH 工具/MCP 按需查询，或命中下文自动注入场景。

---

## 2. 自动附带「连板天梯」数据的问法

当用户消息中出现若干 **与涨停梯队相关的措辞** 时，后台会将当日（或最近交易日）**连板天梯 JSON 摘要**附带在发往 DSH 的用户消息上下文中，模型应基于该数据归纳回答。

**示例问法（不必完全一致）：**

- 今天连板天梯怎么样？
- 看一下涨停梯队、几连板分布
- 今日连板股高度如何？

**数据来源：** 与接口 `GET /api/hermes-tools/ladder/daily`（及站内天梯逻辑）同源。

---

## 3. 自动附带「自选股深度分析历史」的问法

当用户消息中出现 **与历史分析报告相关的措辞** 时，后台会读取 **当前登录用户** 在 `analysis_history` 中的记录（与 **`GET /api/analysis-history`** 同源），按时间倒序取近期若干条，并摘要附带在上下文中。

**示例问法：**

- 我之前做过哪些自选股深度分析？
- 看一下我的深度分析历史 / 分析历史记录
- 帮我总结一下最近的深度分析结论

若消息中包含 **A 股代码**（如 `600519` 或 `600519.SH`），通常会 **按该标的过滤** 历史记录。

**数据来源：** `GET /api/analysis-history`（需登录；仅本人数据）。

---

## 4. 同时使用多个数据源

若一句话 **同时命中** 连板类关键词与分析历史类关键词，两段内容会与页面上下文（当前 tab / 标的）一起合并进**同一条用户消息的前置上下文**，再送给 DSH；不会修改或限制 DSH 的系统提示、工具与权限。

---

## 5. 权限、会话与限制

- **准入：** 与 DSH 前端一致。账号需在 `/var/lib/dsh-poc/grants.json` 有对应 `quant` pack grant，且 workspace 已初始化、未超额度。
  无权限 / 未初始化 / 超额时抽屉会显示原因并禁用发送，但历史会话仍可查看。
- **历史：** 页面新建的会话就是用户 DSH 工作区里的真实会话，DSH 前端能看到并继续；反向的 DSH 原生会话也会出现在抽屉历史里。
  旧版 BFF 本地会话会通过标题/会话映射继续展示，首次续聊时把此前本地记录作为上下文前缀带入。
- **权限边界：** 不额外裁剪 DSH 工具或用更严格的系统提示。「问小悟」能做的与用户在 DSH 页面能做的相同。
- **审批限制：** DSH 默认工具审批策略为 `ask`；dashboard 抽屉暂无审批/用户提问 UI，需要审批的工具调用可能停在等待状态，需到 DSH 工作区打开同一会话继续。
- **实时性：** 「天梯」「分析历史」均来自 **本站已落库数据**，不是交易所逐笔推送；关键词匹配表述过于不同时可能不触发注入。
- **容器生命周期：** 查看会话列表/历史不会主动启动空闲已停的 workspace；发送消息、重命名或归档会按需拉起（受空闲回收与额度约束）。
- **长度：** 单次注入有字符上限（防止超出模型上下文）；超长时会截断并标注截断说明。

---

## 6. 开发与运维（可选阅读）

| 说明 | 位置 |
|------|------|
| BFF 后端切换与环境变量 | `quantFinance/routers/assistant_bff.py`（`ASSISTANT_BACKEND=dsh|hermes`、`DSH_ASSISTANT_URL`、`DSH_ASSISTANT_INTERNAL_KEY`） |
| 连板/分析历史注入与上下文前缀 | 同上（`_LADDER_TRIGGERS`、`_ANALYSIS_HISTORY_TRIGGERS`、`_build_dsh_user_message`） |
| orchestrator 内部 assistant API | `dsh-platform/gateway/orchestrator.js`（`/internal/assistant/*`） |
| DSH Host 插件 | `dsh-platform/plugins/quant-assistant/lib/index.js` |
| 环境变量示例 | `quantFinance/.env.template`、`dsh-platform/README.md` |

扩展助手能力时，优先沿用现有 DSH workspace 的工具/MCP 与 BFF 上下文注入，而不是绕过 DSH 直接调 LLM。
