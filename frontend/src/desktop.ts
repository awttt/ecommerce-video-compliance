import { chooseImportPaths, takeDroppedPaths } from "./api";
import type { NativeDrop } from "./dropVideos";

export type ChosenImport = {
  files: { path: string; label: string }[];
  error: string;
};

type DesktopBridge = {
  take_dropped_paths?: () => Promise<NativeDrop[]>;
  choose_import_paths?: () => Promise<ChosenImport>;
};

let desktopProcess = false;

function bridge(): DesktopBridge | null {
  return window.pywebview?.api ?? null;
}

export function noteDesktopAvailable(value: boolean): void {
  desktopProcess = value;
}

export function desktopReady(): boolean {
  return desktopProcess || Boolean(bridge()?.choose_import_paths);
}

function asDrops(items: unknown): NativeDrop[] {
  if (!Array.isArray(items)) return [];
  return items.filter((item): item is NativeDrop => {
    if (!item || typeof item !== "object") return false;
    const drop = item as NativeDrop;
    return typeof drop.path === "string" && (drop.kind === "file" || drop.kind === "dir");
  });
}

/** 桌面拖放才有原路径。审核页在 iframe 里，向本机接口取窗口记下的路径。 */
export function readNativeDrops(): Promise<NativeDrop[]> {
  if (desktopProcess || !bridge()?.take_dropped_paths) {
    return takeDroppedPaths()
      .then((body) => asDrops(body.paths))
      .catch(() => []);
  }
  return Promise.resolve(bridge()?.take_dropped_paths?.() ?? [])
    .then((items) => asDrops(items))
    .catch(() => []);
}

export function chooseNativeImport(): Promise<ChosenImport> {
  if (desktopProcess || !bridge()?.choose_import_paths) {
    return chooseImportPaths();
  }
  return bridge()?.choose_import_paths?.() ?? Promise.resolve({ files: [], error: "" });
}

declare global {
  interface Window {
    pywebview?: { api?: DesktopBridge; platform?: string };
    chrome?: {
      webview?: {
        postMessageWithAdditionalObjects?: (message: string, files: FileList) => void;
      };
    };
  }
}
