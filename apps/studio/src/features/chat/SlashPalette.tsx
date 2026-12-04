import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties, KeyboardEvent as ReactKeyboardEvent } from "react";
import { SLASH_COMMANDS, evaluateSlashCommandAvailability } from "../../protocol/types";
import type { SlashCommandAvailability, SlashCommandSpec, SlashCommandState } from "../../protocol/types";

export interface SlashPaletteItem {
  spec: SlashCommandSpec;
  availability: SlashCommandAvailability;
}

/** The palette is open only while the draft is a single `/token` (no space typed yet). */
export function isSlashPaletteQuery(input: string): boolean {
  return /^\/\S*$/.test(input);
}

export function slashItemName(spec: Pick<SlashCommandSpec, "command">): string {
  return spec.command.replace(/^\//, "");
}

function normalizeSearchText(text: string): string {
  return text.toLowerCase().replace(/\u0629/g, "\u0647").replace(/[\u0623\u0625\u0622]/g, "\u0627");
}

export function filterSlashCommands(
  query: string,
  commands: readonly SlashCommandSpec[] = SLASH_COMMANDS,
): SlashCommandSpec[] {
  const term = normalizeSearchText(query.trim().replace(/^\//, ""));
  if (!term) return [...commands];
  const matches = commands.filter(
    (spec) =>
      [spec.command, spec.label_en, spec.label_ar, spec.description].some((value) => normalizeSearchText(value).includes(term)),
  );
  // Command-name prefix matches first; otherwise keep the protocol order.
  const rank = (spec: SlashCommandSpec) => (slashItemName(spec).toLowerCase().startsWith(term) ? 0 : 1);
  return matches
    .map((spec, index) => ({ spec, index }))
    .sort((a, b) => rank(a.spec) - rank(b.spec) || a.index - b.index)
    .map(({ spec }) => spec);
}

export interface UseSlashPaletteOptions {
  query: string;
  availability: SlashCommandState;
  commands?: readonly SlashCommandSpec[];
  onExecute: (spec: SlashCommandSpec) => void;
  onClose: () => void;
}

export interface SlashPaletteController {
  items: SlashPaletteItem[];
  activeIndex: number;
  setActiveIndex: (index: number) => void;
  execute: (item: SlashPaletteItem) => boolean;
  /** Returns true when the key was consumed by the palette. */
  handleKeyDown: (event: Pick<ReactKeyboardEvent, "key" | "preventDefault" | "shiftKey"> & { nativeEvent?: { isComposing?: boolean } }) => boolean;
}

export function useSlashPalette({ query, availability, commands = SLASH_COMMANDS, onExecute, onClose }: UseSlashPaletteOptions): SlashPaletteController {
  const items = useMemo<SlashPaletteItem[]>(
    () => filterSlashCommands(query, commands).map((spec) => ({ spec, availability: evaluateSlashCommandAvailability(spec, availability) })),
    [query, commands, availability.hasActiveWorkspace, availability.hasActiveRun, availability.hasCheckpoint], // eslint-disable-line react-hooks/exhaustive-deps
  );
  const [rawIndex, setActiveIndex] = useState(0);
  useEffect(() => setActiveIndex(0), [query]);
  const activeIndex = items.length === 0 ? 0 : Math.min(rawIndex, items.length - 1);

  const execute = useCallback(
    (item: SlashPaletteItem) => {
      if (!item.availability.enabled) return false;
      onExecute(item.spec);
      return true;
    },
    [onExecute],
  );

  const handleKeyDown = useCallback<SlashPaletteController["handleKeyDown"]>(
    (event) => {
      if (event.nativeEvent?.isComposing) return false;
      switch (event.key) {
        case "Escape":
          event.preventDefault();
          onClose();
          return true;
        case "ArrowDown":
        case "ArrowUp": {
          if (items.length === 0) return false;
          event.preventDefault();
          const step = event.key === "ArrowDown" ? 1 : -1;
          setActiveIndex((activeIndex + step + items.length) % items.length);
          return true;
        }
        case "Enter":
        case "Tab": {
          if (event.key === "Enter" && event.shiftKey) return false;
          if (items.length === 0) return false;
          event.preventDefault();
          execute(items[activeIndex]);
          return true;
        }
        default:
          return false;
      }
    },
    [items, activeIndex, execute, onClose],
  );

  return { items, activeIndex, setActiveIndex, execute, handleKeyDown };
}

export interface SlashPaletteViewProps {
  controller: SlashPaletteController;
  /** DOM id prefix so several palettes can coexist. */
  idPrefix?: string;
  className?: string;
}

/** Presentational list driven by a controller (used by Composer, whose textarea owns focus). */
export function SlashPaletteView({ controller, idPrefix = "slash", className }: SlashPaletteViewProps) {
  const { items, activeIndex, setActiveIndex, execute } = controller;
  const activeRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    activeRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [activeIndex, items]);

  const active = items[activeIndex];
  return (
    <div
      className={className}
      data-testid="slash-palette"
      role="listbox"
      aria-label="Slash commands"
      aria-activedescendant={active ? `${idPrefix}-${slashItemName(active.spec)}` : undefined}
      style={styles.root}
    >
      {items.length === 0 ? (
        <div data-testid="slash-empty" style={styles.empty}>No matching commands</div>
      ) : (
        items.map((item, index) => {
          const name = slashItemName(item.spec);
          const enabled = item.availability.enabled;
          const isActive = index === activeIndex;
          const reason = item.availability.enabled ? null : item.availability.disabledReason;
          return (
            <div
              key={item.spec.command}
              id={`${idPrefix}-${name}`}
              ref={isActive ? activeRef : undefined}
              role="option"
              aria-selected={isActive}
              aria-disabled={!enabled}
              data-testid={`slash-item-${name}`}
              data-enabled={enabled ? "true" : "false"}
              data-active={isActive ? "true" : "false"}
              style={{ ...styles.item, ...(isActive ? styles.itemActive : null), opacity: enabled ? 1 : 0.7 }}
              onMouseDown={(event) => event.preventDefault()}
              onMouseEnter={() => setActiveIndex(index)}
              onClick={() => execute(item)}
            >
              <div style={styles.row}>
                <span style={styles.command} dir="ltr">{item.spec.command}</span>
                <span style={styles.label}>{item.spec.label_en}</span>
                <span style={styles.labelAr} dir="rtl" lang="ar">{item.spec.label_ar}</span>
                <span
                  data-testid={`slash-item-${name}-badge`}
                  style={{ ...styles.badge, ...(enabled ? styles.badgeOk : styles.badgeOff) }}
                >
                  {enabled ? "Available" : "Disabled"}
                </span>
              </div>
              <div style={styles.description} dir="auto">{item.spec.description}</div>
              {reason ? (
                <div data-testid={`slash-item-${name}-reason`} style={styles.reason}>{reason}</div>
              ) : null}
            </div>
          );
        })
      )}
    </div>
  );
}

export interface SlashPaletteProps {
  /** Composer draft, e.g. "/pa". */
  query: string;
  availability: SlashCommandState;
  commands?: readonly SlashCommandSpec[];
  /** Called only for commands whose availability is enabled. */
  onExecute: (spec: SlashCommandSpec) => void;
  onClose: () => void;
  className?: string;
}

/**
 * Standalone palette: owns its controller and handles keyboard events that reach it.
 * Focus the listbox (or dispatch keys to it) for ArrowUp/Down, Enter/Tab and Escape.
 */
export function SlashPalette({ className, ...options }: SlashPaletteProps) {
  const controller = useSlashPalette(options);
  return (
    <div onKeyDown={(event) => { controller.handleKeyDown(event); }} tabIndex={-1} style={{ outline: "none" }}>
      <SlashPaletteView controller={controller} className={className} />
    </div>
  );
}

const styles = {
  root: {
    maxHeight: 280,
    overflowY: "auto",
    border: "1px solid var(--oc-border, #3a3f4b)",
    borderRadius: 10,
    background: "var(--oc-surface-raised, #1b1f27)",
    boxShadow: "0 8px 24px rgba(0,0,0,0.35)",
    padding: 4,
  },
  empty: { padding: "10px 12px", color: "var(--oc-text-muted, #9aa3b2)", fontSize: 13 },
  item: { padding: "6px 10px", borderRadius: 8, cursor: "pointer" },
  itemActive: { background: "var(--oc-accent-soft, rgba(110,168,254,0.16))" },
  row: { display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" },
  command: { fontFamily: "var(--oc-font-mono, ui-monospace, Menlo, Consolas, monospace)", fontWeight: 600 },
  label: { fontSize: 13 },
  labelAr: { fontSize: 13, color: "var(--oc-text-muted, #9aa3b2)" },
  badge: { marginInlineStart: "auto", fontSize: 11, padding: "1px 8px", borderRadius: 999, fontWeight: 600 },
  badgeOk: { color: "#3fb950", background: "rgba(63,185,80,0.15)" },
  badgeOff: { color: "#d29922", background: "rgba(210,153,34,0.15)" },
  description: { fontSize: 12, color: "var(--oc-text-muted, #9aa3b2)", marginTop: 2 },
  reason: { fontSize: 12, color: "#d29922", marginTop: 2 },
} satisfies Record<string, CSSProperties>;

export default SlashPalette;
