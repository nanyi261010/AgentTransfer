# 第十四阶段：TRAE 扩展 / 命令 API 探测报告

- 状态：只读静态探测完成；未执行 TRAE 命令，未创建会话，未修改本地存储
- 日期：2026-12-04
- 范围：TRAE CN 3.4.28，安装目录 `D:\ai\Trae CN`
- 结论先行：**没有发现公开的 TRAE 扩展 API 或命令，可以把 Passport 历史导入为原生 chat session。`icube.session.teleport` 是唯一的“原生会话迁移”入口，但它依赖服务端 `sid` 与登录，不是本地 Passport 导入。TRAE 原生水合继续保持 `unavailable`。**

---

## 1. 探测方法

本次只做静态只读检查：

- 读取 `product.json`、内置扩展 `package.json`、`vscode.d.ts`。
- 在 `workbench.desktop.main.js` 中检索命令 ID、方法名与调用上下文。
- 在 `resources\app\extensions` 中检索 `vscode.icube` / `icube.*` 的实际使用。
- 没有启动 TRAE UI，没有执行 `vscode.commands.executeCommand`，没有创建/打开/删除任何 chat session。
- 没有修改 `database.db`、`state.vscdb`、snapshot 或任何配置文件。

被检查的关键文件：

| 文件 | 用途 |
| --- | --- |
| `resources\app\product.json` | 内置扩展、API proposal、默认 chat agent 配置 |
| `resources\app\out\vscode-dts\vscode.d.ts` | 扩展宿主公开 API |
| `resources\app\out\vs\workbench\workbench.desktop.main.js` | 工作台命令、session 服务、teleport/export 实现 |
| `resources\app\extensions\ai-completion\dist\extension.js` | `icube` proposed API 的实际使用 |
| `resources\app\extensions\**\dist\*.js` | 其他内置扩展的 `vscode.icube` 使用 |

---

## 2. 公开扩展 API

### 2.1 `vscode.d.ts`

公开 API 里与 chat 相关的入口是：

- `chat.createChatParticipant(id, handler)`：注册一个 chat participant，处理用户请求。
- `ChatRequest` / `ChatResponseStream` / `ChatResult`：participant 的请求与响应。
- `LanguageModelChatProvider`：提供语言模型。
- `ChatRequestTurn` / `ChatResponseTurn`：participant 视角的历史轮次。

**没有**：

- `createChatSession`
- `importChatSession`
- `resumeChatSession`
- `loadSessionFromContent`
- 接受历史消息数组并创建原生 session 的 API

结论：公开扩展 API 只能注册 participant / 模型提供方，不能把一段 Passport 历史注入 TRAE 原生 agent 会话。

### 2.2 `product.json`

- `extensionEnabledApiProposals` 为空对象：没有为第三方扩展启用 chat session 相关的 proposed API。
- `defaultChatAgent` 指向内置 chat agent 配置，不是可导入历史的接口。
- `traeBuiltinExtensions` / `soloBuiltinExtensions` 只列出内置扩展，不提供 session 导入入口。

### 2.3 `icube` proposed API 的实际使用

`ai-completion` 的 `package.json` 声明了 `enabledApiProposals: ["icube"]`，但实际使用集中在：

- `vscode.icube.initInfo`
- `vscode.icube.dataFolderName`
- `vscode.icube.projectInfo`
- `vscode.icube.collectTeaEvent` / `sendEvent` / `report`
- `vscode.icube.onDidChangeUserInfo` / `onDidUpdateDynamicConfig`
- `vscode.icubeNet.fetch`

其他内置扩展也只使用 `icube` 的 telemetry、配置、网络、进程信息能力。**没有发现 `icube.chat`、`icube.session`、`icube.agent` 之类的公开命名空间。**

---

## 3. 工作台内部命令

以下命令/方法存在于 `workbench.desktop.main.js`，但属于内部实现，不是公开扩展 API。

| 命令/方法 | 行为 | 能否用于 Passport 水合 |
| --- | --- | --- |
| `workbench.action.icube.aiChatSidebar.createNewSession` | 创建空 session，然后清空输入框 | 只能建空会话，不能注入历史 |
| `workbench.action.chat.sendToNewChat` | 把当前输入发送到新 chat | 新建对话，不是历史导入 |
| `workbench.action.chat.openSessionWithPrompt.<type>` | 加载/创建指定类型的 session，然后 `sendRequest(resource, prompt, {attachedContext})` | 会发起新请求并执行模型；不是历史注入 |
| `icube.ai.agentImport` | 打开 `icube-modules-ai-import-agent-modal`，参数是 `shareCode` / `region` | 导入共享 agent 定义，不是会话历史 |
| `icube.session.teleport` | 从 URL 读取 `sid`，要求登录，调用 `teleportSession(userId, sid)`，成功后 `switchToSession(session_id)` | **唯一接近原生会话迁移的入口**，但依赖服务端 session id，不是本地 Passport 导入 |
| `workbench.action.icube.aiChatSidebar.exportCurrentSession` | 调用 `exportCurrentChatToFile()` 导出当前 chat | 只有导出，没有对应导入命令 |
| `loadSessionFromContent(e)` | 内部 `ChatService` 方法，接受 `initialData`，创建 session model | 不是命令/API；只由 custom chat editor 的 `options.target.data` 调用，扩展无法直接访问 |

### 3.1 `icube.session.teleport` 的真实语义

静态代码显示：

```text
URL /teleport_session?sid=<session_id>
  -> command icube.session.teleport
  -> checkAuth
  -> getUserInfo()
  -> teleportSession(userId, sid)
  -> switchToSession(result.session_id)
```

错误码包括 `14000002`（分支不匹配，提示切换 branch）等，说明它面向的是：

- 已存在于 TRAE 生态/服务端的 session；
- 有登录用户；
- 可能与 workspace / Git branch 绑定；
- 不是“给一个本地文件就能导入”的接口。

因此它不能直接把 Agent Passport 变成一个原生 TRAE session，除非另外拥有服务端的 session 创建/上传能力。

### 3.2 `loadSessionFromContent` 的边界

这是本次最接近“从内容加载 session”的内部方法：

```text
loadSessionFromContent(initialData)
  -> sessionId = initialData.sessionId ?? newId
  -> acquireOrCreate({initialData, sessionResource, sessionId, canUseTools: true})
```

但：

- 它不是命令，扩展不能通过 `vscode.commands.executeCommand` 调用。
- 唯一调用点是 custom chat editor 的 `options.target.data`，不是公开的 editor API。
- `initialData` 的 schema、持久化格式、session resource 规则都没有公开。
- 直接依赖它等于依赖 TRAE 内部实现，版本升级即可能失效。

结论：静态上存在“从内容加载 session”的内部能力，但没有可用的公开入口；不能作为产品级 attach 方案。

---

## 4. 其他可能路径

### 4.1 `chat -a` / `openSessionWithPrompt`

- `trae-cn chat -a <file>` 可以新建 chat 并附加文件。
- `openSessionWithPrompt` 可以带 `attachedContext` 发送 prompt。

两者都是**新 agent 读取材料**，不是把原 agent 的历史、工具调用、决策注入原生 session。按用户定义，这不算水合。

### 4.2 UI 自动化

可以通过 UI 自动点击“新建会话”、粘贴消息来模拟历史，但：

- 不是 API，版本变化即失效；
- 需要 TRAE 窗口在前台；
- 容易把消息当成新请求触发模型/工具；
- 无法保证顺序、工具调用与结果的配对。

不建议作为产品路径。

### 4.3 逆向加密会话库

`database.db` 不是标准 SQLite，`snapshot` 只是工作区 Git 快照。要写入原生 session 需要：

- 解密/理解私有 schema；
- 处理 session 索引、消息、工具状态、workspace 绑定；
- 承担版本升级与数据损坏风险。

不建议在当前阶段做。

---

## 5. 结论

1. **TRAE 没有公开的扩展 API 或命令可以导入 Passport 历史为原生 chat session。**
2. **`icube.session.teleport` 是唯一的原生会话迁移入口，但需要服务端 `sid`、登录与 workspace/branch 匹配；不是本地文件导入。**
3. **`loadSessionFromContent` 是内部能力，不是公开 API；不能作为稳定集成点。**
4. **`chat -a` / `openSessionWithPrompt` 只能做到材料级附加，属于新 agent 读材料，不满足“同一个 agent 换宿主”。**
5. **TRAE 原生水合继续保持 `unavailable`；`full_agent_transfer` 继续为 `false`。**
6. 当前可落地的 TRAE 能力仍然只有 `attach --target trae_workspace`：恢复隔离工作区与 Passport 材料，不创建聊天会话。

### 什么情况下结论会改变

- TRAE 发布公开的 session import / teleport payload API；
- 出现接受序列化 session content 的公开命令；
- 官方文档说明 `teleportSession` 可接受本地/自定义 session 包；
- TRAE 开放 chat session provider 的 proposed API，并允许第三方提供完整历史。

在出现上述证据前，不再把 TRAE 原生水合列为可实现项。

---

## 6. 建议的下一步

按价值与风险排序：

1. **转向 Claude Code 原生会话探测**：本机存在 `%USERPROFILE%\.claude`，Claude Code 通常有本地 session/JSONL 与 resume 机制，可能比 TRAE 更适合做第二个可水合宿主。
2. **Codex→Codex 跨机可携带验收**：验证同一 Passport 在另一台机器上创建新线程，补齐真正的“可携带”证据；需要第二台机器/账号。
3. **Codex 水合 v1 收口**：修正阶段 13 验收记录中 `readback_status` 的机器口径，继续探测 `thread/read` / `thread/turns/list` 是否能审计注入项。
4. **TRAE 仅保留工作区 attach**：等待官方 API，不再投入原生会话逆向。

---

## 7. 边界声明

- 本次没有执行任何 TRAE 命令；没有创建、打开、删除 chat session。
- 没有修改 `database.db`、`state.vscdb`、snapshot、配置或仓库文件。
- 所有结论来自静态代码/字符串检查；内部命令的实际行为仍以官方实现为准。
- 未运行 A11、最终 `verify.py`，未发布。
- `full_agent_transfer` 仍为 `false`。
