import { Fragment, useEffect, useRef, useState } from "react";
import type { CSSProperties, ReactNode } from "react";

/**
 * Safe Markdown renderer. Everything is emitted as React elements (never raw HTML),
 * so model output cannot inject markup. Text is rendered exactly as received: there is
 * no typing replay; the live cursor badge is shown only while `isStreaming` is true.
 */

export interface MarkdownRendererProps {
  text: string;
  isStreaming?: boolean;
  /** Called with a workspace-relative path when the user activates a file reference. */
  onOpenFile?: (path: string) => void;
  className?: string;
}

type Block =
  | { kind: "code"; lang: string; code: string }
  | { kind: "heading"; level: number; text: string }
  | { kind: "list"; ordered: boolean; start: number; items: string[] }
  | { kind: "table"; header: string[]; align: Array<"left" | "center" | "right" | undefined>; rows: string[][] }
  | { kind: "quote"; text: string }
  | { kind: "hr" }
  | { kind: "paragraph"; text: string };

const FENCE_RE = /^\s{0,3}(`{3,}|~{3,})\s*([^\s`]*)[^`]*$/;
const HEADING_RE = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const UL_RE = /^\s{0,3}[-*+]\s+(.*)$/;
const OL_RE = /^\s{0,3}(\d{1,9})[.)]\s+(.*)$/;
const HR_RE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const QUOTE_RE = /^\s{0,3}>\s?(.*)$/;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$/;

function splitTableRow(line: string): string[] {
  let body = line.trim();
  if (body.startsWith("|")) body = body.slice(1);
  if (body.endsWith("|") && !body.endsWith("\\|")) body = body.slice(0, -1);
  const cells: string[] = [];
  let current = "";
  for (let i = 0; i < body.length; i++) {
    const ch = body[i];
    if (ch === "\\" && body[i + 1] === "|") {
      current += "|";
      i++;
    } else if (ch === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += ch;
    }
  }
  cells.push(current.trim());
  return cells;
}

function isBlockStart(line: string, next: string | undefined): boolean {
  return (
    FENCE_RE.test(line) ||
    HEADING_RE.test(line) ||
    UL_RE.test(line) ||
    OL_RE.test(line) ||
    HR_RE.test(line) ||
    QUOTE_RE.test(line) ||
    (line.includes("|") && next !== undefined && TABLE_SEP_RE.test(next) && next.includes("-"))
  );
}

export function parseMarkdownBlocks(source: string): Block[] {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const blocks: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim() === "") {
      i++;
      continue;
    }
    const fence = FENCE_RE.exec(line);
    if (fence) {
      const marker = fence[1];
      const codeLines: string[] = [];
      i++;
      // An unterminated fence (still streaming) renders as an open code block.
      while (i < lines.length) {
        const closing = lines[i].trim();
        if (closing.startsWith(marker[0].repeat(marker.length)) && /^(`+|~+)$/.test(closing)) break;
        codeLines.push(lines[i]);
        i++;
      }
      i++;
      blocks.push({ kind: "code", lang: fence[2] ?? "", code: codeLines.join("\n") });
      continue;
    }
    const heading = HEADING_RE.exec(line);
    if (heading) {
      blocks.push({ kind: "heading", level: heading[1].length, text: heading[2] });
      i++;
      continue;
    }
    if (HR_RE.test(line)) {
      blocks.push({ kind: "hr" });
      i++;
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && lines[i + 1].includes("-") && TABLE_SEP_RE.test(lines[i + 1])) {
      const header = splitTableRow(line);
      const align = splitTableRow(lines[i + 1]).map((spec) => {
        const left = spec.startsWith(":");
        const right = spec.endsWith(":");
        return left && right ? ("center" as const) : right ? ("right" as const) : left ? ("left" as const) : undefined;
      });
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].trim() !== "" && lines[i].includes("|")) {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      blocks.push({ kind: "table", header, align, rows });
      continue;
    }
    if (QUOTE_RE.test(line)) {
      const quoted: string[] = [];
      while (i < lines.length && QUOTE_RE.test(lines[i])) {
        quoted.push(QUOTE_RE.exec(lines[i])![1]);
        i++;
      }
      blocks.push({ kind: "quote", text: quoted.join("\n") });
      continue;
    }
    const ul = UL_RE.exec(line);
    const ol = OL_RE.exec(line);
    if (ul || ol) {
      const ordered = Boolean(ol);
      const start = ol ? Number(ol[1]) : 1;
      const items: string[] = [];
      while (i < lines.length) {
        const match = ordered ? OL_RE.exec(lines[i]) : UL_RE.exec(lines[i]);
        if (!match || (!ordered && HR_RE.test(lines[i]))) break;
        const item = [ordered ? match[2] : match[1]];
        i++;
        // Indented continuation lines belong to the current item.
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !UL_RE.test(lines[i]) && !OL_RE.test(lines[i])) {
          item.push(lines[i].trim());
          i++;
        }
        items.push(item.join("\n"));
      }
      blocks.push({ kind: "list", ordered, start, items });
      continue;
    }
    const para: string[] = [line];
    i++;
    while (i < lines.length && lines[i].trim() !== "" && !isBlockStart(lines[i], lines[i + 1])) {
      para.push(lines[i]);
      i++;
    }
    blocks.push({ kind: "paragraph", text: para.join("\n") });
  }
  return blocks;
}

const FILE_EXTENSIONS = new Set([
  "py", "pyi", "ts", "tsx", "js", "jsx", "mjs", "cjs", "json", "jsonc", "md", "mdx", "txt", "toml", "yaml", "yml",
  "html", "htm", "css", "scss", "rs", "go", "java", "kt", "c", "h", "cc", "cpp", "hpp", "cs", "rb", "php", "sh",
  "ps1", "bat", "sql", "xml", "ini", "cfg", "env", "lock", "csv", "svg", "vue", "svelte",
]);

/** Returns a normalized workspace-relative path, or null when `candidate` is not one. */
export function asWorkspacePath(candidate: string): string | null {
  const stripped = candidate.replace(/:\d+(?::\d+)?$/, "");
  if (!stripped || /\s/.test(stripped) || /^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(stripped)) return null;
  const normalized = stripped.replace(/\\/g, "/").replace(/^\.\//, "");
  if (normalized.startsWith("/") || normalized.includes("//") || normalized.split("/").includes("..")) return null;
  if (!/^[\w.@+-]+(?:\/[\w.@+-]+)*$/.test(normalized)) return null;
  const name = normalized.slice(normalized.lastIndexOf("/") + 1);
  const dot = name.lastIndexOf(".");
  if (dot <= 0 && !/^(Dockerfile|Makefile)$/.test(name)) return null;
  if (dot > 0 && !FILE_EXTENSIONS.has(name.slice(dot + 1).toLowerCase())) return null;
  return normalized;
}

const INLINE_RE =
  /(`+)([\s\S]+?)\1|\[([^\]\n]+)\]\(([^)\s]+)\)|\*\*([^*\n]+?)\*\*|__([^_\n]+?)__|(?<![\w*])\*([^*\s][^*\n]*?)\*(?![\w*])|(?<![\w_])_([^_\s][^_\n]*?)_(?![\w_])|~~([^~\n]+?)~~|(\n)/g;
const PATH_RE = /[\w.@+\\/-]+\.[A-Za-z][A-Za-z0-9]{0,7}(?::\d+(?::\d+)?)?|(?:Dockerfile|Makefile)/g;

function isSafeHref(href: string): boolean {
  return /^(https?:\/\/|mailto:)/i.test(href);
}

function FileLink({ path, label, onOpenFile, code }: { path: string; label: string; onOpenFile?: (path: string) => void; code?: boolean }) {
  const content = code ? <code dir="ltr" style={styles.inlineCode}>{label}</code> : <span dir="ltr" style={styles.bidiIsolate}>{label}</span>;
  if (!onOpenFile) return content;
  return (
    <button
      type="button"
      data-testid="file-link"
      data-path={path}
      title={`Open ${path}`}
      style={styles.fileLink}
      onClick={() => onOpenFile(path)}
    >
      {content}
    </button>
  );
}

function renderPlainText(text: string, keyPrefix: string, onOpenFile?: (path: string) => void): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let n = 0;
  PATH_RE.lastIndex = 0;
  for (let match = PATH_RE.exec(text); match; match = PATH_RE.exec(text)) {
    const before = text[match.index - 1];
    const path = asWorkspacePath(match[0]);
    if (!path || (before !== undefined && /[\w/\\:.]/.test(before))) continue;
    if (match.index > last) out.push(text.slice(last, match.index));
    out.push(<FileLink key={`${keyPrefix}-f${n++}`} path={path} label={match[0]} onOpenFile={onOpenFile} />);
    last = match.index + match[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

export function renderInline(text: string, keyPrefix: string, onOpenFile?: (path: string) => void): ReactNode[] {
  const out: ReactNode[] = [];
  const re = new RegExp(INLINE_RE.source, "g");
  let last = 0;
  let n = 0;
  for (let match = re.exec(text); match; match = re.exec(text)) {
    if (match.index > last) out.push(...renderPlainText(text.slice(last, match.index), `${keyPrefix}-t${n}`, onOpenFile));
    const key = `${keyPrefix}-${n++}`;
    if (match[1] !== undefined) {
      const code = match[2].trim();
      const path = asWorkspacePath(code);
      out.push(
        path ? (
          <FileLink key={key} path={path} label={code} onOpenFile={onOpenFile} code />
        ) : (
          <code key={key} dir="ltr" style={styles.inlineCode}>{code}</code>
        ),
      );
    } else if (match[3] !== undefined) {
      const href = match[4];
      const inner = renderInline(match[3], key, onOpenFile);
      const filePath = asWorkspacePath(href);
      if (isSafeHref(href)) {
        out.push(<a key={key} href={href} target="_blank" rel="noopener noreferrer nofollow" style={styles.link}>{inner}</a>);
      } else if (filePath && onOpenFile) {
        out.push(
          <button key={key} type="button" data-testid="file-link" data-path={filePath} style={styles.fileLink} onClick={() => onOpenFile(filePath)}>
            {inner}
          </button>,
        );
      } else {
        out.push(<Fragment key={key}>{inner}</Fragment>);
      }
    } else if (match[5] !== undefined || match[6] !== undefined) {
      out.push(<strong key={key}>{renderInline(match[5] ?? match[6], key, onOpenFile)}</strong>);
    } else if (match[7] !== undefined || match[8] !== undefined) {
      out.push(<em key={key}>{renderInline(match[7] ?? match[8], key, onOpenFile)}</em>);
    } else if (match[9] !== undefined) {
      out.push(<del key={key}>{renderInline(match[9], key, onOpenFile)}</del>);
    } else {
      out.push(<br key={key} />);
    }
    last = match.index + match[0].length;
  }
  if (last < text.length) out.push(...renderPlainText(text.slice(last), `${keyPrefix}-t${n}`, onOpenFile));
  return out;
}

export interface CodeBlockProps {
  code: string;
  lang?: string;
}

export function CodeBlock({ code, lang }: CodeBlockProps) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current);
  }, []);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  };

  return (
    <div dir="ltr" data-testid="code-block" style={styles.codeWrap}>
      <div style={styles.codeHeader}>
        <span data-testid="code-lang" style={styles.codeLang}>{lang || "text"}</span>
        <button type="button" data-testid="code-copy" aria-label="Copy code" onClick={copy} style={styles.copyButton}>
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      <pre style={styles.pre}>
        <code data-language={lang || undefined}>{code}</code>
      </pre>
    </div>
  );
}

function renderBlock(block: Block, index: number, onOpenFile?: (path: string) => void): ReactNode {
  const key = `b${index}`;
  switch (block.kind) {
    case "code":
      return <CodeBlock key={key} code={block.code} lang={block.lang} />;
    case "heading": {
      const Tag = `h${Math.min(block.level, 6)}` as "h1";
      return (
        <Tag key={key} dir="auto" style={{ ...styles.heading, fontSize: `${Math.max(1.5 - (block.level - 1) * 0.15, 1)}em` }}>
          {renderInline(block.text, key, onOpenFile)}
        </Tag>
      );
    }
    case "list": {
      const Tag = block.ordered ? "ol" : "ul";
      return (
        <Tag key={key} dir="auto" start={block.ordered ? block.start : undefined} style={styles.list}>
          {block.items.map((item, i) => (
            <li key={`${key}-${i}`} dir="auto">{renderInline(item, `${key}-${i}`, onOpenFile)}</li>
          ))}
        </Tag>
      );
    }
    case "table":
      return (
        <div key={key} style={styles.tableWrap}>
          <table style={styles.table}>
            <thead>
              <tr>
                {block.header.map((cell, c) => (
                  <th key={c} dir="auto" style={{ ...styles.cell, ...styles.th, textAlign: block.align[c] }}>
                    {renderInline(cell, `${key}-h${c}`, onOpenFile)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((row, r) => (
                <tr key={r}>
                  {block.header.map((_, c) => (
                    <td key={c} dir="auto" style={{ ...styles.cell, textAlign: block.align[c] }}>
                      {renderInline(row[c] ?? "", `${key}-${r}-${c}`, onOpenFile)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    case "quote":
      return (
        <blockquote key={key} dir="auto" style={styles.quote}>
          {renderInline(block.text, key, onOpenFile)}
        </blockquote>
      );
    case "hr":
      return <hr key={key} style={styles.hr} />;
    default:
      return (
        <p key={key} dir="auto" style={styles.paragraph}>
          {renderInline(block.text, key, onOpenFile)}
        </p>
      );
  }
}

export function MarkdownRenderer({ text, isStreaming = false, onOpenFile, className }: MarkdownRendererProps) {
  const blocks = parseMarkdownBlocks(text);
  return (
    <div className={className} data-testid="markdown" data-streaming={isStreaming ? "true" : undefined} style={styles.root}>
      {blocks.map((block, i) => renderBlock(block, i, onOpenFile))}
      {isStreaming ? (
        <span data-testid="streaming-indicator" role="status" aria-label="Assistant is responding" style={styles.cursor}>
          <span aria-hidden="true" style={styles.cursorDot} />
          live
        </span>
      ) : null}
    </div>
  );
}

const mono = "var(--oc-font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace)";

const styles = {
  root: { lineHeight: 1.6, overflowWrap: "anywhere", minWidth: 0 },
  bidiIsolate: { unicodeBidi: "isolate" },
  paragraph: { margin: "0 0 0.7em" },
  heading: { margin: "0.9em 0 0.4em", lineHeight: 1.3, fontWeight: 600 },
  list: { margin: "0 0 0.7em", paddingInlineStart: "1.5em" },
  quote: {
    margin: "0 0 0.7em",
    paddingInlineStart: "0.9em",
    borderInlineStart: "3px solid var(--oc-border, #3a3f4b)",
    color: "var(--oc-text-muted, #9aa3b2)",
  },
  hr: { border: 0, borderTop: "1px solid var(--oc-border, #3a3f4b)", margin: "1em 0" },
  inlineCode: {
    fontFamily: mono,
    fontSize: "0.9em",
    padding: "0.1em 0.35em",
    borderRadius: 4,
    background: "var(--oc-code-bg, rgba(127,127,127,0.18))",
    unicodeBidi: "isolate",
  },
  fileLink: {
    all: "unset",
    cursor: "pointer",
    color: "var(--oc-accent, #6ea8fe)",
    textDecoration: "underline dotted",
  },
  link: { color: "var(--oc-accent, #6ea8fe)" },
  codeWrap: {
    margin: "0.4em 0 0.8em",
    border: "1px solid var(--oc-border, #3a3f4b)",
    borderRadius: 8,
    overflow: "hidden",
    background: "var(--oc-code-block-bg, #11141a)",
    textAlign: "left",
    unicodeBidi: "isolate",
  },
  codeHeader: {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    padding: "0.3em 0.7em",
    fontSize: "0.8em",
    background: "var(--oc-code-header-bg, rgba(127,127,127,0.12))",
    color: "var(--oc-text-muted, #9aa3b2)",
  },
  codeLang: { fontFamily: mono, textTransform: "lowercase" },
  copyButton: {
    cursor: "pointer",
    font: "inherit",
    color: "inherit",
    background: "transparent",
    border: "1px solid var(--oc-border, #3a3f4b)",
    borderRadius: 4,
    padding: "0.1em 0.6em",
  },
  pre: { margin: 0, padding: "0.8em", overflowX: "auto", fontFamily: mono, fontSize: "0.88em", lineHeight: 1.5 },
  tableWrap: { overflowX: "auto", margin: "0 0 0.8em" },
  table: { borderCollapse: "collapse", minWidth: "50%" },
  cell: { border: "1px solid var(--oc-border, #3a3f4b)", padding: "0.35em 0.7em", verticalAlign: "top" },
  th: { background: "var(--oc-code-header-bg, rgba(127,127,127,0.12))", fontWeight: 600 },
  cursor: {
    display: "inline-flex",
    alignItems: "center",
    gap: 5,
    marginInlineStart: 6,
    padding: "1px 8px",
    borderRadius: 999,
    fontSize: "0.72em",
    verticalAlign: "middle",
    color: "var(--oc-accent, #6ea8fe)",
    background: "var(--oc-accent-soft, rgba(110,168,254,0.15))",
  },
  cursorDot: { width: 6, height: 6, borderRadius: "50%", background: "currentColor", animation: "oc-pulse 1s ease-in-out infinite" },
} satisfies Record<string, CSSProperties>;

export default MarkdownRenderer;
