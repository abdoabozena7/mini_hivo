import { X } from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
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
  /** Changes whenever the runtime reports a write or restore affecting the workspace. */
  fileRevision?: string;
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

export function usePreviewDocument(workspaceId: string | null, path: string | null, revision: string | undefined,
  resolveUrl: (workspaceId: string, path: string) => Promise<string>) {
  const request = useMemo(() => workspaceId && path ? { workspaceId, path, revision, resolveUrl } : null,
    [workspaceId, path, revision, resolveUrl]);
  const [settled, setSettled] = useState<{ request: NonNullable<typeof request>; result: { url: string } | { error: string } } | null>(null);

  useEffect(() => {
    if (!request) return;
    let current = true;
    void (async () => {
      try {
        const url = await request.resolveUrl(request.workspaceId, request.path);
        if (!isAllowedPreviewUrl(url)) throw new Error("The preview address is not a local preview.");
        if (current) setSettled({ request, result: { url } });
      } catch (error) {
        if (current) setSettled({ request, result: { error: error instanceof Error ? error.message : String(error) } });
      }
    })();
    return () => { current = false; };
  }, [request]);

  return settled?.request === request ? settled.result : null;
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
  const { files, selectedPath, onSelectPath, fileContent, workspaceId, buildPreviewUrl, resolvePreviewUrl, onOpenExternal, fileRevision } = props;
  const tree = useMemo(() => buildTree(files), [files]);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set());
  const [previewPath, setPreviewPath] = useState<string | null>(null);
  const [externalError, setExternalError] = useState<string | null>(null);
  const previewScope = useRef(0);
  const selectedIsPreviewable = selectedPath !== null && PREVIEWABLE.test(selectedPath) && isSafeRelativePath(selectedPath);
  const previewOpen = selectedIsPreviewable && previewPath === selectedPath;
  const resolveUrl = useCallback(async (id: string, path: string) =>
    resolvePreviewUrl ? resolvePreviewUrl(id, path) : (buildPreviewUrl ?? defaultPreviewUrl)(id, path), [resolvePreviewUrl, buildPreviewUrl]);
  const preview = usePreviewDocument(workspaceId, previewOpen ? previewPath : null, fileRevision, resolveUrl);
  const previewUrl = preview && "url" in preview ? preview.url : null;
  const previewError = preview && "error" in preview ? preview.error : externalError;

  useEffect(() => {
    if (selectedPath) setExpanded((prev) => new Set([...prev, ...ancestorsOf(selectedPath)]));
  }, [selectedPath]);

  useLayoutEffect(() => {
    setPreviewPath(null);
    setExternalError(null);
    return () => { previewScope.current += 1; };
  }, [workspaceId, selectedPath]);

  const toggle = (path: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });

  const togglePreview = () => {
    setExternalError(null);
    setPreviewPath(previewOpen ? null : selectedPath);
  };

  const openExternal = async (path: string) => {
    if (!workspaceId) return;
    const scope = ++previewScope.current;
    setExternalError(null);
    try {
      const url = await resolveUrl(workspaceId, path);
      if (previewScope.current !== scope) return;
      if (!isAllowedPreviewUrl(url)) throw new Error("The preview address is not a local preview.");
      if (onOpenExternal && !url.startsWith("blob:")) onOpenExternal(url);
      else window.open(url, "_blank", "noopener,noreferrer");
    } catch (error) {
      if (previewScope.current === scope) setExternalError(error instanceof Error ? error.message : String(error));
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
                  <button type="button" className={`fdd-btn${previewOpen ? "" : " primary-button"}`} onClick={togglePreview}>
                    {previewOpen ? "Close Preview" : "Open Preview"}
                  </button>
                  <button type="button" className="fdd-btn" onClick={() => void openExternal(selectedPath)}>
                    Open externally
                  </button>
                </span>
              ) : null}
            </div>
            {previewError ? <p className="fdd-error" role="alert">Preview unavailable: {previewError}</p> : null}
            {previewOpen && !previewUrl && !previewError ? (
              <p className="fdd-empty" role="status">Starting preview…</p>
            ) : previewUrl && previewOpen ? (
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
        <select className="orch-input" value={selected} onChange={(event) => changeSelection(event.target.value)}>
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
              className="fdd-btn danger-button"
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
.fdd-root{display:flex;flex-direction:column;block-size:min(46vh,30rem);min-block-size:12rem;inline-size:100%;background:var(--bg-panel);color:var(--text);border:1px solid var(--line);border-radius:var(--radius-field);font:13px var(--font-primary);overflow:hidden}
.fdd-head{display:flex;align-items:center;gap:8px;padding:6px 10px;border-block-end:1px solid var(--line);background:var(--bg-soft)}
.fdd-tabs{display:flex;gap:4px;flex:1;flex-wrap:wrap}
.fdd-body{flex:1;overflow:auto;min-height:0;overscroll-behavior:contain}
.fdd-files{display:grid;grid-template-columns:minmax(0,35%) minmax(0,1fr);height:100%}
.fdd-tree-pane{overflow:auto;border-inline-end:1px solid var(--line);background:var(--bg-soft);padding:4px}
.fdd-tree{list-style:none;margin:0;padding:0}
.fdd-tree-row{display:flex;gap:6px;width:100%;align-items:center;padding-block:4px;border:1px solid transparent;text-align:start}
.fdd-tree-row:hover:not(:disabled){background:var(--bg-panel-2)}
.fdd-tree-row.is-selected{background:var(--primary-soft);border-color:var(--line-strong)}
.fdd-tree-icon{width:10px;color:var(--muted)}
.fdd-tree-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fdd-viewer-pane{display:flex;flex-direction:column;min-width:0;min-height:0;padding:8px;gap:8px}
.fdd-viewer-head{display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.fdd-path{overflow-wrap:anywhere;font-family:var(--font-mono)}
.fdd-actions{display:inline-flex;gap:6px;flex-wrap:wrap}
.fdd-preview{flex:1;min-height:240px;width:100%;border:1px solid var(--line);border-radius:var(--radius-field);background:var(--bg)}
.fdd-code,.fdd-diff{margin:0;padding:8px;overflow:auto;background:var(--bg);border-radius:var(--radius-field);font:12px/1.5 var(--font-mono);white-space:pre;tab-size:2}
.fdd-code{flex:1}
.fdd-line{display:block;min-inline-size:max-content}
.fdd-line-add{background:color-mix(in srgb,var(--success) 16%,transparent);color:var(--success-text)}
.fdd-line-del{background:color-mix(in srgb,var(--danger) 16%,transparent);color:var(--danger-text)}
.fdd-line-hunk{background:var(--primary-soft);color:var(--primary)}
.fdd-line-meta{color:var(--muted);font-weight:600}
.fdd-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.fdd-diffs{padding:10px;display:flex;flex-direction:column;gap:12px}
.fdd-diff-list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px}
.fdd-diff-item{border:1px solid var(--line);border-radius:var(--radius-field);overflow:hidden;background:var(--bg-soft)}
.fdd-diff-head{display:flex;gap:8px;align-items:center;width:100%;padding:6px 8px;text-align:start}
.fdd-diff-head:hover:not(:disabled){background:var(--bg-panel-2)}
.fdd-diff-head:focus-visible{outline-offset:-2px}
.fdd-diff-head .fdd-path{flex:1;min-width:0}
.fdd-badge{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11px;border:1px solid currentColor;white-space:nowrap}
.fdd-state-proposed,.fdd-tone-info{color:var(--primary)}
.fdd-state-written,.fdd-state-user_modified,.fdd-tone-warn{color:var(--warning-text)}
.fdd-state-verified,.fdd-tone-good{color:var(--success-text)}
.fdd-state-conflict,.fdd-tone-bad,.fdd-error{color:var(--danger-text)}
.fdd-banner{margin:0;padding:8px 10px;border-radius:var(--radius-field);background:color-mix(in srgb,var(--success) 12%,transparent);border:1px solid color-mix(in srgb,var(--success) 50%,transparent);color:var(--success-text)}
.fdd-warning{margin:6px 8px;padding:6px 10px;border-radius:var(--radius-field);background:color-mix(in srgb,var(--warning) 12%,transparent);border:1px solid color-mix(in srgb,var(--warning) 50%,transparent);color:var(--warning-text)}
.fdd-warning ul{margin:4px 0 0;padding-inline-start:18px}
.fdd-error{margin:0}
.fdd-note,.fdd-empty{margin:4px 0;color:var(--muted)}
.fdd-h3{margin:0 0 6px;font-size:13px}
.fdd-checks{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:4px}
.fdd-check{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}
.fdd-check-kind{color:var(--muted);font-size:11px}
.fdd-check-summary{color:var(--text)}
.fdd-overall{margin:0 0 6px;font-weight:600}
.fdd-rollback{border-block-start:1px solid var(--line);padding-block-start:10px}
.fdd-field{display:flex;flex-direction:column;gap:4px;margin-block-end:8px}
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
        <button type="button" className="frame-icon-button" onClick={onClose} aria-label="Close files and changes"><X size={16} aria-hidden="true" /></button>
      </div>
      <div className="fdd-body" id="fdd-panel" role="tabpanel" aria-labelledby={tab === "files" ? "fdd-tab-files" : "fdd-tab-diff"}>
        {tab === "files" ? <FilePane {...props} /> : <DiffPane {...props} />}
      </div>
    </aside>
  );
}

export default FileAndDiffDrawer;
