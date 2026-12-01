import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

import { useCreateProgram, usePrograms } from "../api/jobs";
import { RundownPreview } from "../components/RundownPreview";
import { formatBytes } from "../labels";
import { ACCEPT, useUpload } from "../upload/state";

export function UploadPage() {
  const programs = usePrograms();
  const {
    file,
    programId,
    setProgramId,
    broadcastDate,
    setBroadcastDate,
    cueSheetId,
    setCueSheetId,
    phase,
    progress,
    error,
    resumed,
    jobId,
    chooseFile,
    start,
    pause,
    resume,
    reset,
  } = useUpload();

  // Pick the first program by default once loaded.
  useEffect(() => {
    if (programId === null && programs.data?.length) setProgramId(programs.data[0].id);
  }, [programs.data, programId, setProgramId]);

  const busy = phase === "uploading" || phase === "creating";
  const locked = busy || phase === "paused" || phase === "done";

  const pct = progress && progress.total > 0 ? (progress.sent / progress.total) * 100 : 0;
  const eta =
    progress?.speed && progress.speed > 0 ? (progress.total - progress.sent) / progress.speed : null;

  return (
    <section className="upload">
      <div className="page-head">
        <h1>녹화본 업로드</h1>
      </div>

      {busy && <p className="muted small">업로드는 다른 화면으로 옮겨 가도 계속됩니다. 브라우저 탭을 닫거나 새로 고치면 멈춥니다.</p>}

      <DropZone file={file} disabled={locked} onFile={chooseFile} />

      <div className="form-row">
        <label>
          프로그램
          <ProgramSelect
            value={programId}
            onChange={(id) => {
              setProgramId(id);
              setCueSheetId(null);
            }}
            disabled={locked}
          />
        </label>
        <label>
          방송일
          <input
            type="date"
            value={broadcastDate}
            onChange={(e) => {
              setBroadcastDate(e.target.value);
              setCueSheetId(null);
            }}
            disabled={locked}
            required
          />
        </label>
      </div>

      <RundownPreview
        programId={programId}
        date={broadcastDate}
        value={cueSheetId}
        onChange={setCueSheetId}
        disabled={locked}
        missingHint="업로드는 할 수 있습니다. 작업은 '큐시트 대기' 상태로 기다리고, 큐시트가 등록된 뒤 작업 화면에서 다시 조회합니다."
      />

      {progress && (
        <div className="upload-progress">
          <div className="bar">
            <div className="bar-fill" style={{ width: `${pct}%` }} />
          </div>
          <div className="muted small">
            {pct.toFixed(1)}% · {formatBytes(progress.sent)} / {formatBytes(progress.total)}
            {phase === "uploading" && progress.speed != null && ` · ${formatBytes(progress.speed)}/s`}
            {phase === "uploading" && eta != null && ` · 남은 시간 ${formatEta(eta)}`}
            {resumed && " · 이전 업로드에서 이어서 올리는 중"}
          </div>
        </div>
      )}

      {error && <p className="error-box">{error}</p>}

      <div className="actions">
        {(phase === "idle" || phase === "error") && (
          <button className="btn btn-primary" disabled={!file || !broadcastDate} onClick={start}>
            {phase === "error" ? "다시 시작" : "업로드 시작"}
          </button>
        )}
        {phase === "uploading" && (
          <button className="btn" onClick={pause}>
            일시 정지
          </button>
        )}
        {phase === "paused" && (
          <button className="btn btn-primary" onClick={resume}>
            이어서 올리기
          </button>
        )}
        {phase === "creating" && <span className="muted">영상을 확인하고 작업을 만드는 중…</span>}
        {phase === "done" && jobId !== null && (
          <>
            <Link className="btn btn-primary" to={`/jobs/${jobId}`}>
              작업 #{jobId} 보기
            </Link>
            <button className="btn" onClick={reset}>
              다른 녹화본 올리기
            </button>
          </>
        )}
      </div>
    </section>
  );
}

function formatEta(seconds: number): string {
  const s = Math.round(seconds);
  if (s < 60) return `${s}초`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}분 ${s % 60}초` : `${Math.floor(m / 60)}시간 ${m % 60}분`;
}

function DropZone(props: { file: File | null; disabled: boolean; onFile: (f: File | null) => void }) {
  const [over, setOver] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  return (
    <div
      className={`dropzone${over ? " over" : ""}${props.disabled ? " disabled" : ""}`}
      onDragOver={(e) => {
        e.preventDefault();
        if (!props.disabled) setOver(true);
      }}
      onDragLeave={() => setOver(false)}
      onDrop={(e) => {
        e.preventDefault();
        setOver(false);
        if (!props.disabled) props.onFile(e.dataTransfer.files[0] ?? null);
      }}
      onClick={() => !props.disabled && input.current?.click()}
    >
      <input
        ref={input}
        type="file"
        accept={ACCEPT.join(",")}
        hidden
        onChange={(e) => props.onFile(e.target.files?.[0] ?? null)}
      />
      {props.file ? (
        <>
          <strong>{props.file.name}</strong>
          <span className="muted">{formatBytes(props.file.size)}</span>
        </>
      ) : (
        <>
          <strong>녹화본을 여기에 끌어다 놓거나 클릭해서 고르세요</strong>
          <span className="muted">MP4, MOV, MXF, MKV, TS · 최대 50GB · 끊겨도 이어 올리기</span>
        </>
      )}
    </div>
  );
}

function ProgramSelect(props: { value: number | null; onChange: (id: number | null) => void; disabled: boolean }) {
  const programs = usePrograms();
  const create = useCreateProgram();
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState("");

  if (adding) {
    return (
      <span className="inline-form">
        <input value={name} onChange={(e) => setName(e.target.value)} placeholder="예: 뉴스데스크" autoFocus />
        <button
          className="btn"
          disabled={!name.trim() || create.isPending}
          onClick={() =>
            create.mutate(name.trim(), {
              onSuccess: (p) => {
                props.onChange(p.id);
                setAdding(false);
                setName("");
              },
            })
          }
        >
          추가
        </button>
        <button className="btn" onClick={() => setAdding(false)}>
          취소
        </button>
        {create.isError && <span className="error-text small">{create.error.message}</span>}
      </span>
    );
  }
  return (
    <span className="inline-form">
      <select
        value={props.value ?? ""}
        disabled={props.disabled}
        onChange={(e) => props.onChange(e.target.value ? Number(e.target.value) : null)}
      >
        <option value="">(선택 안 함)</option>
        {programs.data?.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
          </option>
        ))}
      </select>
      <button className="btn" disabled={props.disabled} onClick={() => setAdding(true)}>
        새 프로그램…
      </button>
    </span>
  );
}
