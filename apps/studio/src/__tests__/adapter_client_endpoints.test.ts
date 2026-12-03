import { afterEach, describe, expect, it, vi } from "vitest";
import {
  HivoApiClient, HivoApiError, getActiveHivoClient, getActiveHivoWorkspaceId, requireActiveHivoClient,
  setActiveHivoClient, setActiveHivoWorkspaceId,
} from "../api/client";

const BASE = "http://127.0.0.1:4801";

interface Call {
  url: string;
  method: string;
  body: unknown;
  token: string | null;
}

const reply = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

/** A client whose fetch answers from a queue and records what the runtime would have received. */
function scripted(...responses: Array<Response | Error>) {
  const calls: Call[] = [];
  const queue = [...responses];
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({
      url: String(input),
      method: init?.method ?? "GET",
      body: typeof init?.body === "string" ? JSON.parse(init.body) : undefined,
      token: new Headers(init?.headers).get("x-hivo-auth-token"),
    });
    const next = queue.shift();
    if (!next) throw new Error("Unexpected request.");
    if (next instanceof Error) throw next;
    return next;
  }) as unknown as typeof fetch;
  return { calls, client: new HivoApiClient(BASE, "secret", fetcher) };
}

describe("workspace git endpoints", () => {
  it("reads git status with the auth token and normalizes a sparse payload", async () => {
    const { client, calls } = scripted(
      reply({ is_repo: true, branch: "main", status_text: " M a.py", changed_files: ["a.py", 7, null] }),
      reply({}),
    );
    expect(await client.getGitStatus("ws 1")).toStrictEqual({
      is_repo: true, branch: "main", status_text: " M a.py", changed_files: ["a.py"],
    });
    expect(calls[0]).toMatchObject({ url: `${BASE}/api/workspaces/ws%201/git-status`, method: "GET", token: "secret" });
    expect(await client.getGitStatus("ws 1")).toStrictEqual({ is_repo: false, branch: null, status_text: "", changed_files: [] });
  });

  it("reads the git diff and reports a runtime failure as HivoApiError", async () => {
    const { client, calls } = scripted(
      reply({ is_repo: true, diff: "diff --git a/x b/x", truncated: true }),
      reply({ error: "git is unavailable" }, 503),
    );
    expect(await client.getGitDiff("ws-1")).toStrictEqual({ is_repo: true, diff: "diff --git a/x b/x", truncated: true });
    expect(calls[0].url).toBe(`${BASE}/api/workspaces/ws-1/git-diff`);

    const failure = await client.getGitDiff("ws-1").catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(HivoApiError);
    expect(failure).toMatchObject({ status: 503, message: "git is unavailable" });
  });
});

describe("workspace commands", () => {
  it("posts the command, adds safety settings only when given, and normalizes every result", async () => {
    const { client, calls } = scripted(
      reply({ command: "git status", cwd: "D:/w", risk: "safe", status: "completed", exit_code: 0, stdout: "clean", stderr: "", message: "" }),
      reply({ status: "blocked", risk: "dangerous", message: "Command is not allowed." }),
      reply({ stdout: "ok", risk: "explosive", exit_code: 3.5 }),
    );

    expect(await client.runWorkspaceCommand("ws-1", "git status")).toMatchObject({ status: "completed", exit_code: 0, stdout: "clean" });
    expect(calls[0]).toMatchObject({ url: `${BASE}/api/workspaces/ws-1/command`, method: "POST", body: { command: "git status" } });
    expect(calls[0].body).not.toHaveProperty("safety_settings");

    const blocked = await client.runWorkspaceCommand("ws-1", "rm -rf /", { allowTestRuns: false });
    expect(calls[1].body).toStrictEqual({ command: "rm -rf /", safety_settings: { allowTestRuns: false } });
    expect(blocked).toMatchObject({ command: "rm -rf /", status: "blocked", risk: "dangerous", exit_code: null, message: "Command is not allowed." });

    expect(await client.runWorkspaceCommand("ws-1", "echo")).toMatchObject({
      command: "echo", risk: "medium", status: "failed", exit_code: null, stdout: "ok",
    });
  });

  it("surfaces a rejected command request instead of inventing a result", async () => {
    const { client } = scripted(reply({ detail: "Workspace not found." }, 404));
    await expect(client.runWorkspaceCommand("missing", "git status")).rejects.toMatchObject({ status: 404, message: "Workspace not found." });
  });
});

describe("provider model probing", () => {
  it("sends only the filled fields and normalizes the returned models", async () => {
    const { client, calls } = scripted(reply({
      valid: true, provider_type: "openai_compatible", base_url: "https://api.groq.com/openai/v1",
      models: [{ id: "llama", name: "Llama", provider_id: "groq", is_local: false, supports_tools: true }, "bare-id", { name: "" }, 5],
      error: null,
    }));
    const probe = await client.probeProviderModels({
      provider_type: "openai_compatible", base_url: "https://api.groq.com/openai/v1", preset: "groq", api_key: "k", selected_model: "",
    });
    expect(calls[0]).toMatchObject({ url: `${BASE}/api/settings/models`, method: "POST" });
    expect(calls[0].body).toStrictEqual({
      provider_type: "openai_compatible", base_url: "https://api.groq.com/openai/v1", preset: "groq", api_key: "k",
    });
    expect(probe.valid).toBe(true);
    expect(probe.models).toStrictEqual([
      { id: "llama", name: "Llama", provider_id: "groq", is_local: false, supports_tools: true },
      { id: "bare-id", name: "bare-id", provider_id: "openai_compatible", is_local: false },
    ]);
  });

  it("describes an Ollama worker through the doctor report when the runtime has no models endpoint", async () => {
    const { client, calls } = scripted(
      reply({ detail: "Not found" }, 404),
      reply({ ollama: { status: "ok", models: ["qwen2.5-coder:3b"] } }),
      reply({ detail: "Not found" }, 404),
      reply({ ollama: { status: "error", detail: "connection refused" } }),
    );
    const input = { provider_type: "ollama", base_url: "http://127.0.0.1:11434" } as const;

    expect(await client.probeProviderModels(input)).toStrictEqual({
      valid: true, provider_type: "ollama", base_url: "http://127.0.0.1:11434", error: null,
      models: [{ id: "qwen2.5-coder:3b", name: "qwen2.5-coder:3b", provider_id: "ollama", is_local: true }],
    });
    expect(calls[1].url).toBe(`${BASE}/api/doctor`);

    expect(await client.probeProviderModels(input)).toMatchObject({ valid: false, models: [], error: "connection refused" });
  });

  it("does not guess models for an OpenAI-compatible provider the runtime cannot probe", async () => {
    const { client, calls } = scripted(reply({ detail: "Not found" }, 404));
    const probe = await client.probeProviderModels({ provider_type: "openai_compatible", base_url: "https://api.example.com/v1" });
    expect(probe).toMatchObject({ valid: false, models: [] });
    expect(probe.error).toContain("OpenAI-compatible");
    expect(calls).toHaveLength(1);
  });

  it("rethrows failures other than a missing endpoint", async () => {
    const { client } = scripted(reply({ error: "boom" }, 500), new TypeError("Failed to fetch"));
    const input = { provider_type: "ollama", base_url: "http://127.0.0.1:11434" } as const;
    await expect(client.probeProviderModels(input)).rejects.toMatchObject({ status: 500 });
    await expect(client.probeProviderModels(input)).rejects.toBeInstanceOf(TypeError);
  });
});

describe("shared client registry", () => {
  afterEach(() => {
    setActiveHivoClient(null);
    delete window.__HIVO_BOOTSTRAP__;
    window.sessionStorage.clear();
  });

  it("returns the registered client and forgets its workspace once the client is cleared", async () => {
    const { client } = scripted();
    setActiveHivoClient(client);
    setActiveHivoWorkspaceId("ws-1");
    expect(await requireActiveHivoClient()).toBe(client);
    expect(getActiveHivoWorkspaceId()).toBe("ws-1");

    setActiveHivoClient(null);
    expect(getActiveHivoClient()).toBeNull();
    expect(getActiveHivoWorkspaceId()).toBeNull();
  });

  it("connects through the bridge once for concurrent callers", async () => {
    window.__HIVO_BOOTSTRAP__ = { baseUrl: "http://127.0.0.1:4901", authToken: "lazy" };
    const [first, second] = await Promise.all([requireActiveHivoClient(), requireActiveHivoClient()]);
    expect(first).toBe(second);
    expect(first.baseUrl).toBe("http://127.0.0.1:4901");
    expect(getActiveHivoClient()).toBe(first);
  });

  it("registers nothing when the bridge refuses the connection, and recovers on the next attempt", async () => {
    window.__HIVO_BOOTSTRAP__ = { baseUrl: "https://attacker.example", authToken: "stolen" };
    await expect(requireActiveHivoClient()).rejects.toThrow("local HTTP");
    expect(getActiveHivoClient()).toBeNull();

    window.__HIVO_BOOTSTRAP__ = { baseUrl: "http://127.0.0.1:4902", authToken: "ok" };
    expect((await requireActiveHivoClient()).baseUrl).toBe("http://127.0.0.1:4902");
  });
});
