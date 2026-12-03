import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { forgetWebBootstrap, getRuntimeConnection, isTauriDesktop } from "../api/tauriBridge";

const invoke = vi.hoisted(() => vi.fn());
vi.mock("@tauri-apps/api/core", () => ({ invoke }));

const WEB_KEY = "hivo-web-bootstrap";
const LIVE_KEY = "hivo-live-bootstrap";

const injected = { baseUrl: "http://127.0.0.1:4801/", authToken: "injected-token", protocolVersion: "1.0.0", pid: 42 };
const live = { baseUrl: "http://127.0.0.1:4802", authToken: "live-token", protocolVersion: "1.0.0", pid: 43 };
const cached = { baseUrl: "http://127.0.0.1:4803", authToken: "cached-token", protocolVersion: "1.0.0", pid: 44 };

const store = (key: string, value: unknown) => window.sessionStorage.setItem(key, typeof value === "string" ? value : JSON.stringify(value));
const enterDesktop = () => Reflect.set(window, "__TAURI_INTERNALS__", {});

beforeEach(() => {
  window.sessionStorage.clear();
  delete window.__HIVO_BOOTSTRAP__;
  Reflect.deleteProperty(window, "__TAURI_INTERNALS__");
  invoke.mockReset();
});

afterEach(() => {
  vi.restoreAllMocks();
  window.sessionStorage.clear();
  delete window.__HIVO_BOOTSTRAP__;
  Reflect.deleteProperty(window, "__TAURI_INTERNALS__");
});

describe("web bootstrap persistence", () => {
  it("caches the injected connection so a reload without the injection reconnects", async () => {
    window.__HIVO_BOOTSTRAP__ = injected;
    const first = await getRuntimeConnection();

    expect(first).toMatchObject({ baseUrl: "http://127.0.0.1:4801", authToken: "injected-token", pid: 42 });
    expect(JSON.parse(window.sessionStorage.getItem(WEB_KEY) ?? "null")).toStrictEqual({
      baseUrl: "http://127.0.0.1:4801", authToken: "injected-token", protocolVersion: "1.0.0", pid: 42,
    });

    delete window.__HIVO_BOOTSTRAP__;
    expect(await getRuntimeConnection()).toMatchObject({ baseUrl: "http://127.0.0.1:4801", authToken: "injected-token", pid: 42 });
  });

  it("reads the injected bootstrap first, then the live handshake, then its own cache", async () => {
    store(LIVE_KEY, live);
    store(WEB_KEY, cached);
    window.__HIVO_BOOTSTRAP__ = injected;
    expect((await getRuntimeConnection()).authToken).toBe("injected-token");

    delete window.__HIVO_BOOTSTRAP__;
    expect((await getRuntimeConnection()).authToken).toBe("live-token");

    window.sessionStorage.removeItem(LIVE_KEY);
    store(WEB_KEY, cached);
    expect((await getRuntimeConnection()).authToken).toBe("cached-token");
  });

  it("accepts snake_case stored handshakes written by the launcher or the live harness", async () => {
    store(LIVE_KEY, { base_url: "http://localhost:4810", auth_token: "snake-token", protocol_version: "1.0.0", pid: 7 });
    expect(await getRuntimeConnection()).toMatchObject({ baseUrl: "http://localhost:4810", authToken: "snake-token", protocolVersion: "1.0.0" });
  });

  it("skips corrupt, tokenless and non-loopback stored connections instead of trusting them", async () => {
    store(LIVE_KEY, "{not json");
    store(WEB_KEY, { baseUrl: "https://attacker.example", authToken: "stolen" });
    const unusable = await getRuntimeConnection();
    expect(unusable.authToken).toBe("");
    expect(unusable.baseUrl).not.toContain("attacker.example");

    store(LIVE_KEY, { baseUrl: "http://127.0.0.1:4820" });
    store(WEB_KEY, cached);
    expect((await getRuntimeConnection()).authToken).toBe("cached-token");
  });

  it("does not cache an injected bootstrap that carries no token", async () => {
    window.__HIVO_BOOTSTRAP__ = { baseUrl: "http://127.0.0.1:4830" };
    expect((await getRuntimeConnection()).authToken).toBe("");
    expect(window.sessionStorage.getItem(WEB_KEY)).toBeNull();
  });

  it("rejects an injected non-loopback URL and caches nothing", async () => {
    window.__HIVO_BOOTSTRAP__ = { baseUrl: "https://attacker.example", authToken: "stolen" };
    await expect(getRuntimeConnection()).rejects.toThrow("local HTTP");
    expect(window.sessionStorage.getItem(WEB_KEY)).toBeNull();
  });

  it("still connects when session storage refuses writes", async () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    window.__HIVO_BOOTSTRAP__ = injected;
    expect((await getRuntimeConnection()).authToken).toBe("injected-token");
  });

  it("forgets only the cached web connection", () => {
    store(WEB_KEY, cached);
    store(LIVE_KEY, live);
    forgetWebBootstrap();
    expect(window.sessionStorage.getItem(WEB_KEY)).toBeNull();
    expect(window.sessionStorage.getItem(LIVE_KEY)).not.toBeNull();
  });
});

describe("desktop mode", () => {
  it("detects the Tauri host only through its injected internals", () => {
    expect(isTauriDesktop()).toBe(false);
    enterDesktop();
    expect(isTauriDesktop()).toBe(true);
  });

  it("takes the connection from the native command and never touches web storage", async () => {
    enterDesktop();
    store(LIVE_KEY, live);
    store(WEB_KEY, cached);
    window.__HIVO_BOOTSTRAP__ = injected;
    invoke.mockResolvedValue({ baseUrl: "http://127.0.0.1:4900", authToken: "native-token" });
    const read = vi.spyOn(Storage.prototype, "getItem");
    const write = vi.spyOn(Storage.prototype, "setItem");

    expect(await getRuntimeConnection()).toMatchObject({ baseUrl: "http://127.0.0.1:4900", authToken: "native-token" });
    expect(invoke).toHaveBeenCalledWith("get_runtime_connection", undefined);
    expect(read).not.toHaveBeenCalled();
    expect(write).not.toHaveBeenCalled();
    expect(JSON.parse(window.sessionStorage.getItem(WEB_KEY) ?? "null")).toStrictEqual(cached);
  });

  it("fails on an incomplete native connection rather than falling back to stored web credentials", async () => {
    enterDesktop();
    store(WEB_KEY, cached);
    invoke.mockResolvedValue({});
    await expect(getRuntimeConnection()).rejects.toThrow("incomplete connection");
  });

  it("leaves the web cache alone when asked to forget it", () => {
    enterDesktop();
    store(WEB_KEY, cached);
    forgetWebBootstrap();
    expect(window.sessionStorage.getItem(WEB_KEY)).not.toBeNull();
  });
});
