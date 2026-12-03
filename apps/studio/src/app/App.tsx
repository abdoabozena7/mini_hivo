import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactElement } from "react";
import { getProviderSecretStatus, openExternalSafe, saveProviderSecret } from "../api/tauriBridge";
import type { HivoApiClient, CheckpointRecord, ClarificationRecord } from "../api/client";
import { ActivityDrawer } from "../features/activity/ActivityDrawer";
import { toolsFromEvents } from "../features/activity/AdvancedTracingView";
import type { PendingClarification } from "../features/activity/ApprovalAndClarificationCards";
import { Composer } from "../features/chat/Composer";
import { ThreadFeed } from "../features/chat/ThreadFeed";
import { FileAndDiffDrawer } from "../features/files/FileAndDiffDrawer";
import type { CheckpointSummary, FileContentState } from "../features/files/FileAndDiffDrawer";
import {
  CLOUD_PRESETS,
  SettingsAndMemoryModal,
  normalizeDoctorReport,
} from "../features/settings/SettingsAndMemoryModal";
import type { CloudPreset, StudioModelSettings, StudioModelSettingsUpdate } from "../features/settings/SettingsAndMemoryModal";
import { ProjectSidebar } from "../features/workspace/ProjectSidebar";
import type { PlanEditRequest } from "../features/activity/TodoPlanView";
import { SLASH_COMMANDS } from "../protocol/types";
import type {
  ApprovalRequestRecord, JsonObject, JsonValue, PlanSnapshot, PlanTaskItem, ProjectMemoryEntry, VerificationStatus,
} from "../protocol/types";
import { StudioProvider, studioCommandAvailability, useStudioActions, useStudioStore, useStudioStoreApi } from "../store/studioStore";
import type { StudioStore } from "../store/studioStore";

const TOOLBAR_COMMANDS = [
  "/plan", "/todo", "/diff", "/live", "/trace", "/pause", "/resume", "/cancel", "/rollback", "/memory", "/doctor", "/models",
] as const;

const SKIPPED_DIRECTORIES = new Set([".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"]);
const MAX_TREE_FILES = 1500;
const MAX_TREE_DEPTH = 6;

const DEFAULT_MODEL_SETTINGS: StudioModelSettings = {
  cloud_preset: null,
  ollama_base_url: "http://127.0.0.1:11434",
  worker_model: "qwen2.5-coder:3b",
};

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function str(value: JsonValue | undefined): string | undefined {
  return typeof value === "string" ? value : undefined;
}

function normalizePreset(value: string | undefined): CloudPreset | undefined {
  if (!value) return undefined;
  const key = value.trim().toLowerCase().replace(/-/g, "_");
  if (key === "ollama" || key === "local" || key === "local_only") return "local_only";
  return CLOUD_PRESETS.find((preset) => preset === key);
}

function jsonObject(value: JsonValue | undefined): JsonObject | undefined {
  return value && typeof value === "object" && !Array.isArray(value) ? value : undefined;
}

function modelSettingsFrom(raw: JsonObject): StudioModelSettings {
  const cloud = jsonObject(raw.cloud_planner ?? raw.orchestrator);
  const ollama = jsonObject(raw.ollama);
  const preset = str(raw.cloud_preset) ?? str(raw.orchestrator_provider) ?? str(raw.preset) ?? str(raw.provider);
  return {
    cloud_preset: raw.mode === "local_only" ? "local_only" : normalizePreset(preset) ?? null,
    cloud_model: str(cloud?.model) ?? str(raw.cloud_model) ?? str(raw.orchestrator_model),
    cloud_configured: cloud?.configured === true,
    ollama_base_url: str(raw.ollama_base_url) ?? str(ollama?.base_url) ?? str(raw.ollama_url) ?? DEFAULT_MODEL_SETTINGS.ollama_base_url,
    worker_model: str(raw.worker_model) ?? str(ollama?.model) ?? str(raw.ollama_model) ?? DEFAULT_MODEL_SETTINGS.worker_model,
  };
}

function verificationOverall(
  checks: readonly { status: VerificationStatus }[],
  runStatus: string,
): VerificationStatus | undefined {
  if (runStatus === "already_verified") return "already_verified";
  if (checks.length === 0) return undefined;
  const statuses = checks.map((check) => check.status);
  if (statuses.includes("verified_failed")) return "verified_failed";
  if (statuses.includes("verification_unavailable")) return "verification_unavailable";
  if (statuses.includes("running")) return "running";
  if (statuses.includes("not_run")) return "not_run";
  return statuses.every((status) => status === "already_verified") ? "already_verified" : "verified_passed";
}

function checkpointSummary(record: CheckpointRecord): CheckpointSummary {
  return {
    checkpoint_id: record.checkpoint_id,
    label: record.label ?? record.summary ?? record.checkpoint_id,
    created_at: record.created_at ?? "",
    paths: record.paths,
  };
}

function pendingClarification(records: readonly ClarificationRecord[]): PendingClarification | null {
  return records.find((entry) => !entry.status || entry.status === "pending") ?? null;
}

async function loadWorkspaceFiles(api: HivoApiClient, workspaceId: string, isCurrent: () => boolean): Promise<string[]> {
  const files: string[] = [];
  const queue: { path: string; depth: number }[] = [{ path: "", depth: 0 }];
  while (queue.length > 0 && files.length < MAX_TREE_FILES && isCurrent()) {
    const next = queue.shift();
    if (!next) break;
    const listing = await api.listWorkspaceFiles(workspaceId, next.path);
    for (const entry of listing.entries) {
      const kind = (entry.kind ?? entry.type ?? "").toLowerCase();
      const isDirectory = entry.is_dir === true || kind === "dir" || kind === "directory" || kind === "folder";
      const path = (entry.path || (next.path ? `${next.path}/${entry.name}` : entry.name)).replace(/\\/g, "/");
      if (!path) continue;
      if (isDirectory) {
        if (!SKIPPED_DIRECTORIES.has(entry.name) && next.depth < MAX_TREE_DEPTH) queue.push({ path, depth: next.depth + 1 });
      } else if (files.length < MAX_TREE_FILES) {
        files.push(path);
      }
    }
  }
  return files;
}

function useWorkspaceFiles(store: StudioStore, workspaceId: string | null, active: boolean, refreshKey: string) {
  const [listing, setListing] = useState<{ workspaceId: string; files: string[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const requestId = useRef(0);

  useEffect(() => {
    const id = ++requestId.current;
    const api = store.getApi();
    if (!active || !workspaceId || !api) {
      if (!workspaceId) setListing(null);
      return;
    }
    setError(null);
    loadWorkspaceFiles(api, workspaceId, () => id === requestId.current)
      .then((result) => {
        if (id === requestId.current) setListing({ workspaceId, files: result.sort() });
      })
      .catch((err: unknown) => {
        if (id === requestId.current) setError(errorText(err));
      });
    return () => {
      requestId.current += 1;
    };
  }, [store, workspaceId, active, refreshKey]);

  return { files: listing?.workspaceId === workspaceId ? listing.files : [], error };
}

function useProjectMemory(store: StudioStore, workspaceId: string | null, active: boolean, refreshKey: string) {
  const [memory, setMemory] = useState<ProjectMemoryEntry[]>([]);
  const [version, setVersion] = useState(0);
  const requestId = useRef(0);

  useEffect(() => {
    const id = ++requestId.current;
    const api = store.getApi();
    if (!workspaceId) {
      setMemory([]);
      return;
    }
    if (!active || !api) return;
    api.listMemory(workspaceId)
      .then((entries) => {
        if (id === requestId.current) setMemory(entries);
      })
      .catch(() => {
        if (id === requestId.current) setMemory([]);
      });
    return () => {
      requestId.current += 1;
    };
  }, [store, workspaceId, active, refreshKey, version]);

  return { memory, reload: useCallback(() => setVersion((value) => value + 1), []) };
}

function isWorkspaceRelativePath(path: string): boolean {
  const normalized = path.replace(/\\/g, "/");
  return normalized !== "" && !/^(?:[a-zA-Z]:|\/)/.test(normalized) &&
    normalized.split("/").every((part) => part !== "" && part !== "." && part !== "..");
}

interface PlanDraft {
  planId: string;
  baseHash: string;
  edits: number;
  tasks: PlanTaskItem[];
}

function planWithDraft(plan: PlanSnapshot | null, draft: PlanDraft | null): PlanSnapshot | null {
  if (!plan || !draft || draft.planId !== plan.plan_id || draft.baseHash !== plan.plan_hash) return plan;
  return { ...plan, tasks: draft.tasks, revision: plan.revision + draft.edits, approved: false };
}

function StudioShell(): ReactElement {
  const store = useStudioStoreApi();
  const state = useStudioStore();
  const actions = useStudioActions();

  const [draft, setDraft] = useState("");
  const [fileSelection, setFileSelection] = useState<{ workspaceId: string; file: FileContentState } | null>(null);
  const fileRequest = useRef(0);
  const [modelSettings, setModelSettings] = useState<StudioModelSettings | null>(null);
  const [keysSaved, setKeysSaved] = useState<CloudPreset[]>([]);
  const [planDraft, setPlanDraft] = useState<PlanDraft | null>(null);
  const displayPlan = useMemo(() => planWithDraft(state.plan, planDraft), [state.plan, planDraft]);

  const workspaceId = state.workspace_id;
  const fileContent = fileSelection?.workspaceId === workspaceId ? fileSelection.file : null;
  const bottomOpen = state.activeBottomTab !== "Closed";
  const drawerTab = state.activeBottomTab === "diff" ? "diff" : "files";
  const settingsTab = state.settingsModalOpen;
  const connected = state.runtimeStatus === "connected";

  useEffect(() => {
    void actions.initialize();
    return () => actions.disconnect();
    // The store is created once per provider; run the connection lifecycle exactly once.
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const diffSignature = useMemo(() => state.diffs.map((diff) => `${diff.path}:${diff.state}`).join("|"), [state.diffs]);
  const { files } = useWorkspaceFiles(store, workspaceId, bottomOpen && drawerTab === "files" && connected, diffSignature);

  const memoryEvents = useMemo(() => state.traceEvents.filter((event) => event.type === "memory.updated").length, [state.traceEvents]);
  const { memory, reload: reloadMemory } = useProjectMemory(store, workspaceId, settingsTab === "memory" && connected, String(memoryEvents));

  useEffect(() => {
    fileRequest.current += 1;
    setFileSelection(null);
  }, [workspaceId]);

  const selectPath = useCallback((path: string) => {
    const api = store.getApi();
    if (!api || !workspaceId || store.getState().workspace_id !== workspaceId) return;
    const id = ++fileRequest.current;
    const show = (file: FileContentState) => {
      if (id === fileRequest.current && store.getState().workspace_id === workspaceId) setFileSelection({ workspaceId, file });
    };
    show({ path, content: null, loading: true });
    api.readWorkspaceFile(workspaceId, path)
      .then((result) => show({ path, content: result.content, truncated: result.truncated }))
      .catch((error: unknown) => show({ path, content: null, error: errorText(error) }));
  }, [store, workspaceId]);

  const openFile = useCallback((path: string) => {
    actions.setActiveBottomTab("files");
    selectPath(path);
  }, [actions, selectPath]);

  const resolvePreviewUrl = useCallback(async (wid: string, path: string): Promise<string> => {
    const api = store.getApi();
    if (!api) throw new Error("Connect to the local runtime first.");
    const { url } = await api.getPreviewUrl(wid, path);
    // Authenticated previews are rendered from a client-owned blob: URL; anything else must be served by the local runtime.
    if (api.ownsPreviewUrl(url)) return url;
    const resolved = new URL(url, `${api.baseUrl}/`);
    if (resolved.origin !== new URL(api.baseUrl).origin) throw new Error("The preview URL is not served by the local runtime.");
    return resolved.href;
  }, [store]);

  const editPlan = useCallback((edit: PlanEditRequest): boolean => {
    const current = store.getState().plan;
    const draft = planDraft;
    const visible = planWithDraft(current, draft);
    if (!current || !visible || edit.plan_id !== current.plan_id || edit.base_plan_hash !== current.plan_hash ||
        edit.base_revision !== visible.revision) return false;
    const awaitingApproval = store.getState().approvals.some((approval: ApprovalRequestRecord) =>
      approval.target_type === "plan" && approval.status === "pending" && approval.plan_hash === current.plan_hash);
    const targetFiles = edit.target_files.map((path) => path.trim());
    const description = edit.description.trim();
    if (!awaitingApproval || !description || !targetFiles.every(isWorkspaceRelativePath) ||
        !visible.tasks.some((task) => task.task_id === edit.task_id)) return false;
    // An edit is a new, unapproved revision; the runtime only learns it when the user approves that revision.
    setPlanDraft({
      planId: current.plan_id,
      baseHash: current.plan_hash,
      edits: (draft?.baseHash === current.plan_hash ? draft.edits : 0) + 1,
      tasks: visible.tasks.map((task) => task.task_id === edit.task_id
        ? { ...task, description, target_files: targetFiles, verification_status: "not_run", verification_detail: null }
        : task),
    });
    return true;
  }, [store, planDraft]);

  const approveApproval = useCallback((approval: ApprovalRequestRecord) => {
    const revised = approval.target_type === "plan" ? planWithDraft(store.getState().plan, planDraft) : null;
    if (revised && revised !== store.getState().plan && approval.plan_hash === revised.plan_hash) {
      return actions.resolveApproval(approval.approval_id, {
        decision: "approve",
        plan_hash: approval.plan_hash,
        workspace_state_hash: approval.workspace_state_hash,
        updated_plan: { tasks: revised.tasks },
      });
    }
    return actions.resolveApproval(approval.approval_id, "approve");
  }, [actions, store, planDraft]);

  const rejectApproval = useCallback((approval: ApprovalRequestRecord) => {
    if (approval.target_type === "plan") setPlanDraft(null);
    return actions.resolveApproval(approval.approval_id, "reject");
  }, [actions]);

  const runCommand = useCallback((command: string) => {
    void actions.executeSlashCommand(command);
  }, [actions]);

  const toolbarButtons = TOOLBAR_COMMANDS.map((command) => {
    const spec = SLASH_COMMANDS.find((entry) => entry.command === command);
    if (!spec) return null;
    const availability = studioCommandAvailability(spec, state);
    let disabledReason = availability.enabled ? null : availability.disabledReason;
    if (!disabledReason && command === "/resume" && state.runStatus !== "paused") disabledReason = "The run is not paused.";
    const label = command === "/models" ? "Settings" : command === "/doctor" ? "Doctor" : spec.label_en;
    return (
      <button
        key={command}
        type="button"
        className="studio-tool"
        disabled={disabledReason !== null}
        title={disabledReason ?? spec.description}
        data-command={command}
        onClick={() => runCommand(command)}
      >
        {label}
      </button>
    );
  });

  const overall = state.verificationStatus ?? verificationOverall(state.verifications, state.runStatus);
  const diffs = overall === "already_verified" ? [] : state.diffs;
  const checkpoints = useMemo(
    () => state.checkpoints.map(checkpointSummary).sort((a, b) => a.created_at.localeCompare(b.created_at)),
    [state.checkpoints],
  );
  const clarification = useMemo(() => pendingClarification(state.clarifications), [state.clarifications]);
  const toolExecutions = useMemo(() => toolsFromEvents(state.traceEvents), [state.traceEvents]);
  const activityAgents = state.agents;

  const loadModelSettings = useCallback(async () => {
    const api = store.getApi();
    if (!api) return;
    try {
      setModelSettings(modelSettingsFrom(await api.getProviderSettings()));
    } catch {
      setModelSettings(null);
    }
    const statuses = await Promise.all(
      CLOUD_PRESETS.map(async (preset): Promise<CloudPreset | null> => {
        if (preset === "local_only") return null;
        try {
          return (await getProviderSecretStatus(preset)).configured ? preset : null;
        } catch {
          return null;
        }
      }),
    );
    setKeysSaved(statuses.filter((preset): preset is CloudPreset => preset !== null));
  }, [store]);

  useEffect(() => {
    if (settingsTab === "providers" || settingsTab === "doctor") void loadModelSettings();
  }, [settingsTab, loadModelSettings, connected]);

  const settings: StudioModelSettings = { ...(modelSettings ?? DEFAULT_MODEL_SETTINGS), keys_saved: keysSaved };

  const saveSettings = useCallback(async (next: StudioModelSettingsUpdate) => {
    const api = store.getApi();
    if (!api) throw new Error("Connect to the local runtime first.");
    if (!modelSettings) throw new Error("Current settings could not be loaded; reopen this panel and try again.");
    setModelSettings(modelSettingsFrom(await api.saveProviderSettings(next)));
  }, [store, modelSettings]);

  const saveKey = useCallback(async (preset: CloudPreset, apiKey: string) => {
    await saveProviderSecret(preset, apiKey);
    setKeysSaved((current) => (current.includes(preset) ? current : [...current, preset]));
  }, []);

  const runDoctor = useCallback(async () => {
    const api = store.getApi();
    if (!api) throw new Error("Connect to the local runtime first; the doctor runs inside it.");
    return normalizeDoctorReport(await api.getDoctor());
  }, [store]);

  const withApi = async <T,>(run: (api: HivoApiClient, wid: string) => Promise<T>): Promise<T> => {
    const api = store.getApi();
    const wid = store.getState().workspace_id;
    if (!api || !wid) throw new Error("Select a workspace first.");
    return run(api, wid);
  };

  const addRule = (text: string) => withApi(async (api, wid) => {
    const title = text.length > 60 ? `${text.slice(0, 57)}…` : text;
    await api.addUserMemory(wid, { title, content: text, kind: "user_decision" });
    reloadMemory();
  });
  const deleteMemory = (memoryId: string) => withApi(async (api, wid) => {
    await api.deleteMemory(wid, memoryId);
    reloadMemory();
  });
  const clearMemory = () => withApi(async (api, wid) => {
    await api.clearMemory(wid);
    actions.setSettingsModalOpen("memory");
    reloadMemory();
  });

  return (
    <div className="studio-shell" data-testid="studio-shell">
      <style>{APP_CSS}</style>
      <ProjectSidebar />
      <main className="studio-main" aria-label="Mini Hivo Studio">
        <header className="studio-toolbar" role="toolbar" aria-label="Run and workspace commands">
          <div className="studio-title">
            <strong dir="auto">{state.workspace?.name ?? "Mini Hivo Studio"}</strong>
            <span className="studio-run-status" role="status" data-status={state.runStatus}>{state.runStatus.replace(/_/g, " ")}</span>
          </div>
          <div className="studio-tools">{toolbarButtons}</div>
        </header>
        {state.error ? (
          <div className="studio-error" role="alert">
            <span dir="auto">{state.error}</span>
            <button type="button" className="studio-tool" onClick={actions.clearError}>Dismiss</button>
          </div>
        ) : null}
        <ThreadFeed
          messages={state.messages}
          streamingDraft={state.streamingDraft}
          stepRationale={state.stepRationale}
          hasActiveWorkspace={workspaceId !== null}
          onQuickAction={(prompt) => setDraft(prompt)}
          onOpenFile={openFile}
        />
        <FileAndDiffDrawer
          key={workspaceId}
          open={bottomOpen}
          tab={drawerTab}
          onTabChange={(tab) => actions.setActiveBottomTab(tab)}
          onClose={() => actions.setActiveBottomTab("Closed")}
          workspaceId={workspaceId}
          files={files}
          selectedPath={fileContent?.path ?? null}
          onSelectPath={selectPath}
          fileContent={fileContent}
          resolvePreviewUrl={resolvePreviewUrl}
          onOpenExternal={(url) => { void openExternalSafe(url); }}
          diffs={diffs}
          verificationStatus={overall}
          checks={state.verifications}
          checkpoints={checkpoints}
          onRollback={(checkpointId) => { void actions.rollbackCheckpoint(checkpointId, true); }}
          pendingRollbackId={state.rollbackPreview?.checkpoint_id ?? null}
        />
        <Composer
          onSubmit={(request) => actions.submitTurn(request)}
          onSlashCommand={(spec) => runCommand(spec.command)}
          onPause={() => runCommand("/pause")}
          onResume={() => runCommand("/resume")}
          onCancel={() => runCommand("/cancel")}
          runStatus={state.runStatus}
          hasActiveWorkspace={workspaceId !== null}
          hasCheckpoint={state.checkpoints.length > 0}
          sendDisabled={workspaceId === null}
          sendDisabledReason="Open a workspace first."
          mode={state.routingMode}
          onModeChange={actions.setRoutingMode}
          approvalPolicy={state.approvalPolicy}
          onApprovalPolicyChange={actions.setApprovalPolicy}
          value={draft}
          onValueChange={setDraft}
        />
      </main>
      <ActivityDrawer
        open={state.rightDrawerOpen}
        tab={state.activeRightTab}
        onTabChange={actions.setActiveRightTab}
        onClose={() => actions.setRightDrawerOpen(false)}
        runId={state.runId}
        runStatus={state.runStatus}
        agents={activityAgents}
        stepRationale={state.stepRationale}
        verificationStatus={overall ?? null}
        plan={displayPlan}
        onEditPlan={editPlan}
        events={state.traceEvents}
        toolExecutions={toolExecutions}
        mutations={state.diffs.map((diff) => ({ path: diff.path, state: diff.state, change_type: diff.change_type }))}
        verificationChecks={state.verifications}
        approvals={state.approvals}
        clarification={clarification}
        onApprove={approveApproval}
        onReject={rejectApproval}
        onClarify={(clarificationId, answers) => {
          const values = Object.values(answers);
          return actions.submitClarification(clarificationId, values.length === 1 ? { answer: values[0], answers } : { answers });
        }}
      />
      <SettingsAndMemoryModal
        open={settingsTab !== null}
        tab={settingsTab ?? "providers"}
        onTabChange={(tab) => actions.setSettingsModalOpen(tab)}
        onClose={() => actions.setSettingsModalOpen(null)}
        onRunDoctor={runDoctor}
        settings={settings}
        onSaveSettings={saveSettings}
        onSaveApiKey={saveKey}
        workspace={state.workspace}
        approvalPolicy={state.approvalPolicy}
        onApprovalPolicyChange={actions.setApprovalPolicy}
        memory={memory}
        onAddMemoryRule={addRule}
        onDeleteMemory={deleteMemory}
        onClearMemory={clearMemory}
        confirmClearMemory={state.confirmClearMemory}
      />
    </div>
  );
}

export interface AppProps {
  /** Supplies a pre-built store (tests); otherwise the provider owns one. */
  store?: StudioStore;
}

export function App({ store }: AppProps = {}): ReactElement {
  return (
    <StudioProvider store={store}>
      <StudioShell />
    </StudioProvider>
  );
}

const APP_CSS = `
:root{color-scheme:light dark;--surface:#ffffff;--surface-2:#f3f4f6;--text:#111827;--muted:#6b7280;--border:#d1d5db;--accent:#2563eb}
@media (prefers-color-scheme:dark){:root{--surface:#14161a;--surface-2:#1c1f26;--text:#e5e7eb;--muted:#9ca3af;--border:#2f343d;--accent:#60a5fa}}
html,body,#root{height:100%;margin:0}
body{background:var(--surface);color:var(--text)}
.studio-shell{display:grid;grid-template-columns:minmax(220px,18rem) minmax(0,1fr);height:100%;background:var(--surface);color:var(--text);font-size:14px}
.studio-main{display:flex;flex-direction:column;min-width:0;min-height:0;height:100%}
.studio-toolbar{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:8px 12px;border-block-end:1px solid var(--border)}
.studio-title{display:flex;align-items:center;gap:10px;min-width:0}
.studio-run-status{padding:1px 8px;border:1px solid var(--border);border-radius:999px;font-size:12px;color:var(--muted);text-transform:capitalize}
.studio-run-status[data-status=running]{color:var(--accent);border-color:var(--accent)}
.studio-run-status[data-status=failed],.studio-run-status[data-status=failed_provider]{color:#dc2626;border-color:#dc2626}
.studio-tools{display:flex;gap:4px;flex-wrap:wrap}
.studio-tool{padding:4px 10px;border:1px solid var(--border);border-radius:6px;background:none;color:inherit;cursor:pointer;font:inherit}
.studio-tool:hover:not(:disabled){background:var(--surface-2)}
.studio-tool:disabled{opacity:.45;cursor:not-allowed}
.studio-tool:focus-visible,.project-sidebar :focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.studio-error{display:flex;gap:8px;align-items:center;justify-content:space-between;padding:6px 12px;background:#dc262618;border-block-end:1px solid #dc2626;color:inherit}
.project-sidebar{display:flex;flex-direction:column;min-height:0;background:var(--surface-2);border-inline-end:1px solid var(--border);overflow:hidden}
.project-sidebar button,.project-sidebar input{font:inherit;color:inherit}
.sidebar-top,.sidebar-bottom{display:flex;flex-direction:column;gap:6px;padding:10px}
.sidebar-section{flex:1;min-height:0;overflow:auto;padding:0 10px}
.sidebar-section-header{display:flex;align-items:center;justify-content:space-between}
.sidebar-section-header h2{margin:6px 0;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.sidebar-link,.sidebar-settings,.project-group-main,.project-session-main,.archive-session-main{display:flex;align-items:center;gap:8px;width:100%;padding:6px 8px;border:0;border-radius:6px;background:none;cursor:pointer;text-align:start}
.sidebar-link:hover:not(:disabled),.sidebar-settings:hover,.project-group-main:hover,.project-session-main:hover,.archive-session-main:hover{background:var(--surface)}
.sidebar-link:disabled{opacity:.5;cursor:not-allowed}
.workspace-open-row{display:flex;gap:4px}
.workspace-open-row input{flex:1;min-width:0;padding:5px 8px;border:1px solid var(--border);border-radius:6px;background:var(--surface)}
.workspace-path-submit{padding:4px 8px;border:1px solid var(--accent);border-radius:6px;background:none;cursor:pointer}
.frame-icon-button{display:inline-grid;place-items:center;padding:4px;border:0;border-radius:6px;background:none;cursor:pointer}
.frame-icon-button:hover{background:var(--surface)}
.project-group{margin-block-end:6px}
.project-group-header,.project-session-item{display:flex;align-items:center;gap:2px}
.project-group-main{flex:1;min-width:0}
.project-group-title,.project-session-title{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.project-session-list{list-style:none;margin:0;padding:0 0 0 14px}
.project-session-main{flex:1;min-width:0}
.active-session-item .project-session-main{background:var(--surface);font-weight:600}
.project-run-badge{display:inline-flex;align-items:center;gap:4px;font-size:12px;color:var(--accent)}
.connection-dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--muted)}
.sidebar-connection{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--muted)}
.sidebar-connection[data-status=connected] .connection-dot{background:#16a34a}
.sidebar-connection[data-status=error] .connection-dot{background:#dc2626}
.sidebar-empty,.project-unavailable{margin:4px 8px;color:var(--muted);font-size:12px}
.sidebar-error{margin:0;color:#dc2626;font-size:12px}
.archive-panel{display:flex;flex-direction:column;gap:2px;max-height:30vh;overflow:auto}
.archive-session-main span{display:flex;flex-direction:column;flex:1;min-width:0}
@media (max-width:760px){.studio-shell{grid-template-columns:1fr}.project-sidebar{display:none}}
`;

export default App;
