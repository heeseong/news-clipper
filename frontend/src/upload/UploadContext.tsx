import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import * as tus from "tus-js-client";

import { ApiError } from "../api/client";
import { useCreateJob } from "../api/jobs";
import { todayKst } from "../labels";
import { ACCEPT, CHUNK_SIZE, Ctx, type Phase, type Progress, type UploadState } from "./state";

// The upload lives above the pages (Layout), so moving to another page in the app does not stop
// it (2026-12-01: an upload on the server stopped when the user looked at another page). Closing
// or reloading the tab still stops it; the browser asks first, and choosing the same file again
// continues where it stopped (tus fingerprint in localStorage).

export function UploadProvider({ children }: { children: ReactNode }) {
  const navigate = useNavigate();
  const location = useLocation();
  const createJob = useCreateJob();

  const [file, setFile] = useState<File | null>(null);
  const [programId, setProgramId] = useState<number | null>(null);
  const [broadcastDate, setBroadcastDate] = useState(todayKst());
  const [cueSheetId, setCueSheetId] = useState<number | null>(null);
  const [phase, setPhase] = useState<Phase>("idle");
  const [progress, setProgress] = useState<Progress | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [resumed, setResumed] = useState(false);
  const [jobId, setJobId] = useState<number | null>(null);
  const uploadRef = useRef<tus.Upload | null>(null);
  const samples = useRef<{ t: number; bytes: number }[]>([]);
  // Read inside callbacks that outlive the render that made them.
  const pathRef = useRef(location.pathname);
  pathRef.current = location.pathname;
  const formRef = useRef({ programId, broadcastDate, cueSheetId });
  formRef.current = { programId, broadcastDate, cueSheetId };

  const busy = phase === "uploading" || phase === "creating";

  // Closing or reloading the tab stops the upload: ask first.
  useEffect(() => {
    if (!busy) return;
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [busy]);

  const chooseFile = useCallback(
    (f: File | null) => {
      if (busy) return;
      setError(null);
      if (f && !ACCEPT.some((ext) => f.name.toLowerCase().endsWith(ext))) {
        setError(`지원하지 않는 형식입니다: ${f.name} (가능: ${ACCEPT.join(", ")})`);
        return;
      }
      setFile(f);
      setProgress(null);
      setJobId(null);
      setPhase("idle");
    },
    [busy],
  );

  const finish = useCallback(
    (uploadUrl: string) => {
      const uploadId = uploadUrl.split("/").pop()!;
      const form = formRef.current;
      setPhase("creating");
      createJob.mutate(
        {
          upload_id: uploadId,
          program_id: form.programId,
          broadcast_date: form.broadcastDate,
          cue_sheet_id: form.cueSheetId,
        },
        {
          onSuccess: (job) => {
            setJobId(job.id);
            setPhase("done");
            // Still on the upload page: go to the job. Elsewhere the top bar links to it.
            if (pathRef.current === "/upload") navigate(`/jobs/${job.id}`);
          },
          onError: (e) => {
            setPhase("error");
            setError(`작업을 만들지 못했습니다: ${e instanceof ApiError ? e.message : String(e)}`);
          },
        },
      );
    },
    [createJob, navigate],
  );

  const start = useCallback(async () => {
    if (!file) return;
    setError(null);
    setJobId(null);
    samples.current = [];
    const upload = new tus.Upload(file, {
      endpoint: "/api/uploads",
      chunkSize: CHUNK_SIZE,
      retryDelays: [0, 1000, 3000, 5000, 10000, 20000],
      metadata: { filename: file.name, filetype: file.type || "application/octet-stream" },
      removeFingerprintOnSuccess: true,
      onProgress: (sent, total) => {
        const now = performance.now();
        const buf = samples.current;
        buf.push({ t: now, bytes: sent });
        while (buf.length > 2 && now - buf[0].t > 10_000) buf.shift(); // 10 s window
        const first = buf[0];
        const speed = now > first.t ? ((sent - first.bytes) / (now - first.t)) * 1000 : null;
        setProgress({ sent, total, speed });
      },
      onSuccess: () => finish(upload.url!),
      onError: (e) => {
        setPhase("error");
        setError(`업로드가 실패했습니다: ${e.message}. 다시 시작하면 이어서 올립니다.`);
      },
    });
    uploadRef.current = upload;
    // Same file uploaded before (interrupted)? Continue where it stopped.
    const previous = await upload.findPreviousUploads();
    setResumed(previous.length > 0);
    if (previous.length > 0) upload.resumeFromPreviousUpload(previous[0]);
    setPhase("uploading");
    upload.start();
  }, [file, finish]);

  const pause = useCallback(async () => {
    await uploadRef.current?.abort();
    setPhase("paused");
  }, []);

  const resume = useCallback(() => {
    samples.current = [];
    setPhase("uploading");
    uploadRef.current?.start();
  }, []);

  // Start over with a new file (after a finished upload).
  const reset = useCallback(() => {
    if (busy) return;
    uploadRef.current = null;
    setFile(null);
    setProgress(null);
    setError(null);
    setResumed(false);
    setJobId(null);
    setCueSheetId(null);
    setPhase("idle");
  }, [busy]);

  const value: UploadState = {
    file,
    programId,
    broadcastDate,
    cueSheetId,
    phase,
    progress,
    error,
    resumed,
    jobId,
    setProgramId,
    setBroadcastDate,
    setCueSheetId,
    chooseFile,
    start,
    pause,
    resume,
    reset,
  };
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
