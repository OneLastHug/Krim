# Krim Agent

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/OneLastHug/Krim?quickstart=1)

Krim Agent 是 Python Agent 工作台：在持久对话中运行任务、审批工具、查看执行事实与文件产物，再用人工参考构建数据集、执行评测并比较版本。

后端使用 Python 3.12、SQLite 和单个运行服务；前端使用 React、TypeScript、Tailwind 与 shadcn/Base UI。当前源码版本为 `0.4.0a1`。

## 在线一键体验（GitHub Codespaces）

点击顶部 **Open in GitHub Codespaces** 按钮，GitHub 会在你自己的免费 Codespaces 额度内自动拉起带有 Docker-in-Docker 的云端 Linux 环境并启动 Krim：

- 首次进入时会自动为当前容器生成独立的保险库主密钥和托管管理员登录密钥（不会硬编码进仓库），并在终端中打印预览地址与本次专属登录密钥。
- 打开转发后的 `8765` 端口，粘贴终端中的登录密钥进入工作台，再在「接入与模型」配置你自己的模型端点和 API Key 即可体验。

## 开始使用

运行后端需要 Linux 和 Python 3.12；构建前端需要 Node.js 24.15 以上。WSL 2 可提供 Linux 环境。以下命令在项目目录执行。

用 uv 同步锁定依赖；`sync` 表示同步环境，`--frozen` 表示不改写锁文件：

```bash
uv sync --frozen
```

启动本机 API 与同包网页。统一配置样例和启动说明见 [deployment/krim.yaml.example](deployment/krim.yaml.example) 与 [deployment/CONFIGURATION.md](deployment/CONFIGURATION.md)：

```bash
cp deployment/krim.yaml.example krim.yaml
chmod 600 krim.yaml
uv run --frozen python -m krim_agent serve --config krim.yaml
```

样例中的 `model: null` 允许 API、管理和历史读取启动；宿主运行就绪状态为 `false`，账号仍可在「接入与模型」配置网关并为对话选择真实模型。数据库、环境、工具、访问策略、服务器和评测设置都在同一 YAML 文件中，主机路径相对该文件定位。

主配置的模型、访问令牌和 MCP 凭据通过显式 `env:` 引用接入，程序不会自动读取 `.env`。账号可在设置中的「接入与模型」保存网关、模型目录和默认选择，聊天底栏支持模型及推理档位切换，对应接口为 `/v2/me/model-gateways`。供应商编辑器可从当前填写的端点获取模型列表，搜索并批量添加，保存前只保留草稿；未开放 `/models` 的端点仍可手动填写模型 ID。推理参数提供完整 effort、thinking 开关与组合预设，可逐档修改并查看实际请求参数；最大输出提供快捷值与手动输入。供应商密钥使用已有保险库加密保存（需配置 `tools.personal_mcp_key_file`），也可通过 API 的 `api_key_env` 引用宿主环境变量。`environment.sandbox` 和 `environment.development` 分别配置对应宿主环境；未配置工具时不添加演示工具。

保险库主密钥文件应由服务账号持有、权限设为 `0600`，放在发布目录之外，并在后续部署中保留和安全备份。模型列表探测可临时使用草稿密钥；保存密钥需要已配置的保险库。保险库未配置时返回 `secret_vault_unconfigured`，加解密失败时返回 `secret_vault_unavailable`，两者均为服务端 `503` 错误，页面会提示联系管理员处理。

HTTP 模型接入使用 Vercel Labs Python AI SDK `ai[openai]`，固定为 `0.9.0`，支持 Chat Completions 与 Responses 协议，直连主配置中的兼容端点。模型协议与流式事件由 SDK 处理；Krim 校验完整响应、工具参数和调用批次，再派发工具。默认调度宽度为 8；累计步骤、工具调用、输出、事件和运行时长未配置时不设应用层限额。

## 工作流

- **任务与对话**：持久 Session/Turn、会话计划、结构化提问、计划确认、审批、取消、原请求键找回与执行事件。普通与开发会话默认启用历史压缩，原始历史和工具结果完整保存。
- **文件与结果**：工作区输入快照、受控命令、完成条件核验、不可变产物修订与分块读取。
- **数据集与评测**：来源候选、人工参考确认、冻结版本、按工作区执行与分页报告。模型版本比较与工具/权限条件变化分开处理。
- **Python SDK**：同进程与 HTTP 客户端复用同一业务服务；创建回程未知时先按原键读取，不自动重放。

新工作区评测使用 v4 API 与 `WorkspaceEvaluationSDK`；旧 v1 评测接口保留兼容。

## 通用会话工具

普通与开发会话共用 `plan_read` / `plan_update`、`ask_user`、计划模式、`compact_context`、记忆与目标工具。问题答复和计划确认会保存后停靠，用户回答后从同一调用继续；关闭网页不会丢失待答状态。计划模式允许资料读取和会话状态更新，文件修改、记忆写入与外部动作仍由服务端策略控制。

`tool_search` 从当前获授权目录按需加载下一请求的工具 schema。宿主和账号选定的 MCP 使用同一任务执行路径，支持资源列表、模板与完整资源分页读取；没有配置的连接不会显示为可用。`view_image` 接受授权项目相对路径或媒体产物引用，真实图像输入由宿主按模型能力附加。记忆工具沿用账号和会话开关，项目记忆不会跨项目召回。

目标工具记录完成条件、状态和证据；宿主在一轮完成后顺序排队下一轮。等待用户、待批、受阻、暂停、停止或会话归档时停止续跑，新用户消息优先。目标不依赖 Todo 全部勾选来判定成功。

主配置 `environment.development` 使用 `schema_version: 2`、默认 `resource_policy: "unlimited"`；CPU、内存、PID 与进程数可为 `null`，任务步骤和工具调用预算统一在 `execution` 中设置。分页和一次响应等待窗口用于继续读取，不裁掉文件或日志的剩余部分。旧容器先验证身份和空闲状态再重建；已有 XFS 配额通过管理员预览／确认清除并读回，保存配置本身不代表内核额度已经迁移。旧 `WorkspaceProfile` 及已冻结审批、结果仍按其原版本核验。

## 账号管理

账号管理继续使用密钥登录，支持账号状态、平台角色、个人工作区、密钥签发/轮换/吊销和管理事件。登录密钥只保存摘要，明文仅在签发时返回一次；账号显示名和授权版本分别维护，换密钥不改变历史会话归属。

查看账号命令：

```bash
python -m krim_agent account --help
```

首次初始化、旧身份导入和紧急恢复由可信宿主离线执行，必须先停止同一数据库的服务；服务运行中的管理走带认证的 HTTP API。旧策略导入保留 principal、workspace、角色和 legacy 标记，原本机数据需要显式认领，不会自动分给首个新账号。

账号模式由主配置 `access.identity_mode` 选择：`auto` 识别已初始化的账号数据库，`managed` 要求数据库已初始化。托管模式使用数据库账号，不配置全局 `access.api_key` 或静态 `access.policy`；显示名称通过 `access.gateway_display_name` 设置，不改变模型路由或凭据。

管理入口为 `/v2/admin/accounts`，个人资料为 `/v2/me/profile`；写操作需要 `request_key`，资料和成员修改另需预期版本。原 `/v2/me` 结构不变。平台管理员不自动获得其他账号会话和文件的读取权限，仍需满足工作区授权。

网页账号菜单可打开个人资料、管理员账号管理、切换账号和退出登录；设置中可查看管理记录。密钥轮换后先保存一次性明文再关闭对话框，当前页面随后使用新密钥。退出登录只清除当前页面认证，不吊销密钥；账号权限与密钥变更的服务端执行结果仍按实际记录呈现。

## 沙箱管理后端（开发中）

在主配置 `environment.sandbox` 中设置 `quotas.defaults` 与 `quotas.profiles`，即可向管理员开放 `/v2/admin/accounts/{principal_id}/sandbox/quota` 配额管理。管理员通过 `profile_name` 和 `overrides` 选择规格，未准备环境的写操作要求 `request_key` 与 `expected_revision`；首次配置版本为 0。已准备环境采用在线预览/确认流程，目标配置和实际限额分开。该 PUT 完整替换账号配额选择：省略或传 `profile_name: null` 使用全局默认，省略 `overrides` 清空账号覆盖；更新前先读取当前配置并明确提交需要保留的字段。

额度可调整项目环境字节/inode、检查点容量/数量/期限及独立冻结预算；`frozen_bytes: null` 表示关闭冻结能力。`GET /v2/me/sandbox` 返回合并后的配置，`/v2/me/sandbox/projects` 提供账号私有项目管理。未接通 Broker 时，状态为 `unprovisioned`，用量未知，保存配额不表示硬限制已生效。

主配置中的 `environment.sandbox.broker_socket` 可连接独立的本机存储 Broker。控制面不持有 Docker socket；Broker 校验 Unix 对端 UID，管理 XFS 项目硬配额与内部 ID 对应的持久目录。通过 `POST /v2/me/sandbox/projects/{project_id}/provision`（携带 `request_key`）准备目录后，`/files` 提供有界分页列表，`/file?path=...` 提供分块读取，`/search?query=...` 提供有界文本搜索；用量与已应用限额从 Broker 查询。

主配置中的 `environment.sandbox.command_image` 显式指定已安装镜像的固定 `sha256` ID，并在 Broker 用 `--image` 指定同一镜像后，`target-http` 会切为 `sandbox/1` 命令工具集；旧会话绑定不会静默改写。该目标只能通过持久会话使用，模型调用 `sandbox_command_run` 必须先人工批准，再取得项目租约、捕获执行前检查点、验证实际 cgroup 后启动 runsc。当前命令只支持受限 Python，默认20秒、网络关闭，拒绝任意宿主路径或 Docker 参数。新版文件工具包括项目查询、列表、读取、搜索、写文件、建目录和删单文件；写操作同样需审批、租约和修改前检查点。

失败和取消保留已经发生的文件修改，原操作只核实、不自动重跑；回执标记 `verification=not_evaluated`，退出0不是项目完成证明。检查点独立持有者引用、两阶段 GC、多文件恢复和在线调额已接入后端。开发目标另提供持久终端、受控联网与 Git；宿主及个人 MCP 接入同一运行路径。独立冻结核验仍需专门验收。实际镜像匹配且 Broker 可用时才报告 `runtime_available=true`。


`GET/PUT /v2/me/sandbox/sessions/{session_id}/project` 管理会话项目绑定，独立于旧会话响应。改绑需 `request_key`、绑定 `expected_revision`、`expected_session_revision`；仅允许所有者在会话空闲时选择同一工作区的自有项目。改绑更新会话版本，旧版本提交不能入队；停靠批准后再次核对绑定。绑定后文件/命令工具可省略 `project_id`，不能用显式参数越过绑定访问另一个项目。

恢复先创建检查点恢复预览，再用计划摘要、项目 generation、明确选中的步骤及确认请求执行。后来新增文件默认保留；预览后变化则冲突，恢复中断保留逐文件进度并阻止新写者，允许核实、继续或放弃剩余步骤。运行和恢复引用分别保护，用户取消固定不会解除作业保护；GC报告逻辑删除和实际物理回收两种结果。

管理员在线调额使用 `POST /v2/admin/accounts/{principal}/sandbox/quota-plans` 及对应确认接口，查询 `quota-operations/{operation}`。目标低于用量时显示 `pending_reclaim`，不删文件；等待任务收束和部分应用状态都可查询。字节和 inode 的区域重分配先缩后扩，未核实释放的额度不提前分配给别人。已有检查点区设置为0不会隐式销毁历史或变成无限额度，旧实际限额保留并等待明确清理。

## 开发与验证

普通回归入口会保存命令输出和 JUnit（测试结果交换格式）：

```bash
python scripts/validate.py --suite ci
```

完整测试另外需要实际隔离、外部目标或阶段材料；运行前会列出所需材料变量：

```bash
python scripts/validate.py --suite full
```

前端类型、契约、组件与构建命令见 [frontend/package.json](frontend/package.json)。端到端演练使用真实本机服务，并按页面步骤保存截图。

