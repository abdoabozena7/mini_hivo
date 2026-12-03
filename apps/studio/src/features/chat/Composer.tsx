import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ChangeEvent, CSSProperties, KeyboardEvent } from "react";
import { APPROVAL_POLICIES, ROUTING_MODES, SLASH_COMMANDS, evaluateSlashCommandAvailability } from "../../protocol/types";
import type {
  ApprovalPolicy,
  RoutingMode,
  RunStatus,
  SlashCommandSpec,
  SlashCommandState,
  SubmitTurnRequest,
} from "../../protocol/types";
import { SlashPaletteView, isSlashPaletteQuery, useSlashPalette } from "./SlashPalette";

/** Return `false` (or throw/reject) to signal the turn was not accepted; anything else means accepted. */
export type SubmitResult = void | boolean | Promise<void | boolean>;

export interface ComposerProps {
  onSubmit: (request: SubmitTurnRequest) => SubmitResult;
  /** Invoked for every slash command except /pause, /resume and /cancel, which use the run handlers. */
  onSlashCommand?: (spec: SlashCommandSpec) => void;
  onPause?: () => void;
  onResume?: () => void;
  onCancel?: () => void;

  runStatus?: RunStatus;
  hasActiveWorkspace?: boolean;
  hasCheckpoint?: boolean;
  /** Disables sending (for example while a turn is already owned by a run); run controls stay usable. */
  sendDisabled?: boolean;
  sendDisabledReason?: string;

  mode?: RoutingMode;
  onModeChange?: (mode: RoutingMode) => void;
  approvalPolicy?: ApprovalPolicy;
  onApprovalPolicyChange?: (policy: ApprovalPolicy) => void;

  /** Controlled draft; omit for an internal draft. */
  value?: string;
  onValueChange?: (value: string) => void;
  /** Initial text for the uncontrolled draft (e.g. from a welcome card). */
  initialValue?: string;

  createClientMessageId?: () => string;
  placeholder?: string;
  className?: string;
}

const ACTIVE_RUN_STATUSES: readonly RunStatus[] = [
  "running", "pausing", "paused", "waiting_clarification", "waiting_approval",
];

export function isRunActive(status: RunStatus | undefined): boolean {
  return status !== undefined && ACTIVE_RUN_STATUSES.includes(status);
}

export function defaultClientMessageId(): string {
  const c = globalThis.crypto as Crypto | undefined;
  if (c?.randomUUID) return `cm_${c.randomUUID()}`;
  return `cm_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}

interface PendingDraft {
  id: string;
  message: string;
  mode: RoutingMode;
  approval_policy: ApprovalPolicy;
}

export function Composer({
  onSubmit,
  onSlashCommand,
  onPause,
  onResume,
  onCancel,
  runStatus = "idle",
  hasActiveWorkspace = true,
  hasCheckpoint = false,
  sendDisabled = false,
  sendDisabledReason,
  mode: modeProp,
  onModeChange,
  approvalPolicy: policyProp,
  onApprovalPolicyChange,
  value: valueProp,
  onValueChange,
  initialValue = "",
  createClientMessageId = defaultClientMessageId,
  placeholder = "Ask Mini Hivo… (Enter to send, Shift+Enter for a new line, / for commands)",
  className,
}: ComposerProps) {
  const [draftState, setDraftState] = useState(initialValue);
  const [modeState, setModeState] = useState<RoutingMode>("auto");
  const [policyState, setPolicyState] = useState<ApprovalPolicy>("auto_safe");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dismissedFor, setDismissedFor] = useState<string | null>(null);

  const draft = valueProp ?? draftState;
  const mode = modeProp ?? modeState;
  const approvalPolicy = policyProp ?? policyState;
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const pendingRef = useRef<PendingDraft | null>(null);
  const inFlightRef = useRef(false);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const setDraft = useCallback(
    (next: string) => {
      if (valueProp === undefined) setDraftState(next);
      onValueChange?.(next);
    },
    [valueProp, onValueChange],
  );

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    if (el.scrollHeight > 0) el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
  }, [draft]);

  const hasActiveRun = isRunActive(runStatus);
  const availability = useMemo<SlashCommandState>(
    () => ({ hasActiveWorkspace, hasActiveRun, hasCheckpoint }),
    [hasActiveWorkspace, hasActiveRun, hasCheckpoint],
  );

  // Single entry point shared by the palette and the Pause / Resume / Cancel buttons.
  const executeCommand = useCallback(
    (spec: SlashCommandSpec) => {
      if (!evaluateSlashCommandAvailability(spec, availability).enabled) return;
      if (spec.command === "/pause") onPause?.();
      else if (spec.command === "/resume") onResume?.();
      else if (spec.command === "/cancel") onCancel?.();
      else onSlashCommand?.(spec);
      setDraft("");
      setDismissedFor(null);
      textareaRef.current?.focus();
    },
    [availability, onPause, onResume, onCancel, onSlashCommand, setDraft],
  );

  const paletteOpen = isSlashPaletteQuery(draft) && dismissedFor !== draft;
  const palette = useSlashPalette({
    query: draft,
    availability,
    onExecute: executeCommand,
    onClose: () => setDismissedFor(draft),
  });

  const trimmed = draft.trim();
  const canSend = trimmed.length > 0 && !submitting && !sendDisabled;

  const send = useCallback(async () => {
    if (!canSend || inFlightRef.current) return;
    // The id is reused for the same message/options until the turn is accepted.
    const prior = pendingRef.current;
    const pending: PendingDraft =
      prior && prior.message === trimmed && prior.mode === mode && prior.approval_policy === approvalPolicy
        ? prior
        : { id: createClientMessageId(), message: trimmed, mode, approval_policy: approvalPolicy };
    pendingRef.current = pending;
    inFlightRef.current = true;
    setSubmitting(true);
    setError(null);
    try {
      const result = await onSubmit({
        client_message_id: pending.id,
        message: pending.message,
        mode: pending.mode,
        approval_policy: pending.approval_policy,
      });
      if (result === false) {
        if (mountedRef.current) setError("Message was not accepted. You can retry.");
      } else {
        pendingRef.current = null;
        if (mountedRef.current) setDraft("");
      }
    } catch (err) {
      if (mountedRef.current) setError(err instanceof Error && err.message ? err.message : "Sending failed. You can retry.");
    } finally {
      inFlightRef.current = false;
      if (mountedRef.current) setSubmitting(false);
    }
  }, [canSend, trimmed, mode, approvalPolicy, createClientMessageId, onSubmit, setDraft]);

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (paletteOpen && palette.handleKeyDown(event)) return;
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      void send();
    }
  };

  const onChange = (event: ChangeEvent<HTMLTextAreaElement>) => {
    setDismissedFor(null);
    setDraft(event.target.value);
  };

  const changeMode = (next: RoutingMode) => {
    if (modeProp === undefined) setModeState(next);
    onModeChange?.(next);
  };
  const changePolicy = (next: ApprovalPolicy) => {
    if (policyProp === undefined) setPolicyState(next);
    onApprovalPolicyChange?.(next);
  };

  const commandSpec = (command: string) => SLASH_COMMANDS.find((c) => c.command === command)!;
  const runButton = (command: "/pause" | "/resume" | "/cancel", testId: string, label: string) => {
    const spec = commandSpec(command);
    const state = evaluateSlashCommandAvailability(spec, availability);
    return (
      <button
        type="button"
        data-testid={testId}
        disabled={!state.enabled}
        title={state.enabled ? spec.description : state.disabledReason}
        onClick={() => executeCommand(spec)}
        style={{ ...styles.runButton, opacity: state.enabled ? 1 : 0.5 }}
      >
        {label}
      </button>
    );
  };

  const disabledSendReason = sendDisabled ? sendDisabledReason : undefined;

  return (
    <div className={className} data-testid="composer" style={styles.root}>
      {paletteOpen ? (
        <div style={styles.palette}>
          <SlashPaletteView controller={palette} idPrefix="composer-slash" />
        </div>
      ) : null}

      {hasActiveRun ? (
        <div data-testid="run-controls" style={styles.runBar}>
          <span data-testid="run-status" style={styles.status}>{runStatus.replace(/_/g, " ")}</span>
          {runStatus === "paused"
            ? runButton("/resume", "composer-resume", "Resume")
            : runButton("/pause", "composer-pause", runStatus === "pausing" ? "Pausing…" : "Pause")}
          {runButton("/cancel", "composer-cancel", "Cancel")}
        </div>
      ) : null}

      <div style={styles.box}>
        <textarea
          ref={textareaRef}
          data-testid="composer-input"
          dir="auto"
          rows={1}
          value={draft}
          placeholder={placeholder}
          aria-label="Message"
          aria-expanded={paletteOpen}
          aria-activedescendant={
            paletteOpen && palette.items[palette.activeIndex]
              ? `composer-slash-${palette.items[palette.activeIndex].spec.command.slice(1)}`
              : undefined
          }
          onChange={onChange}
          onKeyDown={onKeyDown}
          style={styles.textarea}
        />
        <button
          type="button"
          data-testid="composer-send"
          disabled={!canSend}
          title={disabledSendReason}
          aria-label="Send message"
          onClick={() => void send()}
          style={{ ...styles.send, opacity: canSend ? 1 : 0.5 }}
        >
          {submitting ? "Sending…" : "Send"}
        </button>
      </div>

      <div style={styles.optionsRow}>
        <label style={styles.option}>
          <span>Mode</span>
          <select
            data-testid="mode-selector"
            value={mode}
            onChange={(e) => changeMode(e.target.value as RoutingMode)}
            style={styles.select}
          >
            {ROUTING_MODES.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </label>
        <label style={styles.option}>
          <span>Approval</span>
          <select
            data-testid="approval-selector"
            value={approvalPolicy}
            onChange={(e) => changePolicy(e.target.value as ApprovalPolicy)}
            style={styles.select}
          >
            {APPROVAL_POLICIES.map((p) => (
              <option key={p} value={p}>{p}</option>
            ))}
          </select>
        </label>
        {disabledSendReason ? <span style={styles.hint}>{disabledSendReason}</span> : null}
      </div>

      {error ? (
        <div data-testid="composer-error" role="alert" style={styles.error}>{error}</div>
      ) : null}
    </div>
  );
}

const styles = {
  root: { position: "relative", display: "flex", flexDirection: "column", gap: 8, padding: "10px 16px 14px" },
  palette: { position: "absolute", insetInline: 16, bottom: "100%", marginBottom: 4, zIndex: 20 },
  runBar: { display: "flex", alignItems: "center", gap: 8 },
  status: { fontSize: 12, textTransform: "capitalize", color: "var(--oc-text-muted, #9aa3b2)", marginInlineEnd: "auto" },
  runButton: {
    cursor: "pointer",
    font: "inherit",
    fontSize: 12,
    padding: "3px 12px",
    borderRadius: 6,
    color: "inherit",
    border: "1px solid var(--oc-border, #3a3f4b)",
    background: "var(--oc-surface-raised, #1b1f27)",
  },
  box: {
    display: "flex",
    alignItems: "flex-end",
    gap: 8,
    padding: 8,
    borderRadius: 12,
    border: "1px solid var(--oc-border, #3a3f4b)",
    background: "var(--oc-surface-raised, #1b1f27)",
  },
  textarea: {
    flex: 1,
    resize: "none",
    minHeight: 24,
    maxHeight: 200,
    border: 0,
    outline: "none",
    font: "inherit",
    lineHeight: 1.5,
    color: "inherit",
    background: "transparent",
  },
  send: {
    cursor: "pointer",
    font: "inherit",
    fontWeight: 600,
    padding: "6px 16px",
    borderRadius: 8,
    border: 0,
    color: "var(--oc-on-accent, #0b1220)",
    background: "var(--oc-accent, #6ea8fe)",
  },
  optionsRow: { display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap", fontSize: 12 },
  option: { display: "inline-flex", alignItems: "center", gap: 6, color: "var(--oc-text-muted, #9aa3b2)" },
  select: {
    font: "inherit",
    color: "inherit",
    padding: "2px 6px",
    borderRadius: 6,
    border: "1px solid var(--oc-border, #3a3f4b)",
    background: "var(--oc-surface-raised, #1b1f27)",
  },
  hint: { color: "#d29922" },
  error: { fontSize: 12, color: "#f85149" },
} satisfies Record<string, CSSProperties>;

export default Composer;
