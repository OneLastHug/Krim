export type ComposerMode = "default" | "plan" | "goal";

export type CommandGroup = "模式" | "会话" | "面板" | "Skills";

export interface SkillSummary {
  id: string;
  name: string;
  description: string;
}

export interface CommandEntry {
  id: string;
  cmd: string;
  group: CommandGroup;
  label: string;
  shortcut?: string;
  takesArgs?: boolean;
  skill?: SkillSummary;
}

export const BUILTIN_COMMANDS: readonly CommandEntry[] = [
  { id: "mode:plan", cmd: "/plan", group: "模式", label: "只读规划", shortcut: "⇧Tab", takesArgs: true },
  { id: "mode:goal", cmd: "/goal", group: "模式", label: "长程目标", takesArgs: true },
  { id: "mode:default", cmd: "/default", group: "模式", label: "默认执行" },
  { id: "session:compact", cmd: "/compact", group: "会话", label: "压缩上下文" },
  { id: "session:model", cmd: "/model", group: "会话", label: "切换模型" },
  { id: "session:permission", cmd: "/permission", group: "会话", label: "权限策略", takesArgs: true },
  { id: "session:new", cmd: "/new", group: "会话", label: "新建会话" },
  { id: "panel:files", cmd: "/files", group: "面板", label: "项目文件" },
  { id: "panel:preview", cmd: "/preview", group: "面板", label: "实时预览" },
  { id: "panel:subagents", cmd: "/subagents", group: "面板", label: "后台任务" },
];

export function slugifySkillCommand(name: string): string {
  const cleaned = name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9\u4e00-\u9fa5_-]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return cleaned ? `/${cleaned}` : "/skill";
}

export function buildCommandCatalog(skills: readonly SkillSummary[]): CommandEntry[] {
  const seen = new Set(BUILTIN_COMMANDS.map(item => item.cmd.toLowerCase()));
  const dynamic: CommandEntry[] = [];
  for (const skill of skills) {
    let cmd = slugifySkillCommand(skill.name);
    if (seen.has(cmd.toLowerCase())) cmd = `/skill:${cmd.slice(1)}`;
    seen.add(cmd.toLowerCase());
    dynamic.push({
      id: `skill:${skill.id}`,
      cmd,
      group: "Skills",
      label: skill.description ? skill.description.slice(0, 18) : skill.name,
      takesArgs: true,
      skill,
    });
  }
  return [...BUILTIN_COMMANDS, ...dynamic];
}

export function filterCommands(catalog: readonly CommandEntry[], rawQuery: string): CommandEntry[] {
  const query = rawQuery.trim().replace(/^\//, "").toLowerCase();
  if (!query) return [...catalog];
  return catalog.filter(item =>
    item.cmd.toLowerCase().includes(query)
    || item.label.toLowerCase().includes(query)
    || item.group.toLowerCase().includes(query)
    || (item.skill?.name.toLowerCase().includes(query) ?? false),
  );
}

export interface ParsedSlashInput {
  command: CommandEntry;
  args: string;
}

export function parseSlashInput(text: string, catalog: readonly CommandEntry[]): ParsedSlashInput | null {
  const trimmed = text.trim();
  if (!trimmed.startsWith("/")) return null;
  const match = trimmed.match(/^(\/\S+)(?:\s+([\s\S]*))?$/);
  if (!match) return null;
  const cmdName = match[1]!.toLowerCase();
  const args = (match[2] ?? "").trim();
  const found = catalog.find(item => item.cmd.toLowerCase() === cmdName);
  if (!found) return null;
  return { command: found, args };
}
