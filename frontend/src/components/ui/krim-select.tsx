import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown } from "lucide-react";

export interface KrimSelectOption {
  value: string;
  label: string;
  disabled?: boolean;
}

export interface KrimSelectProps {
  id?: string;
  label: string;
  value: string;
  options: readonly (KrimSelectOption | readonly [string, string])[];
  onChange: (value: string) => void;
  disabled?: boolean;
  compact?: boolean;
  placement?: "auto" | "above" | "below";
  className?: string;
  selectClassName?: string;
  placeholder?: string;
}

function normalizeOptions(options: KrimSelectProps["options"]): KrimSelectOption[] {
  return options.map(item =>
    Array.isArray(item)
      ? { value: item[0], label: item[1] }
      : (item as KrimSelectOption),
  );
}

/**
 * 统一自定义下拉选择器：
 * - 对用户呈现精修触发按钮与主题自适应 Portal 浮层菜单（无原生黑框/橙色焦点环）；
 * - DOM 内保留同步的视觉隐藏原生 <select>，保证现有自动化测试与表单语义 100% 兼容。
 */
export function KrimSelect({
  id,
  label,
  value,
  options,
  onChange,
  disabled = false,
  compact = false,
  placement = "auto",
  className = "",
  selectClassName = "",
  placeholder = "请选择",
}: KrimSelectProps) {
  const items = useMemo(() => normalizeOptions(options), [options]);
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const [coords, setCoords] = useState<{ left: number; top: number; minWidth: number; ready: boolean }>({
    left: 0,
    top: 0,
    minWidth: 140,
    ready: false,
  });

  const selected = items.find(item => item.value === value);
  const displayLabel = selected?.label ?? placeholder;

  useEffect(() => {
    if (disabled && open) setOpen(false);
  }, [disabled, open]);

  useLayoutEffect(() => {
    if (!open || !triggerRef.current) return;
    const updatePosition = () => {
      const trigger = triggerRef.current;
      const menu = menuRef.current;
      if (!trigger || !menu) return;
      const rect = trigger.getBoundingClientRect();
      const menuRect = menu.getBoundingClientRect();
      const margin = 8;
      const gap = 6;
      const minWidth = Math.min(Math.max(rect.width, 152), window.innerWidth - margin * 2);
      const effectiveWidth = Math.max(menuRect.width, minWidth);
      const left = Math.min(Math.max(margin, rect.left), Math.max(margin, window.innerWidth - effectiveWidth - margin));

      const spaceBelow = window.innerHeight - rect.bottom - margin;
      const spaceAbove = rect.top - margin;
      const openAbove =
        placement === "above"
          ? true
          : placement === "below"
            ? false
            : spaceBelow < menuRect.height + gap && spaceAbove > spaceBelow;

      const top = openAbove
        ? Math.max(margin, rect.top - menuRect.height - gap)
        : Math.min(rect.bottom + gap, Math.max(margin, window.innerHeight - menuRect.height - margin));

      setCoords({ left, top, minWidth, ready: true });
    };

    updatePosition();
    window.addEventListener("resize", updatePosition);
    window.addEventListener("scroll", updatePosition, true);
    return () => {
      window.removeEventListener("resize", updatePosition);
      window.removeEventListener("scroll", updatePosition, true);
    };
  }, [open, placement, items.length]);

  useEffect(() => {
    if (!open) return;
    const currentIdx = items.findIndex(item => item.value === value && !item.disabled);
    setActiveIndex(currentIdx >= 0 ? currentIdx : items.findIndex(item => !item.disabled));

    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node;
      if (menuRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    window.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown, true);
    };
  }, [open, items, value]);

  function moveActive(delta: 1 | -1) {
    if (!items.length) return;
    let next = activeIndex;
    for (let step = 0; step < items.length; step++) {
      next = (next + delta + items.length) % items.length;
      if (!items[next]?.disabled) {
        setActiveIndex(next);
        return;
      }
    }
  }

  function choose(item: KrimSelectOption) {
    if (item.disabled) return;
    setOpen(false);
    if (item.value !== value) onChange(item.value);
    triggerRef.current?.focus();
  }

  return (
    <span className={`krim-select${compact ? " is-compact" : ""}${open ? " is-open" : ""}${className ? ` ${className}` : ""}`}>
      <select
        id={id}
        aria-label={label}
        aria-hidden="true"
        tabIndex={-1}
        className={`krim-select-native${selectClassName ? ` ${selectClassName}` : ""}`}
        value={value}
        disabled={disabled}
        onChange={event => onChange(event.target.value)}
      >
        {items.map(item => (
          <option key={item.value} value={item.value} disabled={item.disabled}>
            {item.label}
          </option>
        ))}
      </select>

      <button
        ref={triggerRef}
        type="button"
        className="krim-select-trigger"
        aria-label={label}
        aria-haspopup="listbox"
        aria-expanded={open}
        disabled={disabled}
        onClick={() => { if (!disabled) setOpen(prev => !prev); }}
        onKeyDown={event => {
          if (disabled) return;
          if (event.key === "ArrowDown") {
            event.preventDefault();
            if (!open) setOpen(true);
            else moveActive(1);
          } else if (event.key === "ArrowUp") {
            event.preventDefault();
            if (!open) setOpen(true);
            else moveActive(-1);
          } else if (event.key === "Enter" || event.key === " ") {
            if (open && activeIndex >= 0 && items[activeIndex]) {
              event.preventDefault();
              choose(items[activeIndex]!);
            }
          }
        }}
      >
        <span className="krim-select-value" title={displayLabel}>{displayLabel}</span>
        <ChevronDown className="krim-select-chevron" aria-hidden="true" />
      </button>

      {open && typeof document !== "undefined" && createPortal(
        <div
          ref={menuRef}
          className="krim-select-menu"
          role="listbox"
          aria-label={label}
          style={{
            left: coords.left,
            top: coords.top,
            minWidth: coords.minWidth,
            visibility: coords.ready ? "visible" : "hidden",
          }}
        >
          {items.map((item, index) => {
            const isSelected = item.value === value;
            const isHighlighted = index === activeIndex;
            return (
              <button
                key={item.value}
                type="button"
                role="option"
                aria-selected={isSelected}
                disabled={item.disabled}
                className={`krim-select-option${isSelected ? " is-selected" : ""}${isHighlighted ? " is-highlighted" : ""}`}
                onMouseEnter={() => { if (!item.disabled) setActiveIndex(index); }}
                onClick={() => choose(item)}
              >
                <span className="krim-select-option-label">{item.label}</span>
                {isSelected && <Check className="krim-select-check" aria-hidden="true" />}
              </button>
            );
          })}
        </div>,
        document.body,
      )}
    </span>
  );
}
