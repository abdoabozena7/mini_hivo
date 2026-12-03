import { useEffect, useState } from "react";
import type { HivoApiClient } from "../api/client";
import type { StudioStore } from "../store/studioStore";
import { EMPTY_FILES, errorText, readStoredJson } from "./helpers/orchcodeUiHelpers";
import type { ExplorerEntry } from "./helpers/orchcodeUiHelpers";

const SKIPPED_DIRECTORIES = new Set([".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"]);
const MAX_TREE_FILES = 1500;
const MAX_TREE_DEPTH = 6;

export function usePreference<T>(key: string, initialValue: T) {
  const [value, setValue] = useState(() => readStoredJson(key, initialValue));
  useEffect(() => {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* Storage is optional. */ }
  }, [key, value]);
  return [value, setValue] as const;
}

export function isSafeRelativeFilePath(path: string) {
  const normalized = path.replaceAll("\\", "/");
  return !/[:\u0000-\u001f\u007f]/.test(normalized) &&
    normalized.split("/").every((part) => part !== "" && part !== "." && part !== "..");
}

export async function loadWorkspaceFiles(api: HivoApiClient, workspaceId: string, isCurrent: () => boolean) {
  const files: ExplorerEntry[] = [];
  const seen = new Set<string>();
  const queue = [{ path: "", depth: 0 }];
  while (queue.length && files.length < MAX_TREE_FILES && isCurrent()) {
    const { path: parent, depth } = queue.shift()!;
    const { entries } = await api.listWorkspaceFiles(workspaceId, parent);
    for (const entry of entries) {
      if (files.length >= MAX_TREE_FILES) break;
      const path = (entry.path || (parent ? `${parent}/${entry.name}` : entry.name)).replaceAll("\\", "/");
      if (!isSafeRelativeFilePath(path) || seen.has(path)) continue;
      const isDir = entry.is_dir === true || /^(dir|directory|folder)$/i.test(entry.kind ?? entry.type ?? "");
      if (isDir && SKIPPED_DIRECTORIES.has(entry.name)) continue;
      seen.add(path);
      files.push({ path, isDir });
      if (isDir && depth < MAX_TREE_DEPTH) queue.push({ path, depth: depth + 1 });
    }
  }
  return files;
}

export function useWorkspaceFiles(store: StudioStore, workspaceId: string | null, active: boolean, revision: string) {
  const [listing, setListing] = useState<{ workspaceId: string; files: ExplorerEntry[]; error?: string } | null>(null);
  useEffect(() => {
    const api = store.getApi();
    if (!active || !workspaceId || !api) return;
    let current = true;
    loadWorkspaceFiles(api, workspaceId, () => current)
      .then((files) => { if (current) setListing({ workspaceId, files }); })
      .catch((error: unknown) => { if (current) setListing({ workspaceId, files: EMPTY_FILES, error: errorText(error) }); });
    return () => { current = false; };
  }, [store, workspaceId, active, revision]);
  return listing?.workspaceId === workspaceId ? listing : null;
}
