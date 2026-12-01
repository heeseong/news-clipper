import { Link, NavLink, Outlet, useLocation } from "react-router-dom";

import { useJobEvents, useLive } from "../api/events";
import { setReviewer, useReviewer } from "../reviewer";
import { UploadProvider } from "../upload/UploadContext";
import { useUpload } from "../upload/state";

function ReviewerName() {
  const name = useReviewer();
  return (
    <label className="reviewer" title="변경 기록과 편집 잠금에 쓰입니다 (로그인 전 임시)">
      검수자{" "}
      <input
        defaultValue={name}
        placeholder="이름"
        size={8}
        onBlur={(e) => setReviewer(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") (e.target as HTMLInputElement).blur();
        }}
      />
    </label>
  );
}

/** The upload in progress, on every page but the upload page itself. */
function UploadIndicator() {
  const { phase, progress, jobId } = useUpload();
  const { pathname } = useLocation();
  if (pathname === "/upload" || phase === "idle") return null;
  const pct = progress && progress.total > 0 ? Math.floor((progress.sent / progress.total) * 100) : 0;
  if (phase === "done") {
    return jobId !== null ? (
      <Link className="upload-indicator done" to={`/jobs/${jobId}`}>
        업로드 완료: 작업 #{jobId}
      </Link>
    ) : null;
  }
  const label = {
    uploading: `업로드 중 ${pct}%`,
    paused: `업로드 일시 정지 ${pct}%`,
    creating: "작업 만드는 중…",
    error: "업로드 실패",
  }[phase];
  return (
    <Link className={`upload-indicator ${phase}`} to="/upload" title="녹화본 올리기 화면으로">
      {label}
    </Link>
  );
}

export function Layout() {
  return (
    <UploadProvider>
      <LayoutInner />
    </UploadProvider>
  );
}

function LayoutInner() {
  useJobEvents();
  const live = useLive();
  return (
    <div className="app">
      <header className="topbar">
        <NavLink to="/" className="brand">
          News Clipper
        </NavLink>
        <nav>
          <NavLink to="/jobs" end>
            작업
          </NavLink>
          <NavLink to="/upload">녹화본 올리기</NavLink>
          <NavLink to="/publish">게시 현황</NavLink>
          <NavLink to="/channels">채널</NavLink>
          <NavLink to="/admin">관리</NavLink>
        </nav>
        <UploadIndicator />
        <ReviewerName />
        <span className={`live-dot ${live ? "on" : ""}`} title={live ? "실시간 갱신 중" : "연결 끊김: 주기적으로 갱신"} />
      </header>
      <main className="content">
        <Outlet />
      </main>
    </div>
  );
}
