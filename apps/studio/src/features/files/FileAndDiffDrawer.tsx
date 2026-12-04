import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactElement } from "react";
import type {
  DiffFileState,
  FileDiffRecord,
  VerificationCheckRecord,
  VerificationStatus,
} from "../../protocol/types";

export type FileDrawerTab = "files" | "diff";

export interface CheckpointSummary {
  checkpoint_id: string;
  label: string;
  created_at: string;
  /** Files the checkpoint restores, when the runtime reports them. */
  paths?: readonly string[];
  /** Paths the user edited outside Studio since this checkpoint was taken. */
  user_modified_paths?: readonly string[];
}

function formatTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "time unknown" : date.toLocaleString();
}

export interface FileContentState {
  path: string;
  content: string | null;
  loading?: boolean;
  error?: string | null;
  truncated?: boolean;
}

export interface FileAndDiffDrawerProps {
  open: boolean;
  tab: FileDrawerTab;
  onTabChange: (tab: FileDrawerTab) => void;
  onClose: () => void;
  workspaceId: string | null;
  files: readonly string[];
  selectedPath: string | null;
  /** Called when a file is selected so the owner can load its content. */
  onSelectPath: (path: string) => void;
  fileContent: FileContentState | null;
  /** Builds the preview URL synchronously; defaults to `/api/workspaces/:wid/preview/<path>`. */
  buildPreviewUrl?: (workspaceId: string, path: string) => string;
  /** Resolves a (for example tokenized) preview URL from the runtime; takes precedence over `buildPreviewUrl`. */
  resolvePreviewUrl?: (workspaceId: string, path: string) => Promise<string>;
  /** Optional external opener (e.g. Tauri shell); falls back to window.open. */
  onOpenExternal?: (url: string) => void;
  diffs: readonly FileDiffRecord[];
  verificationStatus?: VerificationStatus;
  checks: readonly VerificationCheckRecord[];
  checkpoints: readonly CheckpointSummary[];
  onRollback: (checkpointId: string) => void;
  /** A checkpoint already chosen elsewhere (/rollback); opens its confirmation directly. */
  pendingRollbackId?: string | null;
}

const DIFF_STATE_LABEL: Record<DiffFileState, string> = {
  proposed: "proposed",
  written: "written",
  verified: "verified",
  user_modified: "user_modified",
  conflict: "conflict",
};

const DIFF_STATE_HINT: Record<DiffFileState, string> = {
  proposed: "Not written to disk yet",
  written: "Written, not yet verified",
  verified: "Written and behaviorally verified",
  user_modified: "You edited this file; Mini Hivo will not overwrite it silently",
  conflict: "Disk content differs from what the run expected",
};

const CHECK_LABEL: Record<VerificationStatus, string> = {
  not_run: "Not run",
  running: "Running",
  verified_passed: "Passed",
  already_verified: "Already verified",
  verified_failed: "Failed",
  verification_unavailable: "Could not run (verification_unavailable)",
};

const CHECK_TONE: Record<VerificationStatus, string> = {
  not_run: "neutral",
  running: "info",
  verified_passed: "good",
  already_verified: "good",
  verified_failed: "bad",
  verification_unavailable: "warn",
};

const PREVIEWABLE = /\.(html?|svg)$/i;

function normalizePath(path: string): string {
  return path.replace(/\\/g, "/").replace(/^\.?\//, "");
}

function isSafeRelativePath(path: string): boolean {
  const parts = normalizePath(path).split("/");
  return parts.every((part) => part !== ".." && part !== "");
}

export function defaultPreviewUrl(workspaceId: string, path: string): string {
  const encoded = normalizePath(path).split("/").map(encodeURIComponent).join("/");
  return `/api/workspaces/${encodeURIComponent(workspaceId)}/preview/${encoded}`;
}

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);

/** Previews may only load from app-owned `blob:` documents, same-app relative URLs, or the loopback runtime. */
export function isAllowedPreviewUrl(url: string): boolean {
  if (/^blob:/i.test(url)) return /^blob:[^\s@]+$/i.test(url);
  try {
    const parsed = new URL(url, "http://preview.invalid/");
    if (parsed.username || parsed.password) return false;
    if (parsed.origin === "http://preview.invalid") return !/^[a-z][a-z0-9+.-]*:/i.test(url) && !url.startsWith("//");
    return parsed.protocol === "http:" && LOOPBACK_HOSTS.has(parsed.hostname);
  } catch {
    return false;
  }
}

interface TreeNode {
  name: string;
  path: string;
  children: Map<string, TreeNode>;
  isFile: boolean;
}

function buildTree(files: readonly string[]): TreeNode {
  const root: TreeNode = { name: "", path: "", children: new Map(), isFile: false };
  for (const raw of files) {
    const parts = normalizePath(raw).split("/").filter(Boolean);
    let node = root;
    parts.forEach((part, index) => {
      const path = parts.slice(0, index + 1).join("/");
      let child = node.children.get(part);
      if (!child) {
        child = { name: part, path, children: new Map(), isFile: false };
        node.children.set(part, child);
      }
      if (index === parts.length - 1) child.isFile = true;
      node = child;
    });
  }
  return root;
}

function sortedChildren(node: TreeNode): TreeNode[] {
  return [...node.children.values()].sort((a, b) => {
    const aDir = a.children.size > 0 && !a.isFile;
    const bDir = b.children.size > 0 && !b.isFile;
    if (aDir !== bDir) return aDir ? -1 : 1;
    return a.name.localeCompare(b.name);
  });
}

interface TreeProps {
  node: TreeNode;
  depth: number;
  expanded: ReadonlySet<string>;
  toggle: (path: string) => void;
  selectedPath: string | null;
  onSelect: (path: string) => void;
}

function TreeList({ node, depth, expanded, toggle, selectedPath, onSelect }: TreeProps): ReactElement {
  return (
    <ul className="fdd-tree" role={depth === 0 ? "tree" : "group"} aria-label={depth === 0 ? "Workspace files" : undefined}>
      {sortedChildren(node).map((child) => {
        const isDir = child.children.size > 0;
        const isOpen = expanded.has(child.path);
        return (
          <li key={child.path} role="treeitem" aria-expanded={isDir ? isOpen : undefined} aria-selected={child.path === selectedPath}>
            <button
              type="button"
              className={`fdd-tree-row${child.path === selectedPath ? " is-selected" : ""}`}
              style={{ paddingInlineStart: `${depth * 14 + 8}px` }}
              onClick={() => (isDir ? toggle(child.path) : onSelect(child.path))}
              title={child.path}
            >
              <span aria-hidden="true" className="fdd-tree-icon">{isDir ? (isOpen ? "▾" : "▸") : "·"}</span>
              <span dir="auto" className="fdd-tree-name">{child.name}</span>
            </button>
            {isDir && isOpen ? (
              <TreeList node={child} depth={depth + 1} expanded={expanded} toggle={toggle} selectedPath={selectedPath} onSelect={onSelect} />
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}

function ancestorsOf(path: string): string[] {
  const parts = normalizePath(path).split("/");
  return parts.slice(0, -1).map((_, i) => parts.slice(0, i + 1).join("/"));
}

function FilePane(props: FileAndDiffDrawerProps): ReactElement {
  const { files, selectedPath, onSelectPath, fileContent, workspaceId, buildPreviewUrl, resolvePreviewUrl, onOpenExternal } = props;
  const tree = useMemo(() => buildTree(files), [files]);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set());
  const [previewPath, setPreviewPath] = useState<string | null>(null);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const previewScope = useRef({ sequence: 0 });

  useEffect(() => {
    if (selectedPath) setExpanded((prev) => new Set([...prev, ...ancestorsOf(selectedPath)]));
  }, [selectedPath]);

  useLayoutEffect(() => {
    setPreviewPath(null);
    setPreviewUrl(null);
    setPreviewError(null);
    return () => { previewScope.current = { sequence: 0 }; };
  }, [workspaceId, selectedPath]);

  const toggle = (path: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });

  const selectedIsPreviewable = selectedPath !== null && PREVIEWABLE.test(selectedPath) && isSafeRelativePath(selectedPath);
  const makeUrl = buildPreviewUrl ?? defaultPreviewUrl;

  const resolveUrl = async (path: string): Promise<string> => {
    if (!workspaceId) throw new Error("No workspace selected.");
    const url = resolvePreviewUrl ? await resolvePreviewUrl(workspaceId, path) : makeUrl(workspaceId, path);
    if (!isAllowedPreviewUrl(url)) throw new Error("The preview address is not a local preview.");
    return url;
  };

  const openPreview = async (path: string) => {
    const scope = previewScope.current;
    const sequence = ++scope.sequence;
    const isCurrent = () => previewScope.current === scope && scope.sequence === sequence;
    setPreviewPath(path);
    setPreviewUrl(null);
    setPreviewError(null);
    try {
      const url = await resolveUrl(path);
      if (isCurrent()) setPreviewUrl(url);
    } catch (err) {
      if (isCurrent()) setPreviewError(err instanceof Error ? err.message : String(err));
    }
  };

  const closePreview = () => {
    previewScope.current.sequence += 1;
    setPreviewPath(null);
    setPreviewUrl(null);
    setPreviewError(null);
  };

  const openExternal = async (path: string) => {
    const scope = previewScope.current;
    try {
      const url = await resolveUrl(path);
      if (previewScope.current !== scope) return;
      if (onOpenExternal && !url.startsWith("blob:")) onOpenExternal(url);
      else window.open(url, "_blank", "noopener,noreferrer");
    } catch (err) {
      if (previewScope.current === scope) setPreviewError(err instanceof Error ? err.message : String(err));
    }
  };

  return (
    <div className="fdd-files">
      <div className="fdd-tree-pane">
        {files.length === 0 ? (
          <p className="fdd-empty">{workspaceId ? "This workspace has no files yet." : "Select a workspace to browse its files."}</p>
        ) : (
          <TreeList node={tree} depth={0} expanded={expanded} toggle={toggle} selectedPath={selectedPath} onSelect={onSelectPath} />
        )}
      </div>
      <div className="fdd-viewer-pane">
        {!selectedPath ? (
          <p className="fdd-empty">Choose a file to inspect its content.</p>
        ) : (
          <>
            <div className="fdd-viewer-head">
              <code dir="ltr" className="fdd-path">{selectedPath}</code>
              {selectedIsPreviewable && workspaceId ? (
                <span className="fdd-actions">
                  <button type="button" className="fdd-btn" onClick={() => (previewPath === selectedPath ? closePreview() : void openPreview(selectedPath))}>
                    {previewPath === selectedPath ? "Close Preview" : "Open Preview"}
                  </button>
                  <button type="button" className="fdd-btn" onClick={() => void openExternal(selectedPath)}>
                    Open externally
                  </button>
                </span>
              ) : null}
            </div>
            {previewError ? <p className="fdd-error" role="alert">Preview unavailable: {previewError}</p> : null}
            {previewPath === selectedPath && !previewUrl && !previewError ? (
              <p className="fdd-empty" role="status">Starting preview…</p>
            ) : previewUrl && previewPath === selectedPath ? (
              <iframe
                key={previewUrl}
                className="fdd-preview"
                title={`Preview of ${previewPath}`}
                src={previewUrl}
                sandbox=""
                referrerPolicy="no-referrer"
              />
            ) : fileContent && fileContent.path === selectedPath ? (
              fileContent.loading ? (
                <p className="fdd-empty" role="status">Loading…</p>
              ) : fileContent.error ? (
                <p className="fdd-error" role="alert">{fileContent.error}</p>
              ) : (
                <>
                  <pre className="fdd-code" dir="auto" tabIndex={0}>{fileContent.content ?? ""}</pre>
                  {fileContent.truncated ? <p className="fdd-note">Content truncated for display.</p> : null}
                </>
              )
            ) : (
              <p className="fdd-empty" role="status">Loading…</p>
            )}
          </>
        )}
      </div>
    </div>
  );
}

type DiffLineKind = "add" | "del" | "hunk" | "meta" | "ctx";

export function classifyDiffLine(line: string): DiffLineKind {
  if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff ") || line.startsWith("index ")) return "meta";
  if (line.startsWith("@@")) return "hunk";
  if (line.startsWith("+")) return "add";
  if (line.startsWith("-")) return "del";
  return "ctx";
}

function UnifiedDiff({ text }: { text: string }): ReactElement {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
  return (
    <pre className="fdd-diff" dir="ltr" tabIndex={0} aria-label="Unified diff">
      {lines.map((line, index) => {
        const kind = classifyDiffLine(line);
        const sign = kind === "add" ? "added" : kind === "del" ? "removed" : undefined;
        return (
          <span key={index} className={`fdd-line fdd-line-${kind}`}>
            {sign ? <span className="fdd-sr">{sign}: </span> : null}
            {line === "" ? " " : line}
            {"\n"}
          </span>
        );
      })}
    </pre>
  );
}

function StateBadge({ state }: { state: DiffFileState }): ReactElement {
  return (
    <span className={`fdd-badge fdd-state-${state}`} title={DIFF_STATE_HINT[state]}>
      {DIFF_STATE_LABEL[state]}
    </span>
  );
}

function VerificationStrip({ checks, status }: { checks: readonly VerificationCheckRecord[]; status?: VerificationStatus }): ReactElement {
  const unavailable = checks.filter((c) => c.status === "verification_unavailable");
  const failed = checks.filter((c) => c.status === "verified_failed");
  return (
    <section className="fdd-verify" aria-label="Verification results">
      <h3 className="fdd-h3">Verification results</h3>
      {status ? (
        <p className={`fdd-overall fdd-tone-${CHECK_TONE[status]}`}>
          Overall: {CHECK_LABEL[status]}
          {status === "verification_unavailable" ? " — this work is NOT verified." : ""}
        </p>
      ) : null}
      {checks.length === 0 ? (
        <p className="fdd-empty">No behavioral checks have been recorded for this run.</p>
      ) : (
        <ul className="fdd-checks">
          {checks.map((check) => (
            <li key={check.check_id} className={`fdd-check fdd-tone-${CHECK_TONE[check.status]}`}>
              <span className="fdd-badge">{CHECK_LABEL[check.status]}</span>
              <span className="fdd-check-name" dir="auto">{check.name}</span>
              <span className="fdd-check-kind">{check.kind}</span>
              {check.summary ? <span className="fdd-check-summary" dir="auto">{check.summary}</span> : null}
            </li>
          ))}
        </ul>
      )}
      {unavailable.length > 0 ? (
        <p className="fdd-note" role="note">
          {unavailable.length} check{unavailable.length === 1 ? "" : "s"} could not run (for example Docker or the
          Chromium verifier is offline). These are reported as unverified, not as passed. Run /doctor to diagnose.
        </p>
      ) : null}
      {failed.length > 0 ? <p className="fdd-error" role="alert">{failed.length} check{failed.length === 1 ? "" : "s"} failed.</p> : null}
    </section>
  );
}

function RollbackPicker(props: {
  checkpoints: readonly CheckpointSummary[];
  diffs: readonly FileDiffRecord[];
  onRollback: (checkpointId: string) => void;
  pendingId?: string | null;
}): ReactElement {
  const { checkpoints, diffs, onRollback, pendingId } = props;
  const [selected, setSelected] = useState<string>("");
  const [acknowledged, setAcknowledged] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const handledPending = useRef<string | null>(null);

  useEffect(() => {
    if (!pendingId) {
      handledPending.current = null;
      return;
    }
    if (handledPending.current !== pendingId && checkpoints.some((c) => c.checkpoint_id === pendingId)) {
      handledPending.current = pendingId;
      setSelected(pendingId);
      setConfirming(true);
      setAcknowledged(false);
    }
  }, [pendingId, checkpoints]);

  useEffect(() => {
    if (!checkpoints.some((c) => c.checkpoint_id === selected)) {
      setSelected(checkpoints.length > 0 ? checkpoints[checkpoints.length - 1].checkpoint_id : "");
    }
  }, [checkpoints, selected]);

  const changeSelection = (id: string) => {
    setSelected(id);
    setConfirming(false);
    setAcknowledged(false);
  };

  const checkpoint = checkpoints.find((c) => c.checkpoint_id === selected);
  const userEdited = useMemo(() => {
    const paths = new Set<string>(checkpoint?.user_modified_paths ?? []);
    for (const diff of diffs) if (diff.state === "user_modified" || diff.state === "conflict") paths.add(diff.path);
    return [...paths].sort();
  }, [checkpoint, diffs]);

  if (checkpoints.length === 0) {
    return (
      <section className="fdd-rollback" aria-label="Checkpoint rollback">
        <h3 className="fdd-h3">Checkpoint rollback</h3>
        <p className="fdd-empty">No checkpoint is available.</p>
      </section>
    );
  }

  const canConfirm = userEdited.length === 0 || acknowledged;

  return (
    <section className="fdd-rollback" aria-label="Checkpoint rollback">
      <h3 className="fdd-h3">Checkpoint rollback</h3>
      <label className="fdd-field">
        <span>Checkpoint</span>
        <select value={selected} onChange={(event) => changeSelection(event.target.value)}>
          {checkpoints.map((c) => (
            <option key={c.checkpoint_id} value={c.checkpoint_id}>
              {c.label} — {formatTime(c.created_at)}
            </option>
          ))}
        </select>
      </label>
      {userEdited.length > 0 ? (
        <div className="fdd-warning" role="alert">
          <strong>User-edit protection.</strong> These files were changed outside Mini Hivo and are protected. Restoring may be
          refused or require your explicit choice for each:
          <ul>
            {userEdited.map((path) => (
              <li key={path}><code dir="ltr">{path}</code></li>
            ))}
          </ul>
        </div>
      ) : null}
      {!confirming ? (
        <button type="button" className="fdd-btn" disabled={!checkpoint} onClick={() => setConfirming(true)}>
          Review rollback…
        </button>
      ) : (
        <div className="fdd-confirm">
          <p>Restore workspace files to “{checkpoint?.label}”? Later changes from the agent will be undone.</p>
          {checkpoint?.paths && checkpoint.paths.length > 0 ? (
            <p className="fdd-note">Affects: {checkpoint.paths.slice(0, 8).join(", ")}{checkpoint.paths.length > 8 ? ` and ${checkpoint.paths.length - 8} more` : ""}</p>
          ) : null}
          {userEdited.length > 0 ? (
            <label className="fdd-check-row">
              <input type="checkbox" checked={acknowledged} onChange={(event) => setAcknowledged(event.target.checked)} />
              <span>I understand my external edits listed above may be affected.</span>
            </label>
          ) : null}
          <span className="fdd-actions">
            <button
              type="button"
              className="fdd-btn fdd-btn-danger"
              disabled={!checkpoint || !canConfirm}
              onClick={() => {
                if (checkpoint) onRollback(checkpoint.checkpoint_id);
                setConfirming(false);
                setAcknowledged(false);
              }}
            >
              Restore checkpoint
            </button>
            <button type="button" className="fdd-btn" onClick={() => setConfirming(false)}>Cancel</button>
          </span>
        </div>
      )}
    </section>
  );
}

function DiffPane(props: FileAndDiffDrawerProps): ReactElement {
  const { diffs, verificationStatus, checks, checkpoints, onRollback, pendingRollbackId } = props;
  const [openPaths, setOpenPaths] = useState<ReadonlySet<string>>(() => new Set());
  const alreadyVerified = verificationStatus === "already_verified";

  const toggle = (path: string) =>
    setOpenPaths((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });

  return (
    <div className="fdd-diffs">
      {alreadyVerified ? (
        <p className="fdd-banner" role="status">already_verified (0 changes) — the workspace already satisfied the request; nothing was modified.</p>
      ) : null}
      <VerificationStrip checks={checks} status={verificationStatus} />
      {diffs.length === 0 ? (
        <p className="fdd-empty">{alreadyVerified ? "No file changes." : "No file changes recorded yet."}</p>
      ) : (
        <ul className="fdd-diff-list">
          {diffs.map((diff) => {
            const isOpen = openPaths.has(diff.path);
            return (
              <li key={diff.path} className="fdd-diff-item">
                <button type="button" className="fdd-diff-head" aria-expanded={isOpen} onClick={() => toggle(diff.path)}>
                  <span aria-hidden="true">{isOpen ? "▾" : "▸"}</span>
                  <code dir="ltr" className="fdd-path">{diff.path}</code>
                  <span className="fdd-check-kind">{diff.change_type}</span>
                  <StateBadge state={diff.state} />
                </button>
                {diff.state === "user_modified" || diff.state === "conflict" ? (
                  <p className="fdd-warning" role="note">{DIFF_STATE_HINT[diff.state]}.</p>
                ) : null}
                {isOpen ? (
                  diff.unified_diff ? <UnifiedDiff text={diff.unified_diff} /> : <p className="fdd-empty">No textual diff available.</p>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
      <RollbackPicker checkpoints={checkpoints} diffs={diffs} onRollback={onRollback} pendingId={pendingRollbackId} />
    </div>
  );
}

const STYLES = `
.fdd-root{display:flex;flex-direction:column;block-size:min(46vh,30rem);min-block-size:12rem;inline-size:100%;box-sizing:border-box;background:var(--surface,Canvas);color:var(--text,CanvasText);border-block-start:1px solid var(--border,#8884);font-size:13px}
.fdd-head{display:flex;align-items:center;gap:8px;padding:8px 12px;border-block-end:1px solid var(--border,#8884)}
.fdd-tabs{display:flex;gap:4px;flex:1}
.fdd-tab{padding:4px 12px;border:1px solid transparent;border-radius:6px;background:none;color:inherit;cursor:pointer}
.fdd-tab[aria-selected=true]{border-color:var(--accent,#3b82f6);background:#3b82f622}
.fdd-body{flex:1;overflow:auto;min-height:0}
.fdd-btn{padding:4px 10px;border:1px solid var(--border,#8886);border-radius:6px;background:none;color:inherit;cursor:pointer}
.fdd-btn:hover:not(:disabled){background:#8882}
.fdd-btn:disabled{opacity:.5;cursor:not-allowed}
.fdd-btn-danger{border-color:#dc2626;color:#dc2626}
.fdd-btn:focus-visible,.fdd-tab:focus-visible,.fdd-tree-row:focus-visible,.fdd-diff-head:focus-visible{outline:2px solid var(--accent,#3b82f6);outline-offset:1px}
.fdd-files{display:grid;grid-template-columns:minmax(150px,35%) 1fr;height:100%}
.fdd-tree-pane{overflow:auto;border-inline-end:1px solid var(--border,#8884);padding:4px 0}
.fdd-tree{list-style:none;margin:0;padding:0}
.fdd-tree-row{display:flex;gap:6px;width:100%;align-items:center;padding-block:3px;border:0;background:none;color:inherit;text-align:start;cursor:pointer}
.fdd-tree-row:hover{background:#8882}
.fdd-tree-row.is-selected{background:#3b82f633}
.fdd-tree-icon{width:10px;opacity:.7}
.fdd-tree-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fdd-viewer-pane{display:flex;flex-direction:column;min-width:0;min-height:0;padding:8px;gap:8px}
.fdd-viewer-head{display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.fdd-path{overflow-wrap:anywhere}
.fdd-actions{display:inline-flex;gap:6px;flex-wrap:wrap}
.fdd-preview{flex:1;min-height:320px;width:100%;border:1px solid var(--border,#8886);background:#fff}
.fdd-code,.fdd-diff{margin:0;padding:8px;overflow:auto;background:#8881;border-radius:6px;font-size:12px;line-height:1.5;white-space:pre;tab-size:2}
.fdd-code{flex:1}
.fdd-line{display:block}
.fdd-line-add{background:#16a34a2e;color:#15803d}
.fdd-line-del{background:#dc26262e;color:#b91c1c}
.fdd-line-hunk{background:#3b82f622;color:#2563eb}
.fdd-line-meta{opacity:.7;font-weight:600}
@media (prefers-color-scheme:dark){.fdd-line-add{color:#4ade80}.fdd-line-del{color:#f87171}.fdd-line-hunk{color:#93c5fd}}
.fdd-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.fdd-diffs{padding:10px;display:flex;flex-direction:column;gap:12px}
.fdd-diff-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}
.fdd-diff-item{border:1px solid var(--border,#8884);border-radius:6px;overflow:hidden}
.fdd-diff-head{display:flex;gap:8px;align-items:center;width:100%;padding:6px 8px;border:0;background:#8881;color:inherit;text-align:start;cursor:pointer}
.fdd-diff-head .fdd-path{flex:1}
.fdd-badge{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11px;border:1px solid currentColor;white-space:nowrap}
.fdd-state-proposed{color:#2563eb}
.fdd-state-written{color:#b45309}
.fdd-state-verified{color:#15803d}
.fdd-state-user_modified{color:#7c3aed}
.fdd-state-conflict{color:#dc2626}
.fdd-banner{margin:0;padding:8px 10px;border-radius:6px;background:#16a34a22;border:1px solid #16a34a}
.fdd-warning{margin:6px 8px;padding:6px 10px;border-radius:6px;background:#f59e0b22;border:1px solid #f59e0b}
.fdd-warning ul{margin:4px 0 0;padding-inline-start:18px}
.fdd-error{color:#dc2626;margin:0}
.fdd-note,.fdd-empty{margin:4px 0;opacity:.8}
.fdd-h3{margin:0 0 6px;font-size:13px}
.fdd-checks{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:4px}
.fdd-check{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}
.fdd-check-kind{opacity:.65;font-size:11px}
.fdd-check-summary{opacity:.85}
.fdd-overall{margin:0 0 6px;font-weight:600}
.fdd-tone-good{color:#15803d}.fdd-tone-bad{color:#dc2626}.fdd-tone-warn{color:#b45309}.fdd-tone-info{color:#2563eb}.fdd-tone-neutral{color:inherit}
.fdd-rollback{border-block-start:1px solid var(--border,#8884);padding-block-start:10px}
.fdd-field{display:flex;flex-direction:column;gap:4px;margin-block-end:8px}
.fdd-field select{padding:4px;background:var(--surface,Canvas);color:inherit;border:1px solid var(--border,#8886);border-radius:6px}
.fdd-check-row{display:flex;gap:6px;align-items:flex-start;margin-block-end:8px}
`;

export function FileAndDiffDrawer(props: FileAndDiffDrawerProps): ReactElement | null {
  const { open, tab, onTabChange, onClose, diffs } = props;

  useEffect(() => {
    if (!open) return undefined;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const changed = diffs.length;
  return (
    <aside className="fdd-root" role="complementary" aria-label="Files and changes">
      <style>{STYLES}</style>
      <div className="fdd-head">
        <div className="fdd-tabs" role="tablist" aria-label="Files and changes">
          <button type="button" role="tab" id="fdd-tab-files" aria-selected={tab === "files"} aria-controls="fdd-panel" className="fdd-tab" onClick={() => onTabChange("files")}>
            Files
          </button>
          <button type="button" role="tab" id="fdd-tab-diff" aria-selected={tab === "diff"} aria-controls="fdd-panel" className="fdd-tab" onClick={() => onTabChange("diff")}>
            Changes{changed > 0 ? ` (${changed})` : ""}
          </button>
        </div>
        <button type="button" className="fdd-btn" onClick={onClose} aria-label="Close files and changes">✕</button>
      </div>
      <div className="fdd-body" id="fdd-panel" role="tabpanel" aria-labelledby={tab === "files" ? "fdd-tab-files" : "fdd-tab-diff"}>
        {tab === "files" ? <FilePane {...props} /> : <DiffPane {...props} />}
      </div>
    </aside>
  );
}

export default FileAndDiffDrawer;
