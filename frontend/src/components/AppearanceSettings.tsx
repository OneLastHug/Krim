import { Check } from "lucide-react";
import type { DisplayTheme } from "../lib/use-display-theme";
import type { ReadingSize } from "../hooks/use-reading-size";
import { Button } from "./ui/button";

const themeOptions = [
  { id: "warm", label: "暖纸", note: "低眩光米白纸面，适合长时间阅读" },
  { id: "bright", label: "浅色", note: "干净利落的纯白中性工作台" },
  { id: "dark", label: "深色", note: "低亮度深灰界面，夜间更护眼" },
] as const;

export function AppearanceSettings({ theme, onTheme, size, onSize }: {
  theme: DisplayTheme;
  onTheme: (theme: DisplayTheme) => void;
  size: ReadingSize;
  onSize: (size: ReadingSize) => void;
}) {
  return (
    <section className="appearance-settings" aria-label="外观与偏好">
      <div className="account-heading">
        <div>
          <h2>外观与偏好</h2>
          <p>自定义界面主题与消息正文阅读字号，仅保存在当前浏览器。</p>
        </div>
      </div>

      <section className="account-card">
        <div className="account-card-head">
          <div>
            <h3>显示主题</h3>
            <p>切换全局配色方案，所有对话区、侧栏与弹窗同步生效。</p>
          </div>
        </div>
        <div className="account-card-body">
          <div className="appearance-cards appearance-theme-grid" role="group" aria-label="选择显示主题">
            {themeOptions.map(option => {
              const selected = theme === option.id;
              return (
                <Button
                  key={option.id}
                  variant="outline"
                  className="appearance-card appearance-theme-tile"
                  aria-pressed={selected}
                  onClick={() => onTheme(option.id)}
                >
                  <span className={`appearance-theme-preview theme-${option.id}`} aria-hidden="true">
                    <span className="preview-side">
                      <span className="preview-bar" />
                      <span className="preview-bar" />
                    </span>
                    <span className="preview-main">
                      <span className="preview-line" />
                      <span className="preview-line short" />
                      <span className="preview-accent" />
                    </span>
                  </span>
                  <span className="appearance-theme-label">
                    <span>
                      <strong>{option.label}</strong>
                      <small>{option.note}</small>
                    </span>
                    {selected && <span className="appearance-theme-check" aria-hidden="true"><Check /></span>}
                  </span>
                </Button>
              );
            })}
          </div>
        </div>
      </section>

      <section className="account-card">
        <div className="account-card-head">
          <div>
            <h3>阅读字号</h3>
            <p>调整对话正文与协作消息的字体大小，导航与工具栏保持紧凑。</p>
          </div>
        </div>
        <div className="account-card-body">
          <div className="theme-settings appearance-size-row" role="group" aria-label="消息字号">
            {([12, 14, 16] as const).map(value => (
              <Button
                key={value}
                variant={size === value ? "default" : "outline"}
                className="appearance-size-btn"
                aria-pressed={size === value}
                onClick={() => onSize(value)}
              >
                {value} px
              </Button>
            ))}
          </div>
          <div className={`appearance-size-preview is-${size}`}>
            示例正文：Krim 会在当前工作区自动保持代码、项目环境与多 Agent 协作上下文同步。
          </div>
        </div>
      </section>
    </section>
  );
}
