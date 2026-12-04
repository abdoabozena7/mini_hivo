import { Copy } from "lucide-react";
import type { MouseEvent, ReactNode } from "react";
import { allowedExternalUrl, normalizeWorkspacePath, openAllowedExternal } from "../helpers/orchcodeUiHelpers";
import type { FileReference } from "../helpers/orchcodeUiHelpers";
import { isSafeRelativeFilePath } from "../hooks";

export function CopyMessageButton({ text }: { text: string }) {
  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // Ignore copy failures in passive message actions.
    }
  }

  return (
    <button className="thread-copy-button" onClick={() => void handleCopy()} title="Copy message">
      <Copy size={14} />
    </button>
  );
}

export type MarkdownBlock =
  | { type: "code"; language: string; content: string }
  | { type: "text"; lines: string[] };

export function MessageMarkdown({
  text,
  workspacePath,
  onOpenFileReference
}: {
  text: string;
  workspacePath: string;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
}) {
  const blocks = parseMarkdownBlocks(text);
  return (
    <div className="thread-entry-body markdown-message">
      {blocks.map((block, index) =>
        block.type === "code"
          ? (
            <div className="message-code-block" key={`code-${index}`}>
              {block.language ? <div className="message-code-language">{block.language}</div> : null}
              <pre><code>{block.content}</code></pre>
            </div>
          )
          : <MarkdownTextBlock block={block} key={`text-${index}`} workspacePath={workspacePath} onOpenFileReference={onOpenFileReference} />
      )}
    </div>
  );
}

const HEADING = /^(#{1,4})[ \t]+(\S.*)$/;
const LIST_ITEM = /^\s*[-*]\s+/;

function isTableRow(line: string | undefined): line is string {
  return line?.trimStart().startsWith("|") ?? false;
}

function splitTableRow(row: string): string[] {
  const line = row.trim();
  const cells: string[] = [];
  let cell = "";
  let escaped = false;
  for (const char of line.slice(1)) {
    if (char === "|") {
      if (escaped) cell = cell.slice(0, -1) + char;
      else {
        cells.push(cell.trim());
        cell = "";
      }
    } else cell += char;
    escaped = char === "\\" && !escaped;
  }
  if (cell || !cells.length) cells.push(cell.trim());
  return cells;
}

function startsTable(lines: readonly string[], index: number): boolean {
  const separator = lines[index + 1];
  return isTableRow(lines[index]) && isTableRow(separator) &&
    splitTableRow(separator).every((cell) => /^:?-{3,}:?$/.test(cell));
}

export function MarkdownTextBlock({
  block,
  workspacePath,
  onOpenFileReference
}: {
  block: Extract<MarkdownBlock, { type: "text" }>;
  workspacePath: string;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
}) {
  const nodes: ReactNode[] = [];
  let index = 0;
  while (index < block.lines.length) {
    const line = block.lines[index] ?? "";
    if (!line.trim()) {
      index += 1;
      continue;
    }
    if (startsTable(block.lines, index)) {
      const start = index;
      index += 2;
      while (isTableRow(block.lines[index])) index += 1;
      nodes.push(renderMarkdownTable(block.lines.slice(start, index), nodes.length, workspacePath, onOpenFileReference));
      continue;
    }
    const heading = line.match(HEADING);
    if (heading) {
      const level = heading[1]!.length;
      const content = renderInlineMarkdown(heading[2]!, workspacePath, onOpenFileReference);
      nodes.push(level <= 2 ? <h3 key={nodes.length}>{content}</h3> : <h4 key={nodes.length}>{content}</h4>);
      index += 1;
      continue;
    }
    if (LIST_ITEM.test(line)) {
      const items: string[] = [];
      while (index < block.lines.length && LIST_ITEM.test(block.lines[index] ?? "")) {
        items.push((block.lines[index] ?? "").replace(LIST_ITEM, ""));
        index += 1;
      }
      nodes.push(
        <ul key={nodes.length}>
          {items.map((item, itemIndex) => <li key={`${itemIndex}-${item}`}>{renderInlineMarkdown(item, workspacePath, onOpenFileReference)}</li>)}
        </ul>
      );
      continue;
    }
    const paragraph = [line];
    index += 1;
    while (index < block.lines.length) {
      const next = block.lines[index] ?? "";
      if (!next.trim() || HEADING.test(next) || LIST_ITEM.test(next) || startsTable(block.lines, index)) break;
      paragraph.push(next);
      index += 1;
    }
    nodes.push(<p key={nodes.length}>{renderInlineMarkdown(paragraph.join(" "), workspacePath, onOpenFileReference)}</p>);
  }
  return <>{nodes}</>;
}

export function parseMarkdownBlocks(text: string): MarkdownBlock[] {
  const lines = text.split(/\r?\n/);
  const blocks: MarkdownBlock[] = [];
  let textLines: string[] = [];
  let codeLanguage = "";
  let fenceLength = 0;
  let codeLines: string[] | null = null;
  const flushText = () => {
    if (textLines.length) {
      blocks.push({ type: "text", lines: textLines });
      textLines = [];
    }
  };
  for (const line of lines) {
    const fence = /^ {0,3}`{3,}/.exec(line)?.[0];
    const info = fence ? line.slice(fence.length).trim() : "";
    if (codeLines) {
      if (fence && !info && fence.trimStart().length >= fenceLength) {
        blocks.push({ type: "code", language: codeLanguage, content: codeLines.join("\n") });
        codeLines = null;
      } else codeLines.push(line);
    } else if (fence && /^[\w+#.-]*$/.test(info)) {
      flushText();
      fenceLength = fence.trimStart().length;
      codeLanguage = info;
      codeLines = [];
    } else textLines.push(line);
  }
  if (codeLines) blocks.push({ type: "code", language: codeLanguage, content: codeLines.join("\n") });
  flushText();
  return blocks;
}

export function renderInlineMarkdown(
  text: string,
  workspacePath: string,
  onOpenFileReference: (reference: FileReference) => void | Promise<void>
): ReactNode[] {
  const nodes: ReactNode[] = [];
  const pattern = /(\[([^\]]+)\]\(([^)]+)\)|`([^`]+)`|\[((?:[A-Za-z]:)?[^:[\]\n]+\.[A-Za-z0-9]+):(\d+)(?:-(\d+))?\]|\*\*([^*\n]+)\*\*|((?:(?:[A-Za-z]:)?[\\/])?(?:(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+|[A-Za-z0-9_.-]+\.(?:tsx?|jsx?|mjs|cjs|json|md|css|scss|html|py|rs|go|java|cs|cpp|c|h|sql|yaml|yml|toml|sh|ps1)))(?::(\d+)(?:-(\d+))?)?)/g;
  let cursor = 0;
  for (const match of text.matchAll(pattern)) {
    if (match.index === undefined) continue;
    if (match.index > cursor) nodes.push(text.slice(cursor, match.index));
    if (match[4]) {
      const inlineFileRef = parseWorkspaceFileHref(match[4], workspacePath);
      nodes.push(
        inlineFileRef
          ? (
            <code key={`code-file-ref-${match.index}`}>
              <MarkdownLink
                href={`hivo-file:${encodeURIComponent(inlineFileRef.path)}:${inlineFileRef.line}${inlineFileRef.lineEnd ? `-${inlineFileRef.lineEnd}` : ""}`}
                label={match[4]}
                workspacePath={workspacePath}
                onOpenFileReference={onOpenFileReference}
              />
            </code>
          )
          : <code key={`code-${match.index}`}>{match[4]}</code>
      );
    } else if (match[5] && match[6]) {
      const reference = {
        path: match[5].trim(),
        line: Number.parseInt(match[6], 10),
        lineEnd: match[7] ? Number.parseInt(match[7], 10) : undefined
      };
      nodes.push(
        <MarkdownLink
          href={`hivo-file:${encodeURIComponent(reference.path)}:${reference.line}${reference.lineEnd ? `-${reference.lineEnd}` : ""}`}
          label={`${reference.path}:${reference.line}${reference.lineEnd ? `-${reference.lineEnd}` : ""}`}
          workspacePath={workspacePath}
          onOpenFileReference={onOpenFileReference}
          key={`file-ref-${match.index}`}
        />
      );
    } else if (match[8]) {
      nodes.push(<strong key={`strong-${match.index}`}>{match[8]}</strong>);
    } else if (match[9]) {
      const label = `${match[9]}${match[10] ? `:${match[10]}${match[11] ? `-${match[11]}` : ""}` : ""}`;
      nodes.push(<MarkdownLink key={`plain-file-ref-${match.index}`} href={label} label={label}
        workspacePath={workspacePath} onOpenFileReference={onOpenFileReference} />);
    } else {
      const label = match[2] ?? "";
      const href = match[3] ?? "";
      nodes.push(<MarkdownLink href={href} label={label} workspacePath={workspacePath} onOpenFileReference={onOpenFileReference} key={`link-${match.index}`} />);
    }
    cursor = match.index + match[0].length;
  }
  if (cursor < text.length) nodes.push(text.slice(cursor));
  return nodes;
}

export function MarkdownLink({
  href,
  label,
  workspacePath,
  onOpenFileReference
}: {
  href: string;
  label: string;
  workspacePath: string;
  onOpenFileReference: (reference: FileReference) => void | Promise<void>;
}) {
  const externalUrl = allowedExternalUrl(href);
  const fileRef = externalUrl ? null : parseFileRef(href) ?? parseWorkspaceFileHref(href, workspacePath);
  if (!fileRef && !externalUrl) return <span>{label}</span>;
  function handleClick(event: MouseEvent) {
    event.preventDefault();
    if (fileRef) void onOpenFileReference(fileRef);
    else if (externalUrl) void openAllowedExternal(externalUrl).catch(() => {});
  }
  return (
    <a href={externalUrl ?? "#file-reference"} onClick={handleClick} rel="noopener noreferrer" referrerPolicy="no-referrer"
      className={fileRef ? "message-file-ref" : undefined}>{label}</a>
  );
}

export function renderMarkdownTable(
  lines: string[],
  key: number,
  workspacePath: string,
  onOpenFileReference: (reference: FileReference) => void | Promise<void>
) {
  const header = lines[0] ? splitTableRow(lines[0]) : [];
  const body = lines.slice(2).map(splitTableRow);
  return (
    <div className="message-table-wrap" key={`table-${key}`}>
      <table>
        {header.length ? <thead><tr>{header.map((cell, index) => <th key={`${index}-${cell}`}>{renderInlineMarkdown(cell, workspacePath, onOpenFileReference)}</th>)}</tr></thead> : null}
        <tbody>
          {body.map((row, rowIndex) => (
            <tr key={`${rowIndex}-${row.join("|")}`}>
              {header.map((_, cellIndex) => <td key={cellIndex}>{renderInlineMarkdown(row[cellIndex] ?? "", workspacePath, onOpenFileReference)}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function parseFileRef(href: string) {
  const scheme = href.startsWith("hivo-file:")
    ? "hivo-file:"
    : href.startsWith("orchcode-file:")
      ? "orchcode-file:"
      : "";
  if (!scheme) return null;
  const rest = href.slice(scheme.length);
  const separator = rest.lastIndexOf(":");
  if (separator <= 0) return null;
  const pathPart = rest.slice(0, separator);
  const linePart = rest.slice(separator + 1);
  const [lineValue, lineEndValue] = linePart.split("-");
  const line = Number.parseInt(lineValue ?? "", 10);
  const lineEnd = lineEndValue ? Number.parseInt(lineEndValue, 10) : undefined;
  if (!Number.isFinite(line)) return null;
  try {
    const path = decodeURIComponent(pathPart).replaceAll("\\", "/");
    return isSafeRelativeFilePath(path) ? { path, line, lineEnd: Number.isFinite(lineEnd) ? lineEnd : undefined } : null;
  } catch {
    return null;
  }
}

export function parseWorkspaceFileHref(href: string, workspacePath: string): FileReference | null {
  if (/^(?:https?|mailto|tel):/i.test(href)) return null;
  let decoded: string;
  try {
    decoded = decodeURIComponent(href);
  } catch {
    decoded = href;
  }
  const match = decoded.trim().match(/^(.+?)(?::(\d+)(?:-(\d+))?|#L(\d+)(?:-L?(\d+))?)?$/);
  if (!match) return null;
  let path = (match[1] ?? "").replaceAll("\\", "/").replace(/^\.\//, "");
  const normalizedWorkspace = normalizeWorkspacePath(workspacePath).replaceAll("\\", "/").replace(/\/+$/, "");
  const windowsPath = /^[A-Za-z]:\//.test(normalizedWorkspace);
  const pathUnderRoot = windowsPath ? path.toLowerCase().startsWith(`${normalizedWorkspace.toLowerCase()}/`) : path.startsWith(`${normalizedWorkspace}/`);
  if (normalizedWorkspace && pathUnderRoot) {
    path = path.slice(normalizedWorkspace.length + 1);
  }
  if (!isSafeRelativeFilePath(path) || !looksLikeFilePath(path)) return null;
  const line = Number.parseInt(match[2] ?? match[4] ?? "1", 10);
  const lineEndValue = match[3] ?? match[5];
  const lineEnd = lineEndValue ? Number.parseInt(lineEndValue, 10) : undefined;
  return { path, line, lineEnd };
}

export function looksLikeFilePath(targetPath: string) {
  return /(?:^|\/)[A-Za-z0-9_.-]+\.[A-Za-z0-9]+$/.test(targetPath);
}
