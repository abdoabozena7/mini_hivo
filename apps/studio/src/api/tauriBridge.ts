export interface RuntimeConnection {
  baseUrl: string;
  authToken: string;
  protocolVersion?: string;
  pid?: number;
  startedAt?: string;
}

interface ConnectionWire {
  baseUrl?: string;
  base_url?: string;
  apiUrl?: string;
  api_url?: string;
  url?: string;
  port?: number;
  authToken?: string;
  auth_token?: string;
  token?: string;
  protocolVersion?: string;
  protocol_version?: string;
  pid?: number;
  startedAt?: string;
  started_at?: string;
}

export interface ProviderSecretStatus {
  configured: boolean;
  available: boolean;
}

declare global {
  interface Window {
    __HIVO_BOOTSTRAP__?: ConnectionWire;
  }
}

// Web-mode bootstrap storage. The launcher's single-use ticket is consumed on the first page load, so the
// exchanged connection is kept for the lifetime of this tab to survive a reload. The live key is written by the
// live-model harness; the web key is written here.
const LIVE_BOOTSTRAP_KEY = "hivo-live-bootstrap";
const WEB_BOOTSTRAP_KEY = "hivo-web-bootstrap";

export function isTauriRuntime(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

/** True only inside the native Tauri window; web storage must never supply a connection there. */
export function isTauriDesktop(): boolean {
  return isTauriRuntime();
}

async function invokeNative<T>(command: string, args?: Record<string, unknown>): Promise<T> {
  const { invoke } = await import("@tauri-apps/api/core");
  return invoke<T>(command, args);
}

export function normalizeRuntimeUrl(value: string): string {
  const url = new URL(value);
  if (
    (url.protocol !== "http:" && url.protocol !== "https:") ||
    !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname) ||
    url.username || url.password || url.search || url.hash
  ) {
    throw new Error("Studio requires a local HTTP(S) runtime URL.");
  }
  return url.href.replace(/\/+$/, "");
}

function wireBaseUrl(wire: ConnectionWire): string | undefined {
  return wire.baseUrl ?? wire.base_url ?? wire.apiUrl ?? wire.api_url ?? wire.url ??
    (wire.port ? `http://127.0.0.1:${wire.port}` : undefined);
}

function wireAuthToken(wire: ConnectionWire): string {
  return wire.authToken ?? wire.auth_token ?? wire.token ?? "";
}

function isWire(value: unknown): value is ConnectionWire {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** Reads one stored connection; blocked storage, corrupt JSON, a missing token or a non-loopback URL count as absent. */
function storedBootstrap(key: string): ConnectionWire | null {
  try {
    const parsed: unknown = JSON.parse(window.sessionStorage.getItem(key) ?? "null");
    if (!isWire(parsed)) return null;
    const baseUrl = wireBaseUrl(parsed);
    if (!baseUrl || !wireAuthToken(parsed)) return null;
    normalizeRuntimeUrl(baseUrl);
    return parsed;
  } catch {
    return null;
  }
}

// Precedence: the page-injected bootstrap, then the live-harness handshake, then this module's own cache.
function resolveWebBootstrap(): { wire: ConnectionWire; injected: boolean } {
  if (typeof window === "undefined") return { wire: {}, injected: false };
  const injected = isWire(window.__HIVO_BOOTSTRAP__) ? window.__HIVO_BOOTSTRAP__ : undefined;
  if (injected && wireBaseUrl(injected)) return { wire: injected, injected: true };
  for (const key of [LIVE_BOOTSTRAP_KEY, WEB_BOOTSTRAP_KEY]) {
    const stored = storedBootstrap(key);
    if (stored) return { wire: stored, injected: false };
  }
  return { wire: injected ?? {}, injected: false };
}

function cacheWebBootstrap(connection: RuntimeConnection): void {
  if (!connection.authToken) return;
  try {
    window.sessionStorage.setItem(WEB_BOOTSTRAP_KEY, JSON.stringify({
      baseUrl: connection.baseUrl,
      authToken: connection.authToken,
      protocolVersion: connection.protocolVersion,
      pid: connection.pid,
    }));
  } catch {
    // Storage is optional; a reload then needs a fresh launch.
  }
}

/** Drops the cached web connection, for example after the runtime rejected its token. */
export function forgetWebBootstrap(): void {
  if (isTauriDesktop() || typeof window === "undefined") return;
  try {
    window.sessionStorage.removeItem(WEB_BOOTSTRAP_KEY);
  } catch {
    // Storage is optional.
  }
}

export async function getRuntimeConnection(): Promise<RuntimeConnection> {
  const native = isTauriDesktop();
  const web = native ? null : resolveWebBootstrap();
  const wire = web ? web.wire : await invokeNative<ConnectionWire>("get_runtime_connection");
  const baseUrl = wireBaseUrl(wire);
  const authToken = wireAuthToken(wire);
  if (native && (!baseUrl || !authToken)) {
    throw new Error("The desktop runtime returned an incomplete connection.");
  }
  const connection: RuntimeConnection = {
    baseUrl: normalizeRuntimeUrl(baseUrl ?? import.meta.env?.VITE_HIVO_API_URL ?? "http://127.0.0.1:4317"),
    authToken,
    protocolVersion: wire.protocolVersion ?? wire.protocol_version,
    pid: wire.pid,
    startedAt: wire.startedAt ?? wire.started_at,
  };
  if (web?.injected) cacheWebBootstrap(connection);
  return connection;
}

export const WORKSPACE_PATH_EXAMPLE = "C:\\workspace\\my-project";

let webFolderPicker: Promise<string | null> | null = null;

function pickFolderInBrowser(initialPath: string): Promise<string | null> {
  if (webFolderPicker) return webFolderPicker;
  if (typeof document === "undefined") return Promise.resolve(null);

  webFolderPicker = new Promise<string | null>((resolve) => {
    const priorFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = document.createElement("dialog");
    dialog.className = "workspace-path-dialog studio-dialog";
    dialog.setAttribute("aria-labelledby", "workspace-path-heading");
    const form = document.createElement("form");
    const heading = document.createElement("h2");
    heading.id = "workspace-path-heading";
    heading.textContent = "Open workspace";
    const hint = document.createElement("p");
    hint.id = "workspace-path-hint";
    hint.textContent = "Enter a folder path on the machine running Mini Hivo.";
    const label = document.createElement("label");
    label.textContent = "Folder path";
    const field = document.createElement("input");
    field.type = "text";
    field.dir = "ltr";
    field.required = true;
    field.autocomplete = "off";
    field.spellcheck = false;
    field.placeholder = WORKSPACE_PATH_EXAMPLE;
    field.value = initialPath;
    field.setAttribute("aria-describedby", hint.id);
    label.append(field);

    const actions = document.createElement("div");
    actions.className = "dialog-actions";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.textContent = "Cancel";
    const submit = document.createElement("button");
    submit.type = "submit";
    submit.className = "primary-button";
    submit.textContent = "Open workspace";
    actions.append(cancel, submit);
    form.append(heading, hint, label, actions);
    dialog.append(form);

    let settled = false;
    const finish = (path: string | null) => {
      if (settled) return;
      settled = true;
      if (typeof dialog.close === "function" && dialog.open) dialog.close();
      dialog.remove();
      priorFocus?.focus();
      resolve(path);
    };
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const path = field.value.trim();
      if (path) finish(path);
      else field.focus();
    });
    cancel.addEventListener("click", () => finish(null));
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      finish(null);
    });
    dialog.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        finish(null);
      }
    });
    document.body.append(dialog);
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    field.focus();
  }).finally(() => { webFolderPicker = null; });
  return webFolderPicker;
}

export async function pickWorkspaceFolder(initialPath = ""): Promise<string | null> {
  if (!isTauriRuntime()) return pickFolderInBrowser(initialPath);
  const result = await invokeNative<string | { path: string } | null>("pick_workspace_folder");
  return typeof result === "string" ? result : result?.path ?? null;
}

function requireNativeSecrets(): void {
  if (!isTauriRuntime()) throw new Error("Provider secrets can only be changed in the desktop app.");
}

interface SecretUpdate {
  provider: string;
  configured: boolean;
  synced: boolean;
}

export async function saveProviderSecret(provider: string, apiKey: string): Promise<SecretUpdate> {
  requireNativeSecrets();
  return invokeNative("save_provider_secret", { provider, apiKey });
}

export function getProviderSecretStatus(): Promise<Record<string, boolean>>;
export function getProviderSecretStatus(provider: string): Promise<ProviderSecretStatus>;
export async function getProviderSecretStatus(provider?: string): Promise<ProviderSecretStatus | Record<string, boolean>> {
  const available = isTauriRuntime();
  const statuses = available ? await invokeNative<Record<string, boolean>>("get_provider_secret_status") : {};
  return provider === undefined ? statuses : { configured: statuses[provider] === true, available };
}

export async function deleteProviderSecret(provider: string): Promise<SecretUpdate> {
  requireNativeSecrets();
  return invokeNative("delete_provider_secret", { provider });
}

export async function openExternalSafe(target: string): Promise<void> {
  if (isTauriRuntime()) {
    await invokeNative("open_external_safe", { target });
    return;
  }
  const url = new URL(target);
  if ((url.protocol !== "https:" && !(url.protocol === "http:" && url.hostname === "127.0.0.1")) ||
      url.username || url.password) {
    throw new Error("Only HTTPS and local preview links without embedded credentials can be opened.");
  }
  if (typeof window !== "undefined") window.open(url.href, "_blank", "noopener,noreferrer");
}

export const isTauri = isTauriRuntime;
export const tauriBridge = {
  getRuntimeConnection, pickWorkspaceFolder, saveProviderSecret,
  getProviderSecretStatus, deleteProviderSecret, openExternalSafe,
  isTauriDesktop, forgetWebBootstrap,
};
