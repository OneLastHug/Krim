import { useEffect, useState } from "react";
import { request } from "../api";
import type { SkillSummary } from "../lib/commands";

export function useSkills(apiKey: string, enabled: boolean, scopeKey: string): SkillSummary[] {
  const [skills, setSkills] = useState<SkillSummary[]>([]);

  useEffect(() => {
    if (!enabled || !apiKey) {
      setSkills([]);
      return;
    }
    const controller = new AbortController();
    void request("/v2/me/skills", apiKey, undefined, controller.signal)
      .then(raw => {
        if (controller.signal.aborted || !Array.isArray(raw)) return;
        const parsed: SkillSummary[] = [];
        for (const item of raw) {
          if (!item || typeof item !== "object" || Array.isArray(item)) continue;
          const row = item as Record<string, unknown>;
          if (row.enabled === false) continue;
          if (typeof row.id !== "string" || typeof row.name !== "string" || !row.name.trim()) continue;
          parsed.push({
            id: row.id,
            name: row.name.trim(),
            description: typeof row.description === "string" ? row.description.trim() : "",
          });
        }
        setSkills(parsed);
      })
      .catch(() => {
        if (!controller.signal.aborted) setSkills([]);
      });
    return () => controller.abort();
  }, [apiKey, enabled, scopeKey]);

  return skills;
}
