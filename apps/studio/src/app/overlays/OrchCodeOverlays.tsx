import { Bot, ChevronDown, ChevronRight, Code2, FileText, FolderOpen, RefreshCw, X } from "lucide-react";
import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties, KeyboardEvent, ReactNode } from "react";
import { createPortal } from "react-dom";
import type { AgentRuntimeSession } from "@hivo/protocol";
import type { CheckpointRecord, HivoApiClient, ProviderModelInfo } from "../../api/client";
import { deleteProviderSecret, getProviderSecretStatus, isTauriDesktop, openExternalSafe, saveProviderSecret } from "../../api/tauriBridge";
import { AdvancedTracingView, toolsFromEvents } from "../../features/activity/AdvancedTracingView";
import { TodoPlanView } from "../../features/activity/TodoPlanView";
import type { PlanEditRequest } from "../../features/activity/TodoPlanView";
import { usePreviewDocument } from "../../features/files/FileAndDiffDrawer";
import {
  CLOUD_PRESETS, SettingsAndMemoryModal, normalizeDoctorReport,
} from "../../features/settings/SettingsAndMemoryModal";
import type { CloudPreset, StudioModelSettingsUpdate } from "../../features/settings/SettingsAndMemoryModal";
import type {
  ApprovalPolicy, PlanSnapshot, ProjectMemoryEntry, VerificationStatus, WorkspaceRecord,
} from "../../protocol/types";
import type { RightTab, StudioState, StudioStore } from "../../store/studioStore";
import { describeNextProgressStep } from "../activityStream";
import type { ActivityStreamItem } from "../activityStream";
import {
  buildAgentPanelUpdates, checkpointSummary, DEFAULT_MODEL_SETTINGS, errorText, formatOptionalTimestamp,
  humanizeAgentStatus, humanizeLifecycleStage, humanizeRuntimeStatus, modelSettingsFrom, truncateLabel,
} from "../helpers/orchcodeUiHelpers";
import type {
  ActiveFileReference, AgentSidePanelAgentView, FileTreeNode, ModelSettings,
} from "../helpers/orchcodeUiHelpers";
import { isSafeRelativeFilePath } from "../hooks";
import {
  DecisionCards, DrawerSection, LiveActivity, ProjectKnowledgeTreePanel, ReasoningTimelineView,
} from "../cards/OrchCodeRunCards";
import type { DecisionCardsProps } from "../cards/OrchCodeRunCards";

export function RunActivityPanel({ state, session, plan, overall, approvalProps, onEditPlan, onTabChange, onClose }: {
  state: StudioState;
  session: AgentRuntimeSession | null;
  plan: PlanSnapshot | null;
  overall?: VerificationStatus;
  approvalProps: DecisionCardsProps;
  onEditPlan: (edit: PlanEditRequest) => boolean;
  onTabChange: (tab: RightTab) => void;
  onClose: () => void;
}) {
  const id = useId();
  const tab = state.activeRightTab;
  const tabs = [["live", "Live"], ["plan", "Plan & Todo"], ["approvals", "Approvals"], ["trace", "Advanced Trace"]] as const;
  const tools = useMemo(() => toolsFromEvents(state.traceEvents), [state.traceEvents]);
  function navigateTabs(event: KeyboardEvent<HTMLDivElement>) {
    const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("[role=tab]"));
    const index = buttons.findIndex((button) => button === event.target);
    if (index < 0) return;
    const rtl = getComputedStyle(event.currentTarget).direction === "rtl";
    const delta = event.key === "ArrowRight" ? (rtl ? -1 : 1) : event.key === "ArrowLeft" ? (rtl ? 1 : -1) : 0;
    const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : delta ? (index + delta + tabs.length) % tabs.length : -1;
    if (next < 0) return;
    event.preventDefault();
    buttons[next]?.focus();
    onTabChange(tabs[next][0]);
  }
  return (
    <aside className="activity-drawer" aria-label="Run activity" data-testid="activity-drawer" onKeyDown={(event) => {
      if (event.key === "Escape" && !event.defaultPrevented) { event.stopPropagation(); onClose(); }
    }}>
      <div className="drawer-header">
        <div><strong>Activity</strong><span>Open details only when you need them.</span></div>
        <button type="button" className="frame-icon-button" onClick={onClose} title="Close activity panel" aria-label="Close run activity" data-testid="close-activity-drawer"><X size={16} /></button>
      </div>
      <div className="act-tabs" role="tablist" aria-label="Run activity" onKeyDown={navigateTabs}>
        {tabs.map(([key, label]) => (
          <button type="button" role="tab" key={key} id={`${id}-${key}`} aria-selected={tab === key} aria-controls={`${id}-panel`}
            tabIndex={tab === key ? 0 : -1} data-testid={`activity-tab-${key}`} onClick={() => onTabChange(key)}>{label}</button>
        ))}
      </div>
      <div className="act-panel" role="tabpanel" id={`${id}-panel`} aria-labelledby={`${id}-${tab}`} tabIndex={0}>
        {tab === "live" && (
          <>
            <DrawerSection title="Reasoning steps">
              {session ? <LiveProgressDrawer session={session} /> : <p className="muted">No active run progress yet.</p>}
            </DrawerSection>
            <LiveActivity tab={tab} onTabChange={onTabChange} runId={state.runId} runStatus={state.runStatus}
              agents={state.agents} events={state.traceEvents} toolExecutions={tools} verificationChecks={state.verifications}
              verificationStatus={overall} stepRationale={state.stepRationale}
              tokenUsage={state.messages.slice().reverse().find((message) => message.run_id === state.runId && message.token_usage)?.token_usage} />
            <DrawerSection title="Session">
              {session ? (
                <dl className="session-details">
                  <dt>ID</dt><dd>{session.id}</dd>
                  <dt>Status</dt><dd>{humanizeRuntimeStatus(session.status)}</dd>
                  <dt>Stage</dt><dd>{humanizeLifecycleStage(session.lifecycleStage)}</dd>
                  <dt>Runtime</dt><dd>{humanizeRuntimeStatus(state.runtimeStatus)}</dd>
                  <dt>SSE</dt><dd>{humanizeRuntimeStatus(state.connectionStatus)}</dd>
                  <dt>Last Event</dt><dd>{formatOptionalTimestamp(state.traceEvents.at(-1)?.created_at)}</dd>
                  <dt>Last Error</dt><dd>{state.connectionError || "none"}</dd>
                </dl>
              ) : <p className="muted">No active session.</p>}
            </DrawerSection>
            <DrawerSection title="Project Knowledge Tree">
              {session?.projectKnowledgeTree ? <ProjectKnowledgeTreePanel session={session} /> : <p className="muted">No Project Knowledge Tree has been reported for this session.</p>}
            </DrawerSection>
          </>
        )}
        {tab === "plan" && <TodoPlanView plan={plan} onEditPlan={onEditPlan} />}
        {tab === "approvals" && <DecisionCards {...approvalProps} />}
        {tab === "trace" && <AdvancedTracingView runId={state.runId} events={state.traceEvents} toolExecutions={tools}
          verificationChecks={state.verifications} tasks={plan?.tasks} />}
      </div>
    </aside>
  );
}

export function LivePreviewDrawer({ workspaceId, path, resolvePreviewUrl, fileRevision, onOpenFiles, onClose }: {
  workspaceId: string;
  path: string;
  resolvePreviewUrl: (workspaceId: string, path: string) => Promise<string>;
  fileRevision?: string;
  onOpenFiles: () => void;
  onClose: () => void;
}) {
  const result = usePreviewDocument(workspaceId, path, fileRevision, resolvePreviewUrl);
  return (
    <aside className="live-preview-drawer" aria-label="Files and changes">
      <div className="diff-column-header"><code dir="ltr">{path}</code>
        <div className="command-actions">
          <button type="button" className="orch-button" onClick={onOpenFiles}>Files</button>
          <button type="button" className="orch-button" onClick={onClose}>Close files and changes</button>
        </div>
      </div>
      {result ? "url" in result ? <iframe className="hivo-preview-frame" title={`Preview of ${path}`} src={result.url}
        sandbox="" referrerPolicy="no-referrer" /> : <p role="alert">Preview unavailable: {result.error}</p>
        : <p role="status">Starting preview…</p>}
    </aside>
  );
}

export function StudioSettings({ store, state, hivoPetVisible, onHivoPetVisibleChange, onApprovalPolicyChange }: {
  store: StudioStore;
  state: StudioState;
  hivoPetVisible: boolean;
  onHivoPetVisibleChange: (visible: boolean) => void;
  onApprovalPolicyChange: (policy: ApprovalPolicy) => void;
}) {
  const tab = state.settingsModalOpen;
  const workspaceId = state.activeWorkspaceId;
  const connected = state.runtimeStatus === "connected";
  const [modelSettings, setModelSettings] = useState<ModelSettings | null>(null);
  const [keysSaved, setKeysSaved] = useState<CloudPreset[]>([]);
  const [memory, setMemory] = useState<ProjectMemoryEntry[]>([]);
  const [memoryRevision, setMemoryRevision] = useState(0);
  const [extrasHost, setExtrasHost] = useState<Element | null>(null);
  const modalHost = useRef<HTMLDivElement>(null);
  const memoryEventSeq = useMemo(() => state.traceEvents.reduce((seq, event) => event.type === "memory.updated" ? Math.max(seq, event.seq) : seq, 0), [state.traceEvents]);

  const open = tab !== null;
  useLayoutEffect(() => {
    // Keep the extra controls inside the settings dialog's focus trap.
    setExtrasHost(open ? modalHost.current?.querySelector(".smm-body") ?? null : null);
  }, [open]);

  useEffect(() => {
    const api = store.getApi();
    if (!open || !connected || !api) return;
    let current = true;
    api.getProviderSettings().then(
      (raw) => { if (current) setModelSettings(modelSettingsFrom(raw)); },
      () => { if (current) setModelSettings(null); },
    );
    getProviderSecretStatus().then((statuses) => {
      if (current) setKeysSaved(CLOUD_PRESETS.filter((preset) => preset !== "local_only" && statuses[preset]));
    }).catch(() => { if (current) setKeysSaved([]); });
    return () => { current = false; };
  }, [open, connected, store]);

  useEffect(() => {
    const api = store.getApi();
    if (tab !== "memory" || !connected || !workspaceId || !api) return;
    let current = true;
    api.listMemory(workspaceId).then((entries) => { if (current) setMemory(entries); })
      .catch(() => { if (current) setMemory([]); });
    return () => { current = false; };
  }, [tab, connected, store, workspaceId, memoryRevision, memoryEventSeq]);

  const onClose = useCallback(() => store.setSettingsModalOpen(null), [store]);
  const runDoctor = useCallback(async () => {
    const api = store.getApi();
    if (!api) throw new Error("Connect to the local runtime first; the doctor runs inside it.");
    return normalizeDoctorReport(await api.getDoctor());
  }, [store]);
  async function saveSettings(next: StudioModelSettingsUpdate | { cloud_model: string } | { worker_model: string }) {
    const api = store.getApi();
    if (!api) throw new Error("Connect to the local runtime first.");
    if (!modelSettings) throw new Error("Current settings could not be loaded; reopen this panel and try again.");
    setModelSettings(modelSettingsFrom(await api.saveProviderSettings(next)));
  }
  async function saveKey(preset: CloudPreset, key: string) {
    await saveProviderSecret(preset, key);
    setKeysSaved((current) => current.includes(preset) ? current : [...current, preset]);
  }
  async function deleteKey(preset: CloudPreset) {
    const result = await deleteProviderSecret(preset);
    setKeysSaved((current) => current.filter((entry) => entry !== preset));
    const api = store.getApi();
    if (api) {
      try {
        setModelSettings(modelSettingsFrom(await api.getProviderSettings()));
        return;
      } catch {
        // Fall through to local fallback when runtime is unreachable.
      }
    }
    if (result.synced) {
      setModelSettings((current) => current?.cloud_preset === preset ? { ...current, cloud_configured: false } : current);
    }
  }
  async function withWorkspace(run: (api: HivoApiClient, wid: string) => Promise<unknown>) {
    const api = store.getApi();
    if (!api || !workspaceId || store.getState().activeWorkspaceId !== workspaceId) throw new Error("Select a workspace first.");
    await run(api, workspaceId);
    setMemoryRevision((revision) => revision + 1);
  }
  return (
    <div ref={modalHost} className="orch-settings-host">
      <SettingsAndMemoryModal open={open} tab={tab ?? "providers"} onTabChange={store.setSettingsModalOpen} onClose={onClose}
        onRunDoctor={runDoctor} settings={{ ...(modelSettings ?? DEFAULT_MODEL_SETTINGS), keys_saved: keysSaved }}
        onSaveSettings={saveSettings} onSaveApiKey={saveKey} onDeleteApiKey={deleteKey} workspace={state.workspace} approvalPolicy={state.approvalPolicy}
        onApprovalPolicyChange={onApprovalPolicyChange} memory={memory} confirmClearMemory={state.confirmClearMemory}
        onAddMemoryRule={(text) => withWorkspace((api, wid) => api.addUserMemory(wid, { title: truncateLabel(text, 60), content: text, kind: "user_decision" }))}
        onDeleteMemory={(id) => withWorkspace((api, wid) => api.deleteMemory(wid, id))}
        onClearMemory={async () => { await withWorkspace((api, wid) => api.clearMemory(wid)); store.setSettingsModalOpen("memory"); }} />
      {open && extrasHost && createPortal(
        <section className="settings-preferences">
          <h3>Hivo</h3>
          <label className="toggle-setting"><span>Show Hivo pet</span>
            <input type="checkbox" checked={hivoPetVisible} onChange={(event) => onHivoPetVisibleChange(event.target.checked)} />
          </label>
          {tab === "providers" && modelSettings && <ProviderModelDiscovery
            key={`${modelSettings.cloud_preset}:${modelSettings.cloud_base_url}:${modelSettings.ollama_base_url}`}
            store={store} settings={modelSettings} onSelectModel={(kind, model) => saveSettings(kind === "ollama" ? { worker_model: model } : { cloud_model: model })} />}
        </section>, extrasHost,
      )}
    </div>
  );
}

export function ProviderModelDiscovery({ store, settings, onSelectModel }: {
  store: StudioStore;
  settings: ModelSettings;
  onSelectModel: (kind: "ollama" | "cloud", model: string) => Promise<void>;
}) {
  const [kind, setKind] = useState<"ollama" | "cloud">("ollama");
  const [models, setModels] = useState<ProviderModelInfo[]>([]);
  const [selected, setSelected] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const requestSeq = useRef(0);
  const cloudPreset = settings.cloud_preset && settings.cloud_preset !== "local_only" ? settings.cloud_preset : null;

  useLayoutEffect(() => {
    setModels([]);
    setSelected("");
    setNotice(null);
    setSaving(false);
    return () => { requestSeq.current += 1; };
  }, [store, cloudPreset, settings.cloud_base_url, settings.ollama_base_url]);

  async function discover(provider: typeof kind) {
    if (saving) return;
    const input = provider === "ollama" ? { provider_type: "ollama" as const, base_url: settings.ollama_base_url }
      : cloudPreset && settings.cloud_base_url ? { provider_type: "openai_compatible" as const, base_url: settings.cloud_base_url, preset: cloudPreset } : null;
    if (!input) return;
    const request = ++requestSeq.current;
    setKind(provider);
    setModels([]);
    setSelected("");
    setNotice("Listing models…");
    try {
      const result = await store.probeModels(input);
      if (request !== requestSeq.current) return;
      const discovered = [...new Map(result.models.map((model) => [model.id, model])).values()];
      const current = provider === "ollama" ? settings.worker_model : settings.cloud_model;
      setModels(discovered);
      setSelected(current && discovered.some((model) => model.id === current) ? current : discovered[0]?.id ?? "");
      setNotice(discovered.length ? null : result.error ?? "No models were returned by the provider.");
    } catch (error) {
      if (request === requestSeq.current) setNotice(errorText(error));
    }
  }
  async function apply() {
    if (!selected || saving) return;
    const request = ++requestSeq.current;
    setSaving(true);
    try {
      await onSelectModel(kind, selected);
      if (request === requestSeq.current) setNotice("Model saved.");
    } catch (error) {
      if (request === requestSeq.current) setNotice(errorText(error));
    } finally {
      if (request === requestSeq.current) setSaving(false);
    }
  }
  return (
    <div className="settings-preferences">
      <h3>Model discovery</h3>
      <p className="muted">List models from the saved provider settings.</p>
      <div className="settings-actions">
        <button type="button" className="smm-btn" disabled={saving} onClick={() => void discover("ollama")}><RefreshCw size={14} /> Refresh Ollama Models</button>
        <button type="button" className="smm-btn" disabled={saving || !cloudPreset || !settings.cloud_base_url} onClick={() => void discover("cloud")}>Refresh Cloud Models</button>
      </div>
      {models.length > 0 && (
        <div className="settings-actions">
          <label className="smm-field">{kind === "ollama" ? "Ollama models" : "Cloud models"}
            <select className="orch-input" value={selected} onChange={(event) => setSelected(event.target.value)} disabled={saving}>
              {models.map((model) => <option value={model.id} key={model.id}>{model.name || model.id}</option>)}
            </select>
          </label>
          <button type="button" className="smm-btn primary-button" onClick={() => void apply()} disabled={saving || !selected}>Use selected model</button>
        </div>
      )}
      {notice && <p className="muted" role="status">{notice}</p>}
    </div>
  );
}

export function ConfirmationDialog({ title, confirmLabel, children, disabled, busy, danger, onClose, onConfirm }: {
  title: string;
  confirmLabel: string;
  children: ReactNode;
  disabled?: boolean;
  busy?: boolean;
  danger?: boolean;
  onClose: () => void;
  onConfirm: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const id = useId();
  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (!dialog) return;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    dialog.querySelector("button")?.focus();
    return () => {
      if (typeof dialog.close === "function" && dialog.open) dialog.close();
      else dialog.removeAttribute("open");
      previous?.focus();
    };
  }, []);
  return (
    <dialog ref={dialogRef} className="settings-modal orch-dialog" aria-labelledby={id} aria-modal="true"
      onCancel={(event) => { event.preventDefault(); if (!busy) onClose(); }}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          if (!busy) onClose();
        }
      }}>
      <h2 id={id}>{title}</h2>
      {children}
      <div className="settings-actions">
        <button type="button" className="orch-button" disabled={busy} onClick={onClose}>Cancel</button>
        <button type="button" className={danger ? "danger-button" : "primary-button"} onClick={onConfirm} disabled={disabled || busy}>{busy ? "Restoring?" : confirmLabel}</button>
      </div>
    </dialog>
  );
}

export function RollbackDialog({ checkpoint, diffs, error, onClose, onConfirm }: {
  checkpoint: CheckpointRecord;
  diffs: StudioState["diffs"];
  error?: string | null;
  onClose: () => void;
  onConfirm: () => Promise<boolean>;
}) {
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const confirming = useRef(false);
  const summary = checkpointSummary(checkpoint);
  const userEdited = [...new Set([...(summary.user_modified_paths ?? []), ...diffs.filter((diff) => diff.state === "user_modified" || diff.state === "conflict").map((diff) => diff.path)])];
  const needsAcknowledgement = userEdited.length > 0;
  return (
    <ConfirmationDialog title="Restore checkpoint" confirmLabel="Restore checkpoint" onClose={onClose} busy={busy} danger
      disabled={needsAcknowledgement && !acknowledged} onConfirm={() => {
        if (confirming.current || (needsAcknowledgement && !acknowledged)) return;
        confirming.current = true;
        setBusy(true);
        setFailed(false);
        void onConfirm().then((ok) => { if (!ok) setFailed(true); }, () => setFailed(true)).finally(() => { confirming.current = false; setBusy(false); });
      }}>
      <p>Restore workspace files to ?{summary.label}?? Later agent changes will be undone.</p>
      {Boolean(summary.paths?.length) && <p dir="auto">Affects: {summary.paths?.join(", ")}</p>}
      {needsAcknowledgement && (
        <div className="compact-note">
          <p>These files contain external changes and are protected:</p>
          <ul>{userEdited.map((path) => <li key={path}><code dir="ltr">{path}</code></li>)}</ul>
          <label className="toggle-setting"><span>I understand my external edits listed above may be affected.</span>
            <input type="checkbox" checked={acknowledged} onChange={(event) => setAcknowledged(event.target.checked)} /></label>
        </div>
      )}
      {failed && <p role="alert" dir="auto">{error ?? "The runtime did not restore this checkpoint. Review the current file changes and try again."}</p>}
    </ConfirmationDialog>
  );
}

function useOverlayDismiss(onClose: () => void) {
  const closeButton = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    const previous = document.activeElement;
    closeButton.current?.focus({ preventScroll: true });
    return () => { if (previous instanceof HTMLElement) previous.focus({ preventScroll: true }); };
  }, []);
  function onKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    event.preventDefault();
    event.stopPropagation();
    onClose();
  }
  return { closeButton, onKeyDown };
}

export function FileReferencePanel({
  reference,
  workspacePath,
  onClose
}: {
  reference: ActiveFileReference;
  workspacePath: string;
  onClose: () => void;
}) {
  const { closeButton, onKeyDown } = useOverlayDismiss(onClose);
  const lineRefs = useRef<Map<number, HTMLDivElement>>(new Map());
  const lines = reference.content.split(/\r?\n/);
  const lineEnd = reference.lineEnd ?? reference.line;
  useEffect(() => {
    const target = lineRefs.current.get(reference.line);
    target?.scrollIntoView?.({ block: "center" });
  }, [reference.path, reference.line, reference.status]);

  async function handleOpenFile() {
    if (!workspacePath || reference.status !== "ready" || !isSafeRelativeFilePath(reference.path)) return;
    if (isTauriDesktop()) {
      const separator = workspacePath.includes("\\") ? "\\" : "/";
      const root = workspacePath.replace(/[\\/]+$/, "");
      const relative = reference.path.replace(/[\\/]/g, () => separator);
      try { await openExternalSafe(`${root}${separator}${relative}`); return; } catch { /* Copy the reference if the native opener refuses it. */ }
    }
    try { await navigator.clipboard.writeText(`${reference.path}:${reference.line}`); } catch { /* The reference remains visible in the header. */ }
  }

  return (
    <aside className="file-reference-panel" aria-label="File preview" onKeyDown={onKeyDown}>
      <div className="file-reference-backdrop" onClick={onClose} />
      <section className="file-reference-drawer">
        <div className="drawer-header">
          <div>
            <strong>{reference.path}</strong>
            <span>
              {reference.status === "ready"
                ? `Line ${reference.line}${reference.lineEnd ? `-${reference.lineEnd}` : ""}`
                : reference.status === "loading"
                  ? "Loading file preview..."
                  : "Preview failed"}
            </span>
          </div>
          <div className="file-reference-actions">
            <button
              className="vscode-open-button"
              onClick={() => void handleOpenFile()}
              title={isTauriDesktop() ? "Open workspace file" : "Copy file location"}
              disabled={reference.status !== "ready"}
              type="button"
            >
              <Code2 size={15} />
              <span>{isTauriDesktop() ? "Open file" : "Copy location"}</span>
            </button>
            <button ref={closeButton} type="button" className="frame-icon-button" onClick={onClose} title="Close file preview" aria-label="Close file preview">
              <X size={16} />
            </button>
          </div>
        </div>

        {reference.status === "failed" ? (
          <div className="file-reference-error">{reference.error ?? "Could not open this file reference."}</div>
        ) : reference.status === "loading" ? (
          <div className="file-reference-loading">Opening file inside Hivo...</div>
        ) : (
          <div className="file-reference-code" role="region" aria-label={`${reference.path} preview`}>
            {lines.map((line, index) => {
              const lineNumber = index + 1;
              const highlighted = lineNumber >= reference.line && lineNumber <= lineEnd;
              return (
                <div
                  key={`${reference.path}-${lineNumber}`}
                  ref={(node) => {
                    if (node) lineRefs.current.set(lineNumber, node);
                    else lineRefs.current.delete(lineNumber);
                  }}
                  className={`file-reference-line ${highlighted ? "highlighted" : ""}`}
                >
                  <span className="file-reference-line-number">{lineNumber}</span>
                  <code>{line || " "}</code>
                </div>
              );
            })}
          </div>
        )}
      </section>
    </aside>
  );
}

export function FileExplorerPanel({
  project,
  filter,
  onFilterChange,
  tree,
  expandedDirs,
  onToggleDir,
  onOpenFile,
  onClose,
  loading,
  error
}: {
  project: WorkspaceRecord;
  loading?: boolean;
  error?: string;
  filter: string;
  onFilterChange: (value: string) => void;
  tree: FileTreeNode[];
  expandedDirs: string[];
  onToggleDir: (targetPath: string) => void;
  onOpenFile: (targetPath: string) => void;
  onClose: () => void;
}) {
  const { closeButton, onKeyDown } = useOverlayDismiss(onClose);
  return (
    <aside className="file-reference-panel" aria-label="File explorer" onKeyDown={onKeyDown}>
      <div className="file-reference-backdrop" onClick={onClose} />
      <section className="file-reference-drawer file-explorer-drawer">
        <div className="drawer-header">
          <div>
            <strong>{project.name}</strong>
            <span>{project.path}</span>
          </div>
          <div className="file-reference-actions">
            <button ref={closeButton} type="button" className="frame-icon-button" onClick={onClose} title="Close file explorer" aria-label="Close file explorer">
              <X size={16} />
            </button>
          </div>
        </div>

        <div className="file-explorer-toolbar">
          <input
            className="orch-input"
            value={filter}
            onChange={(event) => onFilterChange(event.target.value)}
            aria-label="Filter files"
            placeholder="Filter files..."
          />
        </div>

        <div className="file-explorer-tree" role="tree" aria-label={`${project.name} files`}>
          {tree.length ? (
            tree.map((node) => (
              <FileTreeNodeRow
                key={node.key}
                node={node}
                depth={0}
                expandedDirs={expandedDirs}
                onToggleDir={onToggleDir}
                onOpenFile={onOpenFile}
              />
            ))
          ) : (
            <div className="file-reference-loading">{loading ? "Loading workspace files?" : error ?? "No files match this filter."}</div>
          )}
        </div>
      </section>
    </aside>
  );
}

export function FileTreeNodeRow({
  node,
  depth,
  expandedDirs,
  onToggleDir,
  onOpenFile
}: {
  node: FileTreeNode;
  depth: number;
  expandedDirs: string[];
  onToggleDir: (targetPath: string) => void;
  onOpenFile: (targetPath: string) => void;
}) {
  const expanded = node.isDir && expandedDirs.includes(node.path);
  return (
    <div className="file-tree-node">
      <button
        className={`file-tree-row ${node.isDir ? "is-directory" : "is-file"}`}
        style={{ paddingLeft: `${12 + depth * 18}px` }}
        onClick={() => (node.isDir ? onToggleDir(node.path) : onOpenFile(node.path))}
        title={node.path}
        type="button"
      >
        {node.isDir ? (expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />) : <span className="file-tree-spacer" />}
        {node.isDir ? <FolderOpen size={14} /> : <FileText size={14} />}
        <span>{node.name}</span>
      </button>
      {node.isDir && expanded
        ? node.children.map((child) => (
          <FileTreeNodeRow
            key={child.key}
            node={child}
            depth={depth + 1}
            expandedDirs={expandedDirs}
            onToggleDir={onToggleDir}
            onOpenFile={onOpenFile}
          />
        ))
        : null}
    </div>
  );
}

export function ProgressHoverRail({
  open,
  currentStep,
  items,
  session,
  onMouseEnter,
  onMouseLeave,
  onOpenPreview,
  onOpenActivity
}: {
  open: boolean;
  currentStep: ActivityStreamItem;
  items: ActivityStreamItem[];
  session: AgentRuntimeSession | null;
  onMouseEnter: () => void;
  onMouseLeave: () => void;
  onOpenPreview: () => void;
  onOpenActivity: () => void;
}) {
  const title = currentStep.status === "completed" ? "Finished" : "Working now";
  const visibleItems = [...items].reverse();
  const nextStep = session ? describeNextProgressStep(session, currentStep) : currentStep.nextStepTitle;
  return (
    <div className="progress-rail-shell">
      <div className="progress-rail-hotzone" aria-hidden="true" onMouseEnter={onMouseEnter} onMouseLeave={onMouseLeave} />
      <aside className={`progress-rail ${open ? "open" : ""}`} aria-hidden={!open} inert={!open}
        onMouseEnter={onMouseEnter} onMouseLeave={onMouseLeave}>
        <div className="progress-rail-header">
          <strong>{title}</strong>
          <span>{currentStep.title}</span>
        </div>
        <p className="progress-rail-summary">{currentStep.summary}</p>
        {nextStep ? <p className="progress-rail-next">{currentStep.nextLabel ?? "Next"}: {nextStep}</p> : null}
        <div className="progress-rail-list">
          {visibleItems.map((item) => (
            <div key={item.id} className={`progress-rail-item ${item.status}`}>
              <span className={`progress-rail-icon ${item.status}`} />
              <div>
                <strong>{item.title}</strong>
                <span>{item.summary}</span>
                {item.targetFiles?.length ? <small>{item.targetFiles.slice(0, 3).join(", ")}</small> : null}
              </div>
            </div>
          ))}
        </div>
        <div className="progress-rail-actions">
          {session?.nextAction?.kind === "preview_ready" ? (
            <button type="button" className="primary-button" onClick={onOpenPreview}>Open preview</button>
          ) : session?.nextAction?.kind === "approve_commands" ? (
            <button type="button" className="primary-button" onClick={onOpenActivity}>Review request</button>
          ) : null}
          <button type="button" className="orch-button" onClick={onOpenActivity}>Show details</button>
        </div>
      </aside>
    </div>
  );
}

export function LiveProgressDrawer({
  session
}: {
  session: AgentRuntimeSession;

}) {
  return <ReasoningTimelineView session={session} mode="drawer" />;
}

export function AgentIconRow({
  agents,
  selectedAgentId,
  panelOpen,
  onSelectAgent
}: {
  agents: AgentSidePanelAgentView[];
  selectedAgentId: string;
  panelOpen: boolean;
  onSelectAgent: (agentId: string) => void;
}) {
  return (
    <div className="agent-icon-row">
      {agents.map((agent) => (
        <button
          key={agent.id}
          className={`agent-icon-button ${panelOpen && selectedAgentId === agent.id ? "selected" : ""} ${agent.status}`}
          onClick={() => onSelectAgent(agent.id)}
          title={`${agent.name} | ${agent.role} | ${humanizeAgentStatus(agent.status)}`}
          type="button"
        >
          <span className="agent-icon-ring" style={{ "--agent-color": agent.color } as CSSProperties}>
            <Bot size={13} />
          </span>
        </button>
      ))}
    </div>
  );
}

export function AgentPanelOverlay({
  agents,
  backgroundJobs,
  selectedAgentId,
  onSelectAgent,
  onOpenDiff,
  onClose
}: {
  agents: AgentSidePanelAgentView[];
  backgroundJobs: AgentRuntimeSession["backgroundJobs"];
  selectedAgentId: string;
  onSelectAgent: (agentId: string) => void;
  onOpenDiff: () => void;
  onClose: () => void;
}) {
  const { closeButton, onKeyDown } = useOverlayDismiss(onClose);
  const selectedAgent = agents.find((agent) => agent.id === selectedAgentId) ?? agents[0];
  const updates = selectedAgent ? buildAgentPanelUpdates(selectedAgent) : [];
  return (
    <aside className="agent-panel-overlay" aria-label="Agent panel" onKeyDown={onKeyDown}>
      <div className="agent-panel-backdrop" onClick={onClose} />
      <section className="activity-drawer agent-side-panel">
      <div className="agent-side-panel-header">
        <div>
          <strong>Agents</strong>
          <span>{agents.length} active worker{agents.length === 1 ? "" : "s"}</span>
        </div>
        <div className="agent-side-panel-actions">
          <button className="activity-link" onClick={onOpenDiff}>Review changes</button>
          <button ref={closeButton} type="button" className="frame-icon-button" onClick={onClose} title="Close agent panel" aria-label="Close agent panel">
            <X size={15} />
          </button>
        </div>
      </div>

      <div className="agent-side-tab-row">
        {agents.map((agent) => (
          <button
            key={agent.id}
            className={`agent-side-tab ${selectedAgent?.id === agent.id ? "selected" : ""} ${agent.status}`}
            onClick={() => onSelectAgent(agent.id)}
            type="button"
            title={`${agent.name} | ${humanizeAgentStatus(agent.status)}`}
          >
            <span className="agent-side-color" style={{ "--agent-color": agent.color } as CSSProperties} />
            <strong>{agent.name}</strong>
          </button>
        ))}
      </div>

      {selectedAgent ? (
        <div className="agent-side-thread">
          <div className="agent-side-summary">
            <strong>{selectedAgent.name}</strong>
            <span>{selectedAgent.role} | {selectedAgent.currentAction}</span>
          </div>
          <div className="agent-side-update-list">
            {updates.map((update) => (
              <div key={update.id} className={`agent-side-update ${update.status}`}>
                <div className={`agent-side-status ${update.status}`} />
                <div>
                  <strong>{update.title}</strong>
                  <span>{update.summary}</span>
                  {update.meta ? <small>{update.meta}</small> : null}
                </div>
              </div>
            ))}
          </div>

          <div className="agent-side-footer">
            <span>{selectedAgent.diffLabel}</span>
            <span>{selectedAgent.commandsRun.length ? `Ran ${selectedAgent.commandsRun.length} command(s)` : "No commands yet"}</span>
          </div>

          <details className="agent-side-details">
            <summary>Show more</summary>
            <div className="agent-side-details-grid">
              <div>
                <strong>Objective</strong>
                <span>{selectedAgent.objective}</span>
              </div>
              <div>
                <strong>Agent trace</strong>
                <span>{selectedAgent.assignedPrompt ?? "Assigned prompt is not reported yet."}</span>
              </div>
              <div>
                <strong>Tasks</strong>
                <span>{selectedAgent.tasks.length ? selectedAgent.tasks.join(" | ") : "Not reported yet."}</span>
              </div>
              <div>
                <strong>Target files</strong>
                <span>{selectedAgent.targetFiles.length ? selectedAgent.targetFiles.join(", ") : "Not reported yet."}</span>
              </div>
              <div>
                <strong>Changed files</strong>
                <span>{selectedAgent.changedFiles.length ? selectedAgent.changedFiles.join(", ") : "Not reported yet."}</span>
              </div>
              <div>
                <strong>Recent actions</strong>
                <span>{selectedAgent.recentActions.length ? selectedAgent.recentActions.join(" | ") : "Not reported yet."}</span>
              </div>
            </div>
          </details>
        </div>
      ) : null}

      {backgroundJobs?.length ? (
        <section className="agent-background-jobs">
          <div className="drawer-section-title">Background jobs</div>
          {backgroundJobs.slice(-4).map((job) => (
            <div key={job.jobId} className="agent-side-update running">
              <div className="agent-side-status running" />
              <div>
                <strong>{job.command}</strong>
                <span>{job.status} | {job.cwd}</span>
              </div>
            </div>
          ))}
        </section>
      ) : null}
      </section>
    </aside>
  );
}
