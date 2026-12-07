import {
  useEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { createPortal } from "react-dom";
import { IconCheck, IconChevronDown } from "../icons";

export interface SelectOption {
  value: string;
  label: string;
  disabled?: boolean;
}

/**
 * Portaled dark dropdown matching RatioSelect's positioning strategy:
 * native <select> popups misposition inside nested iframes / transformed
 * drawers on Windows WebView2, so we measure the trigger rect and portal
 * the listbox to document.body.
 */
export function CustomSelect({
  value,
  options,
  onChange,
  className = "",
  ariaLabel,
}: {
  value: string;
  options: SelectOption[];
  onChange: (value: string) => void;
  className?: string;
  ariaLabel?: string;
}) {
  const [open, setOpen] = useState(false);
  const [menuPos, setMenuPos] = useState<{
    left: number;
    top: number | undefined;
    bottom: number | undefined;
    width: number;
  } | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: PointerEvent) => {
      const t = e.target;
      if (!(t instanceof Node)) return;
      if (triggerRef.current?.contains(t) || menuRef.current?.contains(t)) return;
      setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    const onResize = () => setOpen(false);
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("keydown", onKey);
    window.addEventListener("resize", onResize);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", onResize);
    };
  }, [open]);

  const toggle = () => {
    if (open) {
      setOpen(false);
      return;
    }
    const el = triggerRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const width = Math.min(Math.max(rect.width, 160), window.innerWidth - 16);
    const left = Math.min(rect.left, Math.max(8, window.innerWidth - width - 8));
    const estMenuH = Math.min(options.length * 30 + 8, 240);
    const flipUp =
      rect.bottom + 4 + estMenuH > window.innerHeight - 8 &&
      rect.top - 4 - estMenuH > 8;
    setMenuPos({
      left,
      top: flipUp ? undefined : rect.bottom + 4,
      bottom: flipUp ? window.innerHeight - rect.top + 4 : undefined,
      width,
    });
    setOpen(true);
  };

  const selectedLabel = options.find((o) => o.value === value)?.label ?? value;

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        onClick={toggle}
        aria-label={ariaLabel}
        aria-haspopup="listbox"
        aria-expanded={open}
        className={`flex items-center justify-between gap-2 text-left text-[var(--text)] hover:border-[var(--accent)] ${className}`}
      >
        <span className="min-w-0 flex-1 truncate">{selectedLabel}</span>
        <IconChevronDown size={12} className="shrink-0 text-[var(--dim)]" />
      </button>
      {open && menuPos
        ? createPortal(
            <div
              ref={menuRef}
              data-ui
              role="listbox"
              aria-label={ariaLabel}
              className="fixed z-[200] max-h-60 overflow-y-auto rounded-xl border border-[var(--border)] bg-[var(--surface-2)] p-1 shadow-[var(--shadow)]"
              style={{
                left: menuPos.left,
                top: menuPos.top,
                bottom: menuPos.bottom,
                width: menuPos.width,
              }}
              onPointerDown={(e: ReactPointerEvent) => e.stopPropagation()}
            >
              {options.map((opt) => {
                const active = opt.value === value;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    role="option"
                    aria-selected={active}
                    disabled={opt.disabled}
                    onClick={() => {
                      if (opt.disabled) return;
                      onChange(opt.value);
                      setOpen(false);
                    }}
                    className={`flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs ${
                      opt.disabled
                        ? "cursor-not-allowed opacity-45 text-[var(--dim)]"
                        : active
                          ? "bg-[var(--accent-soft)] font-medium text-[var(--text)]"
                          : "text-[var(--dim)] hover:bg-[var(--hover)] hover:text-[var(--text)]"
                    }`}
                  >
                    <span className="min-w-0 flex-1 truncate">{opt.label}</span>
                    {active ? (
                      <IconCheck size={13} className="shrink-0 text-[var(--accent)]" />
                    ) : null}
                  </button>
                );
              })}
            </div>,
            document.body,
          )
        : null}
    </>
  );
}
