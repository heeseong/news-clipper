import { createContext, useContext } from "react";

export const ACCEPT = [".mp4", ".mov", ".mxf", ".mkv", ".ts"];
export const CHUNK_SIZE = 50 * 1024 * 1024; // nginx accepts 100 MB per request
export type Phase = "idle" | "uploading" | "paused" | "creating" | "done" | "error";

export interface Progress {
  sent: number;
  total: number;
  speed: number | null; // bytes/s
}

export interface UploadState {
  file: File | null;
  programId: number | null;
  broadcastDate: string;
  cueSheetId: number | null; // picked by hand; null = automatic
  phase: Phase;
  progress: Progress | null;
  error: string | null;
  resumed: boolean;
  jobId: number | null; // the job made from the finished upload
  setProgramId: (id: number | null) => void;
  setBroadcastDate: (d: string) => void;
  setCueSheetId: (id: number | null) => void;
  chooseFile: (f: File | null) => void;
  start: () => Promise<void>;
  pause: () => Promise<void>;
  resume: () => void;
  reset: () => void;
}

export const Ctx = createContext<UploadState | null>(null);

export function useUpload(): UploadState {
  const v = useContext(Ctx);
  if (!v) throw new Error("useUpload outside UploadProvider");
  return v;
}

