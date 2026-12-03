import { useCallback, useLayoutEffect, useRef, useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import type { ChatMessage, JsonObject } from "../../protocol/types";
import { MarkdownRenderer } from "./MarkdownRenderer";

export interface StreamingDraft {
  messageId: string;
  /** Exact text accumulated from `message.delta` events so far. */
  content: string;
}

export interface QuickAction {
  id: string;
  title: string;
  subtitle: string;
  prompt: string;
  dir: "ltr" | "rtl";
}

export const QUICK_ACTIONS: readonly QuickAction[] = [
  {
    id: "ask-en",
    title: "Ask about this project",
    subtitle: "Explain how the codebase is structured.",
    prompt: "Explain how this project is structured and what each main folder does.",
    dir: "ltr",
  },
  {
    id: "ask-ar",
    title: "اسأل عن المشروع",
    subtitle: "اشرح لي بنية المشروع بالعربية.",
    prompt: "اشرح لي بنية هذا المشروع وما وظيفة كل مجلد رئيسي.",
    dir: "rtl",
  },
  {
    id: "web-app",
    title: "Build a web app",
    subtitle: "Create a small responsive web app.",
    prompt: "Create a small responsive web app with an index.html, styles.css and app.js.",
    dir: "ltr",
  },
  {
    id: "python-cli",
    title: "Create a Python CLI",
    subtitle: "A command-line tool with tests.",
    prompt: "Create a Python command-line tool with argparse and a few unit tests.",
    dir: "ltr",
  },
];

export interface ThreadFeedProps {
  messages: readonly ChatMessage[];
  /** Live assistant draft built from `message.delta` chunks; null when nothing is streaming. */
  streamingDraft?: StreamingDraft | null;
  /** Latest `step.rationale` text for the running step. */
  stepRationale?: string | null;
  hasActiveWorkspace?: boolean;
  /** Receives the prompt text of a welcome card; the host decides to prefill or submit. */
  onQuickAction?: (prompt: string, action: QuickAction) => void;
  onOpenFile?: (path: string) => void;
  /** Distance from the bottom (px) within which new content keeps auto-scrolling. */
  nearBottomThreshold?: number;
  className?: string;
}

const NEAR_BOTTOM_DEFAULT = 80;

function firstNumber(usage: JsonObject, keys: string[]): number | null {
  for (const key of keys) {
    const value = usage[key];
    if (typeof value === "number" && Number.isFinite(value)) return value;
  }
  return null;
}

/** Only values reported by the provider are shown; nothing is estimated. */
export function formatTokenUsage(usage: JsonObject | null | undefined): string | null {
  if (!usage) return null;
  const input = firstNumber(usage, ["input_tokens", "prompt_tokens"]);
  const output = firstNumber(usage, ["output_tokens", "completion_tokens"]);
  const total = firstNumber(usage, ["total_tokens"]) ?? (input !== null && output !== null ? input + output : null);
  const parts: string[] = [];
  if (input !== null) parts.push(`${input.toLocaleString("en-US")} in`);
  if (output !== null) parts.push(`${output.toLocaleString("en-US")} out`);
  if (total !== null) parts.push(`${total.toLocaleString("en-US")} total`);
  return parts.length ? `${parts.join(" · ")} tokens` : null;
}

function MessageBubble({
  role,
  children,
  streaming,
  messageId,
  usage,
}: {
  role: "user" | "assistant" | "system";
  children: ReactNode;
  streaming?: boolean;
  messageId: string;
  usage?: string | null;
}) {
  return (
    <div style={{ ...styles.messageRow, justifyContent: role === "user" ? "flex-end" : "flex-start" }}>
      <div
        data-testid="message-bubble"
        data-role={role}
        data-message-id={messageId}
        data-streaming={streaming ? "true" : undefined}
        style={{ ...styles.bubble, ...styles[role] }}
      >
        {children}
        {usage ? (
          <div data-testid="token-usage" style={styles.usage} dir="ltr">{usage}</div>
        ) : null}
      </div>
    </div>
  );
}

export function ThreadFeed({
  messages,
  streamingDraft = null,
  stepRationale = null,
  hasActiveWorkspace = true,
  onQuickAction,
  onOpenFile,
  nearBottomThreshold = NEAR_BOTTOM_DEFAULT,
  className,
}: ThreadFeedProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const nearBottomRef = useRef(true);
  const [hasUnseen, setHasUnseen] = useState(false);

  // Tool messages are internal transcript entries; the feed shows user/assistant/system only.
  const visible = messages.filter((m) => m.role === "user" || m.role === "assistant" || m.role === "system");
  const draft = streamingDraft && !messages.some((m) => m.message_id === streamingDraft.messageId) ? streamingDraft : null;
  const isEmpty = visible.length === 0 && !draft;
  const lastVisible = visible[visible.length - 1];

  const scrollToBottom = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    nearBottomRef.current = true;
    setHasUnseen(false);
  }, []);

  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight <= nearBottomThreshold;
    nearBottomRef.current = near;
    if (near) setHasUnseen(false);
  }, [nearBottomThreshold]);

  const lastUserSent = lastVisible?.role === "user" ? lastVisible.message_id : null;
  const forcedFor = useRef<string | null>(null);
  useLayoutEffect(() => {
    // The user's own new message always jumps to the bottom; other content only when near it.
    const ownMessage = lastUserSent !== null && forcedFor.current !== lastUserSent;
    if (ownMessage) forcedFor.current = lastUserSent;
    if (ownMessage || nearBottomRef.current) scrollToBottom();
    else setHasUnseen(true);
  }, [visible.length, draft?.content, stepRationale, lastUserSent, scrollToBottom]);

  return (
    <div className={className} style={styles.wrapper}>
      <div
        ref={scrollRef}
        data-testid="thread-scroll"
        role="log"
        aria-live="polite"
        aria-label="Conversation"
        onScroll={onScroll}
        style={styles.scroll}
      >
        {isEmpty ? (
          <div data-testid="welcome-panel" style={styles.welcome}>
            <h2 style={styles.welcomeTitle}>What should we build?</h2>
            <p dir="auto" style={styles.welcomeText}>
              {hasActiveWorkspace
                ? "Pick a starting point or type a request below. · اختر نقطة بداية أو اكتب طلبك أدناه."
                : "Select or create a workspace first. · اختر مساحة عمل أولاً."}
            </p>
            <div style={styles.cards}>
              {QUICK_ACTIONS.map((action) => (
                <button
                  key={action.id}
                  type="button"
                  data-testid={`quick-action-${action.id}`}
                  dir={action.dir}
                  style={styles.card}
                  onClick={() => onQuickAction?.(action.prompt, action)}
                >
                  <span style={styles.cardTitle}>{action.title}</span>
                  <span style={styles.cardSub}>{action.subtitle}</span>
                </button>
              ))}
            </div>
          </div>
        ) : null}

        {visible.map((message) => (
          <MessageBubble
            key={message.message_id}
            role={message.role as "user" | "assistant" | "system"}
            messageId={message.message_id}
            usage={message.role === "assistant" ? formatTokenUsage(message.token_usage) : null}
          >
            {message.role === "user" ? (
              <div dir="auto" style={styles.plain}>{message.content}</div>
            ) : (
              <MarkdownRenderer text={message.content} onOpenFile={onOpenFile} />
            )}
          </MessageBubble>
        ))}

        {draft ? (
          <MessageBubble role="assistant" messageId={draft.messageId} streaming>
            <MarkdownRenderer text={draft.content} isStreaming onOpenFile={onOpenFile} />
          </MessageBubble>
        ) : null}

        {stepRationale ? (
          <div style={styles.messageRow}>
            <div data-testid="step-rationale" role="status" dir="auto" style={styles.rationale}>
              {stepRationale}
            </div>
          </div>
        ) : null}
      </div>
      {hasUnseen ? (
        <button type="button" data-testid="scroll-to-bottom" onClick={scrollToBottom} style={styles.jump}>
          Jump to latest ↓
        </button>
      ) : null}
    </div>
  );
}

const styles = {
  wrapper: { position: "relative", flex: 1, minHeight: 0, display: "flex", flexDirection: "column" },
  scroll: { flex: 1, minHeight: 0, overflowY: "auto", padding: "16px 20px", display: "flex", flexDirection: "column", gap: 12 },
  messageRow: { display: "flex" },
  bubble: { maxWidth: "min(760px, 92%)", padding: "10px 14px", borderRadius: 12, minWidth: 0 },
  user: { background: "var(--oc-user-bubble, #26456e)", color: "var(--oc-user-text, #f1f5fb)" },
  assistant: { background: "var(--oc-assistant-bubble, #1b1f27)", border: "1px solid var(--oc-border, #3a3f4b)" },
  system: {
    background: "transparent",
    border: "1px dashed var(--oc-border, #3a3f4b)",
    color: "var(--oc-text-muted, #9aa3b2)",
    fontSize: 13,
  },
  plain: { whiteSpace: "pre-wrap", overflowWrap: "anywhere", lineHeight: 1.6 },
  usage: { marginTop: 6, fontSize: 11, color: "var(--oc-text-muted, #9aa3b2)" },
  rationale: {
    display: "inline-flex",
    padding: "4px 12px",
    borderRadius: 999,
    fontSize: 12,
    color: "var(--oc-text-muted, #9aa3b2)",
    background: "var(--oc-accent-soft, rgba(110,168,254,0.12))",
    maxWidth: "min(760px, 92%)",
    overflowWrap: "anywhere",
  },
  welcome: { margin: "auto", textAlign: "center", maxWidth: 720, padding: "24px 0" },
  welcomeTitle: { margin: "0 0 6px", fontSize: 24 },
  welcomeText: { margin: "0 0 18px", color: "var(--oc-text-muted, #9aa3b2)" },
  cards: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 10 },
  card: {
    display: "flex",
    flexDirection: "column",
    gap: 4,
    padding: "12px 14px",
    textAlign: "start",
    cursor: "pointer",
    font: "inherit",
    color: "inherit",
    borderRadius: 10,
    border: "1px solid var(--oc-border, #3a3f4b)",
    background: "var(--oc-surface-raised, #1b1f27)",
  },
  cardTitle: { fontWeight: 600 },
  cardSub: { fontSize: 12, color: "var(--oc-text-muted, #9aa3b2)" },
  jump: {
    position: "absolute",
    insetInlineEnd: 20,
    bottom: 12,
    cursor: "pointer",
    font: "inherit",
    fontSize: 12,
    padding: "4px 12px",
    borderRadius: 999,
    color: "inherit",
    border: "1px solid var(--oc-border, #3a3f4b)",
    background: "var(--oc-surface-raised, #1b1f27)",
  },
} satisfies Record<string, CSSProperties>;

export default ThreadFeed;
