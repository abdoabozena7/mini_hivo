import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactElement } from "react";
import { APPROVAL_POLICIES } from "../../protocol/types";
import type { ApprovalPolicy, ProjectMemoryEntry, WorkspaceRecord } from "../../protocol/types";

export type SettingsTab = "providers" | "doctor" | "memory";

export const CLOUD_PRESETS = ["openai", "groq", "nvidia", "openrouter", "cerebras", "gemini", "deepseek", "local_only"] as const;
export type CloudPreset = (typeof CLOUD_PRESETS)[number];

export const WORKER_MODELS = ["qwen2.5-coder:3b", "qwen3.5:2b-q4_K_M"] as const;

export interface StudioModelSettings {
  cloud_preset: CloudPreset | null;
  cloud_model?: string;
  cloud_configured?: boolean;
  ollama_base_url: string;
  worker_model: string;
  /** Presets whose key is already stored in the vault. The key itself is never sent to the UI. */
  keys_saved?: readonly CloudPreset[];
}

export type StudioModelSettingsUpdate = Pick<StudioModelSettings, "ollama_base_url" | "worker_model"> & { cloud_preset: CloudPreset };

export type ProbeStatus = "ok" | "warn" | "error" | "unconfigured";

export interface DoctorProbe {
  status: string;
  detail?: string | null;
  provider?: string | null;
  base_url?: string | null;
  models?: readonly string[];
}

export interface DoctorReport {
  cloud_planner: DoctorProbe;
  ollama: DoctorProbe;
  docker: DoctorProbe;
  chromium: DoctorProbe;
  checked_at?: string;
}

export interface SettingsAndMemoryModalProps {
  open: boolean;
  tab: SettingsTab;
  onTabChange: (tab: SettingsTab) => void;
  onClose: () => void;
  /** Runs the live GET /api/doctor probe. */
  onRunDoctor: () => Promise<DoctorReport>;
  settings: StudioModelSettings;
  onSaveSettings: (settings: StudioModelSettingsUpdate) => Promise<void> | void;
  /** Stores the key in the secure vault; the component clears its copy right after the call. */
  onSaveApiKey: (preset: CloudPreset, apiKey: string) => Promise<void> | void;
  onDeleteApiKey?: (preset: CloudPreset) => Promise<void> | void;
  workspace: WorkspaceRecord | null;
  approvalPolicy: ApprovalPolicy;
  onApprovalPolicyChange: (policy: ApprovalPolicy) => void;
  memory: readonly ProjectMemoryEntry[];
  onAddMemoryRule: (text: string) => Promise<void> | void;
  onDeleteMemory: (memoryId: string) => Promise<void> | void;
  onClearMemory: () => Promise<void> | void;
  /** Opens the memory tab directly in the clear-memory confirmation (/clear-memory). */
  confirmClearMemory?: boolean;
}

const PRESET_LABEL: Record<CloudPreset, string> = {
  openai: "OpenAI",
  groq: "Groq",
  nvidia: "NVIDIA",
  openrouter: "OpenRouter",
  cerebras: "Cerebras",
  gemini: "Gemini",
  deepseek: "DeepSeek",
  local_only: "Local-only (Ollama, no cloud key)",
};

const POLICY_LABEL: Record<ApprovalPolicy, { title: string; hint: string }> = {
  auto_safe: { title: "Auto (safe actions)", hint: "Safe in-workspace edits run automatically; installs, deletes and scope expansion ask first." },
  plan_approval: { title: "Approve plan first", hint: "Every plan needs your approval before files change." },
  autopilot: { title: "Autopilot", hint: "Runs without prompts inside the workspace fence. Destructive and out-of-scope actions are still blocked." },
};

export function probeTone(status: string): ProbeStatus {
  const s = status.toLowerCase();
  if (["ok", "ready", "available", "connected", "pass", "passed", "healthy"].includes(s)) return "ok";
  if (["unconfigured", "not_configured", "missing_key", "disabled", "skipped"].includes(s)) return "unconfigured";
  if (["warn", "warning", "degraded", "partial"].includes(s)) return "warn";
  return "error";
}

const TONE_TEXT: Record<ProbeStatus, string> = {
  ok: "Ready",
  warn: "Needs attention",
  error: "Unavailable",
  unconfigured: "Not configured",
};

function doctorAction(key: keyof Omit<DoctorReport, "checked_at">, tone: ProbeStatus, localOnly: boolean): string | null {
  if (tone === "ok") return null;
  switch (key) {
    case "cloud_planner":
      return localOnly
        ? "Local-only mode is selected; no cloud key is needed."
        : "Open Models & Access, choose a provider and save its API key, or switch to Local-only.";
    case "ollama":
      return "Start Ollama (ollama serve), check the base URL, then pull a worker model: ollama pull qwen2.5-coder:3b.";
    case "docker":
      return "Start Docker Desktop. Without it, code runs are not isolated and behavioral verification cannot run.";
    case "chromium":
      return "Install or repair the Chromium verifier. Without it web apps are reported as verification_unavailable, never as passed.";
  }
}

const PROBE_TITLES: Record<keyof Omit<DoctorReport, "checked_at">, string> = {
  cloud_planner: "Cloud planner connection",
  ollama: "Local Ollama worker",
  docker: "Docker isolation",
  chromium: "Chromium browser verifier",
};

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

type ProbeKey = keyof Omit<DoctorReport, "checked_at">;

const PROBE_ALIASES: Record<ProbeKey, RegExp> = {
  cloud_planner: /cloud|planner|orchestrator|provider/i,
  ollama: /ollama|local|worker/i,
  docker: /docker|isolation|sandbox/i,
  chromium: /chromium|browser|playwright|verifier/i,
};

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

function toProbe(value: unknown): DoctorProbe | null {
  const rec = asRecord(value);
  if (!rec) return null;
  const rawStatus = rec.status ?? (rec.available === true ? "ok" : rec.available === false ? "error" : rec.ok === true ? "ok" : rec.ok === false ? "error" : undefined);
  if (typeof rawStatus !== "string") return null;
  const models = Array.isArray(rec.models) ? rec.models.map((m) => (typeof m === "string" ? m : asRecord(m)?.name)).filter((m): m is string => typeof m === "string") : undefined;
  const text = [rec.detail, rec.summary, rec.message].find((v): v is string => typeof v === "string");
  return { status: rawStatus, detail: text ?? null, provider: typeof rec.provider === "string" ? rec.provider : null, base_url: typeof rec.base_url === "string" ? rec.base_url : null, models };
}

/** Maps the runtime's /api/doctor payload (named probes or a `checks` list) to the four probes shown in the UI. */
export function normalizeDoctorReport(raw: unknown): DoctorReport {
  const root = asRecord(raw) ?? {};
  const checks = Array.isArray(root.checks) ? root.checks : [];
  const missing: DoctorProbe = { status: "warn", detail: "The runtime did not report this check." };
  const result = {} as Record<ProbeKey, DoctorProbe>;
  for (const key of Object.keys(PROBE_ALIASES) as ProbeKey[]) {
    let probe = toProbe(root[key]);
    if (!probe) {
      const match = checks.find((c) => {
        const name = asRecord(c)?.name;
        return typeof name === "string" && PROBE_ALIASES[key].test(name);
      });
      probe = toProbe(match);
      const rec = asRecord(match);
      if (probe && rec && key === "ollama" && !probe.models) {
        probe.models = Array.isArray(rec.models) ? rec.models.filter((m): m is string => typeof m === "string") : undefined;
      }
    }
    result[key] = probe ?? missing;
  }
  return { ...result, checked_at: typeof root.checked_at === "string" ? root.checked_at : new Date().toISOString() };
}

function DoctorPanel(props: Pick<SettingsAndMemoryModalProps, "onRunDoctor" | "settings">): ReactElement {
  const { onRunDoctor, settings } = props;
  const [report, setReport] = useState<DoctorReport | null>(null);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const requestId = useRef(0);

  const run = useCallback(async () => {
    const id = ++requestId.current;
    setRunning(true);
    setError(null);
    try {
      const next = await onRunDoctor();
      if (id === requestId.current) setReport(next);
    } catch (err) {
      if (id === requestId.current) setError(errorMessage(err));
    } finally {
      if (id === requestId.current) setRunning(false);
    }
  }, [onRunDoctor]);

  useEffect(() => {
    void run();
    return () => {
      requestId.current += 1;
    };
  }, [run]);

  const keys = ["cloud_planner", "ollama", "docker", "chromium"] as const;
  return (
    <div className="smm-panel">
      <div className="smm-row">
        <p className="smm-muted">Live checks of this machine. Run before your first task.</p>
        <button type="button" className="smm-btn" onClick={() => void run()} disabled={running}>
          {running ? "Checking…" : "Run checks again"}
        </button>
      </div>
      {error ? <p className="smm-error" role="alert">Diagnostics failed: {error}</p> : null}
      {running && !report ? <p role="status">Running checks…</p> : null}
      {report ? (
        <ul className="smm-probes">
          {keys.map((key) => {
            const probe = report[key];
            const tone = probeTone(probe.status);
            const action = doctorAction(key, tone, settings.cloud_preset === "local_only");
            return (
              <li key={key} className="smm-probe">
                <div className="smm-row">
                  <strong>{PROBE_TITLES[key]}</strong>
                  <span className={`smm-badge smm-tone-${tone}`}>{TONE_TEXT[tone]}</span>
                </div>
                {probe.detail ? <p className="smm-muted" dir="auto">{probe.detail}</p> : null}
                {key === "ollama" ? (
                  <p className="smm-muted">
                    Installed models: {probe.models && probe.models.length > 0 ? probe.models.join(", ") : "none detected"}
                  </p>
                ) : null}
                {action ? <p className="smm-action">{action}</p> : null}
              </li>
            );
          })}
        </ul>
      ) : null}
      {report?.checked_at ? <p className="smm-muted">Checked {new Date(report.checked_at).toLocaleString()}</p> : null}
    </div>
  );
}

function ModelsPanel(props: SettingsAndMemoryModalProps): ReactElement {
  const { settings, onSaveSettings, onSaveApiKey, onDeleteApiKey, workspace, approvalPolicy, onApprovalPolicyChange } = props;
  const [preset, setPreset] = useState(settings.cloud_preset);
  const [baseUrl, setBaseUrl] = useState(settings.ollama_base_url);
  const [workerModel, setWorkerModel] = useState(settings.worker_model);
  const [apiKey, setApiKey] = useState("");
  const [status, setStatus] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setPreset(settings.cloud_preset);
    setBaseUrl(settings.ollama_base_url);
    setWorkerModel(settings.worker_model);
  }, [settings.cloud_preset, settings.ollama_base_url, settings.worker_model]);

  const localOnly = preset === "local_only";
  const currentPreset = preset !== null && preset === settings.cloud_preset;
  const keySaved = preset !== null && !localOnly && (settings.keys_saved ?? []).includes(preset);
  const keyStatus = keySaved ? "saved in vault" : currentPreset && settings.cloud_configured ? "configured in runtime" : null;
  const secretConfigured = keyStatus !== null;
  const urlValid = (() => {
    try {
      const url = new URL(baseUrl);
      return url.protocol === "http:" || url.protocol === "https:";
    } catch {
      return false;
    }
  })();

  const save = async () => {
    if (preset === null) return;
    setBusy(true);
    setStatus(null);
    try {
      const ollama_base_url = baseUrl.trim().replace(/^http:\/\/localhost(?=:\d+(?:[/?#]|$))/i, "http://127.0.0.1");
      await onSaveSettings({ cloud_preset: preset, ollama_base_url, worker_model: workerModel.trim() });
      setStatus("Settings saved.");
    } catch (err) {
      setStatus(`Could not save settings: ${errorMessage(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const saveKey = async () => {
    const value = apiKey.trim();
    if (!value || preset === null || localOnly) return;
    setBusy(true);
    setStatus(null);
    // The secret leaves component state before the vault call resolves.
    setApiKey("");
    try {
      await onSaveApiKey(preset, value);
      setStatus(`${PRESET_LABEL[preset]} key saved to the secure vault.`);
    } catch (err) {
      setStatus(`Could not save key: ${errorMessage(err)}`);
    } finally {
      setBusy(false);
    }
  };

  const clearKey = async () => {
    if (!onDeleteApiKey || !preset || localOnly || !keySaved || busy) return;
    setBusy(true);
    setStatus(null);
    setApiKey("");
    try {
      await onDeleteApiKey(preset);
      setStatus(`${PRESET_LABEL[preset]} key cleared from the secure vault.`);
    } catch (err) {
      setStatus(`Could not clear key: ${errorMessage(err)}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="smm-panel">
      <section>
        <h3 className="smm-h3">Cloud orchestrator</h3>
        <label className="smm-field">
          <span>Provider preset</span>
          <select value={preset ?? ""} onChange={(event) => setPreset(event.target.value as CloudPreset)}>
            {preset === null ? <option value="" disabled>Unknown provider</option> : null}
            {CLOUD_PRESETS.map((p) => (
              <option key={p} value={p}>{PRESET_LABEL[p]}</option>
            ))}
          </select>
        </label>
        {preset === null ? (
          <p className="smm-muted">The runtime has not reported a recognized cloud planner preset.</p>
        ) : localOnly ? (
          <p className="smm-muted">Local-only routes planning to Ollama without a cloud provider or API key.</p>
        ) : (
          <>
            {currentPreset && settings.cloud_model ? (
              <p className="smm-muted">Model: <code dir="ltr" style={{ overflowWrap: "anywhere" }}>{settings.cloud_model}</code></p>
            ) : null}
            <label className="smm-field">
              <span>API key <span className={`smm-badge ${keyStatus ? "smm-tone-ok" : "smm-tone-unconfigured"}`}>{keyStatus ?? "not set"}</span></span>
              <input
                type="password"
                value={apiKey}
                autoComplete="off"
                spellCheck={false}
                placeholder={keySaved ? "Enter a new key to replace the saved one" : "Paste key"}
                onChange={(event) => setApiKey(event.target.value)}
              />
            </label>
            <div className="smm-row">
              <button type="button" className="smm-btn" disabled={busy || apiKey.trim() === ""} onClick={() => void saveKey()}>
                Save key to vault
              </button>
              {keySaved && onDeleteApiKey && (
                <button type="button" className="smm-btn smm-btn-danger" disabled={busy} onClick={() => void clearKey()}>
                  Clear saved key
                </button>
              )}
            </div>
            <p className="smm-muted">Stored in the OS secure vault and never shown again.</p>
          </>
        )}
      </section>

      <section>
        <h3 className="smm-h3">Local Ollama worker</h3>
        <label className="smm-field">
          <span>Base URL</span>
          <input type="url" dir="ltr" value={baseUrl} onChange={(event) => setBaseUrl(event.target.value)} aria-invalid={!urlValid} />
        </label>
        {!urlValid ? <p className="smm-error" role="alert">Enter a valid http(s) URL, e.g. http://127.0.0.1:11434.</p> : null}
        <label className="smm-field">
          <span>Worker model</span>
          <input type="text" dir="ltr" list="smm-worker-models" value={workerModel} onChange={(event) => setWorkerModel(event.target.value)} />
          <datalist id="smm-worker-models">
            {WORKER_MODELS.map((m) => (
              <option key={m} value={m} />
            ))}
          </datalist>
        </label>
        <button type="button" className="smm-btn smm-btn-primary" disabled={busy || preset === null || !urlValid || workerModel.trim() === ""} onClick={() => void save()}>
          Save model settings
        </button>
        {status ? <p role="status" className="smm-muted">{status}</p> : null}
      </section>

      <section>
        <h3 className="smm-h3">Workspace access</h3>
        {workspace ? (
          <>
            <p>
              Path fence: writes are limited to <code dir="ltr">{workspace.path}</code>
              {!workspace.available ? " (currently unavailable)" : ""}.
            </p>
            <label className="smm-field">
              <span>Approval policy</span>
              <select value={approvalPolicy} onChange={(event) => onApprovalPolicyChange(event.target.value as ApprovalPolicy)}>
                {APPROVAL_POLICIES.map((p) => (
                  <option key={p} value={p}>{POLICY_LABEL[p].title}</option>
                ))}
              </select>
            </label>
            <p className="smm-muted">{POLICY_LABEL[approvalPolicy].hint}</p>
          </>
        ) : (
          <p className="smm-muted">Select a workspace to review its access fence and approval policy.</p>
        )}
      </section>
    </div>
  );
}

function MemoryPanel(props: SettingsAndMemoryModalProps): ReactElement {
  const { workspace, memory, onAddMemoryRule, onDeleteMemory, onClearMemory, confirmClearMemory } = props;
  const [rule, setRule] = useState("");
  const [confirmingClear, setConfirmingClear] = useState(Boolean(confirmClearMemory));
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setConfirmingClear(Boolean(confirmClearMemory));
  }, [confirmClearMemory, workspace?.workspace_id]);

  if (!workspace) {
    return <div className="smm-panel"><p className="smm-muted">Select a workspace to see its project memory.</p></div>;
  }

  const entries = memory.filter((entry) => entry.workspace_id === workspace.workspace_id);

  const guard = async (action: () => Promise<void> | void) => {
    setError(null);
    try {
      await action();
    } catch (err) {
      setError(errorMessage(err));
    }
  };

  const add = () => {
    const text = rule.trim();
    if (!text) return;
    void guard(async () => {
      await onAddMemoryRule(text);
      setRule("");
    });
  };

  return (
    <div className="smm-panel">
      <p className="smm-muted">
        Memory for <strong dir="auto">{workspace.name}</strong>. Facts are kept only while their source file is unchanged.
      </p>
      <div className="smm-field">
        <label htmlFor="smm-rule">Add a project rule</label>
        <textarea id="smm-rule" rows={2} dir="auto" value={rule} onChange={(event) => setRule(event.target.value)} placeholder="e.g. Always use RTL layout for Arabic UIs" />
        <button type="button" className="smm-btn smm-btn-primary" disabled={rule.trim() === ""} onClick={add}>Add rule</button>
      </div>
      {error ? <p className="smm-error" role="alert">{error}</p> : null}
      {entries.length === 0 ? (
        <p className="smm-muted">No project memory yet.</p>
      ) : (
        <ul className="smm-memory">
          {entries.map((entry) => (
            <li key={entry.memory_id} className="smm-mem-item">
              <div className="smm-row">
                <strong dir="auto">{entry.title}</strong>
                <span className="smm-badges">
                  <span className="smm-badge">{entry.source_type === "user_decision" || entry.kind === "user_decision" ? "user_decision" : entry.verified ? "verified fact" : entry.kind}</span>
                  <span className={`smm-badge ${entry.stale ? "smm-tone-warn" : "smm-tone-ok"}`}>
                    {entry.stale ? "Invalidated / Stale" : "Active"}
                  </span>
                </span>
              </div>
              <p dir="auto" className="smm-mem-content">{entry.content}</p>
              {entry.source_path ? (
                <p className="smm-muted">
                  Source <code dir="ltr">{entry.source_path}</code>
                  {entry.source_sha256 ? <> @ <code dir="ltr">{entry.source_sha256.slice(0, 12)}</code></> : null}
                  {entry.stale ? " — the source changed since this was recorded; it is not used until re-verified." : ""}
                </p>
              ) : null}
              <button type="button" className="smm-btn" onClick={() => void guard(() => onDeleteMemory(entry.memory_id))} aria-label={`Delete memory: ${entry.title}`}>
                Delete
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="smm-clear">
        {!confirmingClear ? (
          <button type="button" className="smm-btn smm-btn-danger" disabled={entries.length === 0} onClick={() => setConfirmingClear(true)}>
            Clear project memory…
          </button>
        ) : (
          <div className="smm-confirm" role="alertdialog" aria-label="Confirm clearing project memory">
            <p>Remove all {entries.length} memory item{entries.length === 1 ? "" : "s"} for “{workspace.name}”? This cannot be undone.</p>
            <span className="smm-row">
              <button
                type="button"
                className="smm-btn smm-btn-danger"
                onClick={() => void guard(async () => {
                  await onClearMemory();
                  setConfirmingClear(false);
                })}
              >
                Clear memory
              </button>
              <button type="button" className="smm-btn" onClick={() => setConfirmingClear(false)}>Cancel</button>
            </span>
          </div>
        )}
      </div>
    </div>
  );
}

const STYLES = `
.smm-backdrop{position:fixed;inset:0;background:#0006;display:flex;align-items:center;justify-content:center;z-index:50}
.smm-dialog{width:min(720px,96vw);max-height:90vh;display:flex;flex-direction:column;background:var(--surface,Canvas);color:var(--text,CanvasText);border:1px solid var(--border,#8886);border-radius:10px;box-shadow:0 12px 40px #0006;font-size:13px}
.smm-head{display:flex;align-items:center;gap:8px;padding:10px 14px;border-block-end:1px solid var(--border,#8884)}
.smm-head h2{margin:0;font-size:15px;flex:1}
.smm-tabs{display:flex;gap:4px;padding:6px 14px;border-block-end:1px solid var(--border,#8884)}
.smm-tab{padding:4px 12px;border:1px solid transparent;border-radius:6px;background:none;color:inherit;cursor:pointer}
.smm-tab[aria-selected=true]{border-color:var(--accent,#3b82f6);background:#3b82f622}
.smm-body{padding:14px;overflow:auto}
.smm-panel{display:flex;flex-direction:column;gap:14px}
.smm-row{display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.smm-h3{margin:0 0 6px;font-size:13px}
.smm-field{display:flex;flex-direction:column;gap:4px;margin-block-end:8px}
.smm-field input,.smm-field select,.smm-field textarea{padding:5px 8px;background:var(--surface,Canvas);color:inherit;border:1px solid var(--border,#8886);border-radius:6px}
.smm-btn{padding:4px 12px;border:1px solid var(--border,#8886);border-radius:6px;background:none;color:inherit;cursor:pointer;align-self:flex-start}
.smm-btn:hover:not(:disabled){background:#8882}
.smm-btn:disabled{opacity:.5;cursor:not-allowed}
.smm-btn-primary{border-color:var(--accent,#3b82f6);color:var(--accent,#3b82f6)}
.smm-btn-danger{border-color:#dc2626;color:#dc2626}
.smm-btn:focus-visible,.smm-tab:focus-visible,.smm-field input:focus-visible,.smm-field select:focus-visible,.smm-field textarea:focus-visible{outline:2px solid var(--accent,#3b82f6);outline-offset:1px}
.smm-muted{margin:0;opacity:.75}
.smm-error{margin:0;color:#dc2626}
.smm-action{margin:4px 0 0;padding:4px 8px;border-radius:6px;background:#f59e0b22;border:1px solid #f59e0b}
.smm-probes,.smm-memory{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:8px}
.smm-probe,.smm-mem-item{border:1px solid var(--border,#8884);border-radius:8px;padding:8px 10px;display:flex;flex-direction:column;gap:4px}
.smm-badge{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11px;border:1px solid currentColor;white-space:nowrap}
.smm-badges{display:inline-flex;gap:6px}
.smm-tone-ok{color:#15803d}.smm-tone-warn{color:#b45309}.smm-tone-error{color:#dc2626}.smm-tone-unconfigured{color:#6b7280}
.smm-mem-content{margin:0;white-space:pre-wrap}
.smm-clear{border-block-start:1px solid var(--border,#8884);padding-block-start:10px}
.smm-confirm{display:flex;flex-direction:column;gap:6px;padding:8px;border:1px solid #dc2626;border-radius:6px}
`;

const TAB_LABEL: Record<SettingsTab, string> = {
  doctor: "Diagnostics",
  providers: "Models & Access",
  memory: "Project Memory",
};

export function SettingsAndMemoryModal(props: SettingsAndMemoryModalProps): ReactElement | null {
  const { open, tab, onTabChange, onClose } = props;
  const dialogRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return undefined;
    const previous = document.activeElement as HTMLElement | null;
    dialogRef.current?.querySelector<HTMLElement>("[role=tab][aria-selected=true]")?.focus();
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
        return;
      }
      if (event.key === "Tab" && dialogRef.current) {
        const focusable = dialogRef.current.querySelectorAll<HTMLElement>(
          "button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[href]",
        );
        if (focusable.length === 0) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      previous?.focus?.();
    };
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div className="smm-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <style>{STYLES}</style>
      <div ref={dialogRef} className="smm-dialog" role="dialog" aria-modal="true" aria-labelledby="smm-title">
        <div className="smm-head">
          <h2 id="smm-title">Settings & Project Memory</h2>
          <button type="button" className="smm-btn" onClick={onClose} aria-label="Close settings">✕</button>
        </div>
        <div className="smm-tabs" role="tablist" aria-label="Settings sections">
          {(Object.keys(TAB_LABEL) as SettingsTab[]).map((id) => (
            <button key={id} type="button" role="tab" id={`smm-tab-${id}`} aria-selected={tab === id} aria-controls="smm-panel" className="smm-tab" onClick={() => onTabChange(id)}>
              {TAB_LABEL[id]}
            </button>
          ))}
        </div>
        <div className="smm-body" id="smm-panel" role="tabpanel" aria-labelledby={`smm-tab-${tab}`}>
          {tab === "doctor" ? <DoctorPanel onRunDoctor={props.onRunDoctor} settings={props.settings} /> : null}
          {tab === "providers" ? <ModelsPanel {...props} /> : null}
          {tab === "memory" ? <MemoryPanel {...props} /> : null}
        </div>
      </div>
    </div>
  );
}

export default SettingsAndMemoryModal;
