import { useEffect, useState } from "react";
import { Bot, Compass, Cpu, Globe, MessageSquare, ShieldCheck, Sparkles, Terminal, Users, Wrench } from "lucide-react";
import { platformMeta } from "./contracts";

export type AvatarKind = "human" | "agent" | "external" | "group" | "direct";
export type AvatarSize = "xs" | "sm" | "md" | "lg";
export type PresenceTone = "running" | "waiting" | "ok" | "paused" | "error" | "idle";

export interface AvatarPreset {
  id: string;
  value: string;
  label: string;
  bg: string;
  fg: string;
  darkBg: string;
  darkFg: string;
}

export const AGENT_AVATAR_PRESETS: readonly AvatarPreset[] = [
  { id: "architect", value: "preset:architect", label: "架构师", bg: "#e4eef9", fg: "#1e5086", darkBg: "#1b2e43", darkFg: "#89c2f7" },
  { id: "coder", value: "preset:coder", label: "工程师", bg: "#e4f3ec", fg: "#1b6b49", darkBg: "#193227", darkFg: "#7fd7ad" },
  { id: "reviewer", value: "preset:reviewer", label: "审计员", bg: "#efe8f8", fg: "#5e3d94", darkBg: "#2c223e", darkFg: "#c8aff7" },
  { id: "ops", value: "preset:ops", label: "运维", bg: "#f6ece3", fg: "#9a4a24", darkBg: "#39261b", darkFg: "#f2b28b" },
  { id: "research", value: "preset:research", label: "研究员", bg: "#e3f2f5", fg: "#1a6475", darkBg: "#172f36", darkFg: "#80d1e2" },
  { id: "product", value: "preset:product", label: "策划", bg: "#f7efe0", fg: "#8a5a12", darkBg: "#372c18", darkFg: "#ecc779" },
] as const;

function resolvePreset(url: string): AvatarPreset | null {
  if (!url.startsWith("preset:")) return null;
  return AGENT_AVATAR_PRESETS.find(item => item.value === url) ?? null;
}

function renderPresetIcon(id: string) {
  if (id === "architect") return <Compass className="collab-avatar-icon" aria-hidden="true" />;
  if (id === "coder") return <Terminal className="collab-avatar-icon" aria-hidden="true" />;
  if (id === "reviewer") return <ShieldCheck className="collab-avatar-icon" aria-hidden="true" />;
  if (id === "ops") return <Wrench className="collab-avatar-icon" aria-hidden="true" />;
  if (id === "research") return <Sparkles className="collab-avatar-icon" aria-hidden="true" />;
  if (id === "product") return <Cpu className="collab-avatar-icon" aria-hidden="true" />;
  return <Bot className="collab-avatar-icon" aria-hidden="true" />;
}

const AGENT_TONES = [
  { bg: "#e8eef5", fg: "#2a527a", darkBg: "#1e2c3a", darkFg: "#8cc0ee" },
  { bg: "#f4ebe4", fg: "#9a4a2e", darkBg: "#35241c", darkFg: "#efb092" },
  { bg: "#e6f2ec", fg: "#1f6848", darkBg: "#1a2f25", darkFg: "#8ad3af" },
  { bg: "#efeaf7", fg: "#5e438a", darkBg: "#2b2339", darkFg: "#c6aff2" },
  { bg: "#f6efe0", fg: "#845815", darkBg: "#332a19", darkFg: "#e9c57e" },
  { bg: "#e6f2f4", fg: "#1f6370", darkBg: "#192d31", darkFg: "#8ad0dd" },
] as const;

const EXTERNAL_TONES = [
  { bg: "#e8f3fa", fg: "#176791", darkBg: "#1a2d3a", darkFg: "#83cbf0" },
  { bg: "#e8f5ee", fg: "#1a6e43", darkBg: "#193024", darkFg: "#7fd6a5" },
  { bg: "#f2ecf8", fg: "#633f8c", darkBg: "#2c2238", darkFg: "#cab0ee" },
  { bg: "#f8ede8", fg: "#8f4530", darkBg: "#36231d", darkFg: "#eda894" },
] as const;

function hashIndex(seed: string, length: number): number {
  let hash = 0;
  for (let i = 0; i < seed.length; i++) {
    hash = ((hash << 5) - hash + seed.charCodeAt(i)) | 0;
  }
  return Math.abs(hash) % length;
}

export function avatarInitials(name: string, fallback = "?"): string {
  const trimmed = name.trim();
  if (!trimmed) return fallback;
  const parts = trimmed.split(/[\s._-]+/).filter(Boolean);
  if (parts.length >= 2) {
    const first = Array.from(parts[0]!)[0] ?? "";
    const second = Array.from(parts[1]!)[0] ?? "";
    if (/^[A-Za-z0-9]$/.test(first) && /^[A-Za-z0-9]$/.test(second)) {
      return (first + second).toUpperCase();
    }
  }
  const chars = Array.from(trimmed);
  const first = chars[0] ?? fallback;
  if (/^[A-Za-z]$/.test(first) && chars[1] && /^[A-Za-z]$/.test(chars[1])) {
    return (first + chars[1]).toUpperCase();
  }
  return first.toUpperCase();
}

export function ParticipantAvatar({
  id,
  name,
  kind,
  avatarUrl,
  platform,
  size = "md",
  status,
  showKindBadge = false,
  className = "",
}: {
  id: string;
  name: string;
  kind: AvatarKind;
  avatarUrl?: string | null;
  platform?: string | null;
  size?: AvatarSize;
  status?: PresenceTone;
  showKindBadge?: boolean;
  className?: string;
}) {
  const [imgFailed, setImgFailed] = useState(false);
  useEffect(() => {
    setImgFailed(false);
  }, [avatarUrl]);

  const safeUrl = avatarUrl && !imgFailed ? avatarUrl.trim() : "";
  const preset = safeUrl ? resolvePreset(safeUrl) : null;
  const isImage = Boolean(safeUrl) && !preset;
  const palette = preset
    ? preset
    : kind === "external"
      ? EXTERNAL_TONES[hashIndex(id || name, EXTERNAL_TONES.length)]!
      : AGENT_TONES[hashIndex(id || name, AGENT_TONES.length)]!;
  const platformInfo = platform ? platformMeta(platform) : null;

  const style = !preset && (kind === "human" || kind === "group" || kind === "direct")
    ? undefined
    : ({
      "--collab-av-bg": palette.bg,
      "--collab-av-fg": palette.fg,
      "--collab-av-dark-bg": palette.darkBg,
      "--collab-av-dark-fg": palette.darkFg,
    } as React.CSSProperties);

  return (
    <span
      className={`collab-avatar collab-avatar-${size} collab-avatar-${kind}${isImage ? " has-image" : ""}${preset ? " has-preset" : ""}${className ? ` ${className}` : ""}`}
      style={style}
      title={platformInfo ? `${name} · ${platformInfo.label}` : name}
    >
      {isImage ? (
        <img
          src={safeUrl}
          alt={name}
          loading="lazy"
          referrerPolicy="no-referrer"
          onError={() => setImgFailed(true)}
        />
      ) : preset ? (
        renderPresetIcon(preset.id)
      ) : kind === "group" ? (
        <Users className="collab-avatar-icon" aria-hidden="true" />
      ) : kind === "direct" ? (
        <MessageSquare className="collab-avatar-icon" aria-hidden="true" />
      ) : (
        <span className="collab-avatar-glyph" aria-hidden="true">
          {avatarInitials(name, kind === "agent" ? "A" : "U")}
        </span>
      )}

      {kind === "external" && platformInfo && (
        <span
          className="collab-avatar-platform"
          style={{ background: platformInfo.color }}
          title={`来自 ${platformInfo.label}`}
          aria-hidden="true"
        >
          {platformInfo.short.slice(0, 2)}
        </span>
      )}

      {kind === "external" && !platformInfo && (
        <span className="collab-avatar-platform is-generic" title="外接平台成员" aria-hidden="true">
          <Globe aria-hidden="true" />
        </span>
      )}

      {kind === "agent" && showKindBadge && !status && (
        <span className="collab-avatar-bot" title="AI Agent" aria-hidden="true">
          <Bot aria-hidden="true" />
        </span>
      )}

      {status && (
        <span
          className={`collab-avatar-dot is-${status}`}
          aria-hidden="true"
        />
      )}
    </span>
  );
}
