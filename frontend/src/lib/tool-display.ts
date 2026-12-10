export type ToolKind = "file" | "terminal" | "search" | "mcp" | "other";

const TOOL_ACTION_LABELS: Readonly<Record<string, string>> = {
  shell: "运行命令",
  process_status: "检查进程",
  read_output: "查看输出",
  write_stdin: "发送输入",
  stop_process: "停止进程",
  read: "读取文件",
  write: "写入文件",
  edit: "修改文件",
  list: "浏览目录",
  find: "查找文件",
  search: "搜索代码",
  preview_register: "注册预览",
  preview_status: "检查预览",
  preview_stop: "停止预览",
  dependency_capabilities: "查询依赖权限",
  prepare_dependencies: "安装依赖",
  dependency_status: "检查依赖状态",
  tool_search: "搜索工具",
  ask_user: "询问用户",
  plan_read: "查看计划",
  plan_update: "更新计划",
  enter_plan_mode: "进入规划模式",
  exit_plan_mode: "退出规划模式",
  goal_status: "查看目标",
  goal_update: "更新目标",
  compact_context: "整理上下文",
  spawn_agent: "启动子代理",
  send_message: "发送消息",
  wait_agent: "等待子代理",
  list_agents: "查看子代理",
  interrupt_agent: "中断子代理",
  close_agent: "关闭子代理",
  browser_open: "打开浏览器",
  browser_action: "浏览器操作",
  browser_upload: "上传文件",
  browser_screenshot: "页面截图",
  browser_close: "关闭浏览器",
  view_image: "查看图片",
  git_clone: "克隆仓库",
  git_diff: "查看差异",
  git_tree: "生成工作树快照",
  git_commit: "提交变更",
  git_push: "推送分支",
  web_search: "网页搜索",
  web_fetch: "抓取网页",
};

const STATE_LABELS: Readonly<Record<string, string>> = {
  ready: "就绪",
  pending: "准备中",
  starting: "启动中",
  running: "运行中",
  exited: "已结束",
  stopped: "已停止",
  killed: "已终止",
  timed_out: "已超时",
  failed: "失败",
  cancelled: "已取消",
  offline: "离线",
  unconfigured: "未配置",
  revoked: "已撤销",
  expired: "已过期",
};

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function unwrapValue(value: unknown): Record<string, unknown> | null {
  const root = asRecord(value);
  if (!root) return null;
  const nested = asRecord(root.value);
  return nested ?? root;
}

function shortId(value: string): string {
  return value.length > 20 ? `${value.slice(0, 12)}…` : value;
}

function stateLabel(value: unknown): string {
  if (typeof value !== "string" || !value) return "";
  return Object.hasOwn(STATE_LABELS, value) ? STATE_LABELS[value]! : value;
}

function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

export function toolActionLabel(name: string): string {
  return Object.hasOwn(TOOL_ACTION_LABELS, name) ? TOOL_ACTION_LABELS[name]! : name;
}

export function toolKind(name: string): ToolKind {
  if (/shell|terminal|exec|command|process|stdin|output/i.test(name)) return "terminal";
  if (/search|grep|glob|find|browse/i.test(name)) return "search";
  if (/file|read|write|edit|patch|directory|list/i.test(name)) return "file";
  if (/mcp/i.test(name)) return "mcp";
  return "other";
}

export function toolSummary(value: unknown, result?: unknown): string {
  const args = asRecord(value);
  const out = unwrapValue(result);
  if (args) {
    const text = args.path ?? args.file_path ?? args.command ?? args.query ?? args.pattern ?? args.url;
    if (typeof text === "string" && text.trim().length > 0) {
      return text.replace(/\s+/g, " ").slice(0, 180);
    }
    if (Array.isArray(args.names) && args.names.length > 0) {
      const names = args.names.filter((item): item is string => typeof item === "string");
      if (names.length > 0) return names.join(", ").slice(0, 180);
    }
    if (typeof args.port === "number") {
      const st = stateLabel(out?.state);
      return st ? `:${args.port} · ${st}` : `:${args.port}`;
    }
    if (typeof args.process_id === "string" && args.process_id) {
      const st = stateLabel(out?.state);
      return st ? `${shortId(args.process_id)} · ${st}` : shortId(args.process_id);
    }
    if (typeof args.preview_id === "string" && args.preview_id) {
      const port = typeof out?.port === "number" ? `:${out.port}` : shortId(args.preview_id);
      const st = stateLabel(out?.state);
      return st ? `${port} · ${st}` : port;
    }
    if (typeof args.manager === "string" && args.manager) {
      const cwd = typeof args.cwd === "string" && args.cwd !== "." ? ` (${args.cwd})` : "";
      return `${args.manager}${cwd}`;
    }
  }
  if (out) {
    if (typeof out.port === "number" && (typeof out.preview_id === "string" || typeof out.access_path === "string")) {
      const st = stateLabel(out.state);
      return st ? `:${out.port} · ${st}` : `:${out.port}`;
    }
  }
  return "";
}

export function formatToolValue(value: unknown, toolName?: string): string {
  if (typeof value === "string") return value;
  const root = asRecord(value);
  if (root) {
    if (typeof root.stdout === "string" || typeof root.stderr === "string") {
      return [root.stdout, root.stderr]
        .filter((part): part is string => typeof part === "string" && part.length > 0)
        .join("\n");
    }
    if (typeof root.text === "string") return root.text;
    if (typeof root.content === "string") return root.content;
    if (
      Array.isArray(root.content) &&
      root.content.every(
        item => item && typeof item === "object" && (item as Record<string, unknown>).type === "text" && typeof (item as Record<string, unknown>).text === "string",
      )
    ) {
      return (root.content as Array<{ text: string }>).map(item => item.text).join("\n");
    }

    const result = unwrapValue(root);
    if (result) {
      // 1) Preview status / registration / stop receipts (hide internal UUIDs & raw POST paths)
      if (
        typeof result.port === "number" &&
        (typeof result.preview_id === "string" || typeof result.access_path === "string")
      ) {
        const lines: string[] = [];
        const st = stateLabel(result.state);
        if (st) lines.push(`服务状态：${st}`);
        lines.push(`监听端口：${result.port}`);
        if (result.state === "ready" || toolName === "preview_register" || toolName === "preview_status") {
          lines.push("访问方式：点击工作区「打开预览」按钮");
        }
        return lines.join("\n");
      }

      // 2) Shell / process status / stop receipts
      if (
        typeof result.state === "string" &&
        (typeof result.process_id === "string" ||
          typeof result.exit_code === "number" ||
          asRecord(result.output) !== null)
      ) {
        const lines: string[] = [];
        const st = stateLabel(result.state);
        const exitPart = typeof result.exit_code === "number" ? `（退出码 ${result.exit_code}）` : "";
        lines.push(`状态：${st}${exitPart}`);
        if (typeof result.process_id === "string" && result.state === "running") {
          lines.push(`进程：${shortId(result.process_id)}`);
        }
        const outputObj = asRecord(result.output);
        const text = typeof outputObj?.text === "string" ? outputObj.text.trimEnd() : "";
        if (text) {
          lines.push("");
          lines.push(text.length > 2000 ? `${text.slice(0, 2000)}\n…（输出已截断，可查看原始 JSON）` : text);
        }
        return lines.join("\n");
      }

      // 3) File mutation receipts (write / edit / remove)
      if (typeof result.path === "string" && typeof result.sha256 === "string") {
        const lines: string[] = [`文件：${result.path}`];
        if (result.removed === true) {
          lines.push("变更：已删除");
        } else if (result.created === true) {
          const added = typeof result.lines_added === "number" ? `（+${result.lines_added} 行）` : "";
          lines.push(`变更：新建文件${added}`);
        } else {
          const parts: string[] = [];
          if (typeof result.lines_added === "number" || typeof result.lines_removed === "number") {
            parts.push(`+${Number(result.lines_added ?? 0)} -${Number(result.lines_removed ?? 0)} 行`);
          }
          if (typeof result.replacements === "number" && result.replacements > 0) {
            parts.push(`替换 ${result.replacements} 处`);
          }
          lines.push(`变更：已更新${parts.length ? `（${parts.join("，")}）` : ""}`);
        }
        if (typeof result.size === "number") lines.push(`大小：${formatBytes(result.size)}`);
        return lines.join("\n");
      }

      // 4) Directory listing / find results
      if (Array.isArray(result.entries)) {
        const total = typeof result.total === "number" ? result.total : result.entries.length;
        const preview = result.entries
          .slice(0, 15)
          .map(item => {
            const entry = asRecord(item);
            if (!entry || typeof entry.name !== "string") return "";
            return entry.type === "directory" ? `${entry.name}/` : entry.name;
          })
          .filter(Boolean);
        const header = `目录：${typeof result.path === "string" ? result.path : "."}（共 ${total} 项）`;
        if (!preview.length) return `${header}\n（空目录）`;
        const suffix = total > preview.length ? `\n… 其余 ${total - preview.length} 项` : "";
        return `${header}\n${preview.join("\n")}${suffix}`;
      }

      // 5) Code search matches
      if (Array.isArray(result.matches)) {
        const total = typeof result.total === "number" ? result.total : result.matches.length;
        const preview = result.matches
          .slice(0, 12)
          .map(item => {
            const match = asRecord(item);
            if (!match) return "";
            const path = typeof match.path === "string" ? match.path : "";
            const line = typeof match.line === "number" ? `:${match.line}` : "";
            const snippet = typeof match.text === "string" ? `  ${match.text.trim()}` : "";
            return `${path}${line}${snippet}`;
          })
          .filter(Boolean);
        const header = `命中 ${total} 处`;
        if (!preview.length) return header;
        const suffix = total > preview.length ? `\n… 其余 ${total - preview.length} 处` : "";
        return `${header}\n${preview.join("\n")}${suffix}`;
      }

      // 6) tool_search catalog results
      if (Array.isArray(result.tools) && typeof result.catalog_fingerprint === "string") {
        const names = result.tools
          .map(item => asRecord(item)?.name)
          .filter((name): name is string => typeof name === "string");
        const mode = result.activated === true ? "已激活" : "仅浏览";
        const total = typeof result.total === "number" ? result.total : names.length;
        return `匹配 ${total} 个工具（${mode}）${names.length ? `：${names.join(", ")}` : ""}`;
      }

      // 7) Dependency capabilities / settings
      if (Array.isArray(result.standard_hosts) && typeof result.mode === "string") {
        const hosts = Array.isArray(result.hosts) ? result.hosts.filter((h): h is string => typeof h === "string") : [];
        const lines = [`模式：${stateLabel(result.mode)} · 状态：${stateLabel(result.status)}`];
        if (hosts.length) lines.push(`允许源：${hosts.join(", ")}`);
        return lines.join("\n");
      }
    }
  }
  try {
    return JSON.stringify(value, null, 2) ?? "未提供";
  } catch {
    return "内容暂时无法显示";
  }
}
