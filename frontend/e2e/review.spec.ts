import { execFileSync } from "node:child_process";
import { mkdirSync } from "node:fs";
import { expect, test } from "@playwright/test";

const API = "http://localhost:8765";
const tmp = process.env.E2E_TMP ?? "/tmp/news-clipper-e2e";

/** A 12-second recording: shots of different brightness with a tone (scene cuts are found). */
function syntheticRecording(): string {
  mkdirSync(`${tmp}/media`, { recursive: true });
  const out = `${tmp}/media/CT_V0001_20261104_1930.mp4`;
  const shots = ["navy", "darkred", "darkgreen", "gray"];
  const args = ["-hide_banner", "-loglevel", "error", "-y"];
  for (const c of shots) args.push("-f", "lavfi", "-i", `color=c=${c}:s=320x240:r=25:d=3`, "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3");
  const pads = shots.map((_, i) => `[${2 * i}:v][${2 * i + 1}:a]`).join("");
  args.push("-filter_complex", `${pads}concat=n=${shots.length}:v=1:a=1[v][a]`, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", out);
  execFileSync("ffmpeg", args);
  return out;
}

test("upload a recording, set a clip's range, fill in the review, approve it and upload it to a channel", async ({ page, request }) => {
  const file = syntheticRecording();
  await request.post(`${API}/api/programs`, { data: { name: "뉴스데스크" } });
  // A pretend channel (PUBLISHER=fake) to upload to (M7).
  const connected = await (await request.post(`${API}/api/channels/connect`, { data: { mode: "fake" }, headers: { "X-Reviewer": "e2e" } })).json();
  const channelName: string = connected.channel.name;
  await page.addInitScript(() => localStorage.setItem("news-clipper.reviewer", "E2E 검수자"));

  // Upload (tus) and create the job; the whole pipeline runs in the request (Celery eager).
  await page.goto("/upload");
  await page.locator('input[type="file"]').setInputFiles(file);
  await page.locator('input[type="date"]').fill("2026-11-04");
  await page.getByRole("button", { name: "업로드 시작" }).click();
  await page.waitForURL(/\/jobs\/\d+$/, { timeout: 120_000 });
  const jobId = Number(page.url().split("/").pop());
  await expect(page.getByText("검수 대기").first()).toBeVisible({ timeout: 60_000 });

  // The fake model hears nothing: every clip needs a manual range. Open the first one.
  const clips = await (await request.get(`${API}/api/jobs/${jobId}/clips`)).json();
  expect(clips.length).toBeGreaterThan(0);
  const clip = clips[0];
  expect(clip.needs_manual_range).toBe(true);
  await page.goto(`/jobs/${jobId}/clips/${clip.id}`);
  await expect(page.getByText("구간을 직접 정해 주세요")).toBeVisible();

  // Keyboard: 1 s in, I (start), 4 s further, O (end).
  await page.locator(".editor-video").evaluate((v: HTMLVideoElement) => v.readyState >= 1 || new Promise((r) => v.addEventListener("loadedmetadata", r, { once: true })));
  await page.keyboard.press("Shift+ArrowRight");
  await page.keyboard.press("i");
  await expect(page.locator(".editor-transport")).not.toContainText("IN —", { timeout: 30_000 });
  for (let i = 0; i < 4; i++) await page.keyboard.press("Shift+ArrowRight");
  await page.keyboard.press("o");
  await expect
    .poll(async () => {
      const c = await (await request.get(`${API}/api/clips/${clip.id}`)).json();
      return c.end_sec - c.start_sec;
    })
    .toBeCloseTo(4, 1);

  // Metadata and thumbnails were made for the new range; edit the title and save (Ctrl+S).
  const title = page.locator(".meta-form input").first();
  await expect(title).toBeVisible({ timeout: 30_000 });
  await title.fill("E2E 검수 제목[목포MBC 뉴스데스크]");
  // Publishing: the channel and a schedule (KST).
  await page.getByLabel(channelName).check();
  await page.locator('.meta-form input[type="datetime-local"]').fill("2030-01-01T09:00");
  await page.keyboard.press("Control+s");
  await expect(page.getByRole("button", { name: "저장됨" })).toBeVisible();
  await expect(page.locator(".thumb-grid .thumb")).not.toHaveCount(0);

  // Acknowledge the warnings (no automatic range), then approve with Ctrl+Enter.
  const ack = page.getByLabel("경고를 확인했습니다");
  await ack.click(); // saved on the server first, then shown checked
  await expect(ack).toBeChecked();
  await expect(page.getByRole("button", { name: /승인/ })).toBeEnabled();
  await page.locator(".editor-head h1").click();
  await page.keyboard.press("Control+Enter");
  // Approval starts the final render from the original (M6), then the upload to the channel (M7).
  await expect
    .poll(async () => (await (await request.get(`${API}/api/clips/${clip.id}`)).json()).status, { timeout: 60_000 })
    .toBe("SCHEDULED");
  const detail = await (await request.get(`${API}/api/clips/${clip.id}`)).json();
  expect(detail.metadata.title).toBe("E2E 검수 제목[목포MBC 뉴스데스크]");
  expect(detail.metadata.publish_at).toMatch(/^2030-01-01T00:00:00/);
  expect(detail.publish_tasks).toHaveLength(1);
  expect(detail.publish_tasks[0]).toMatchObject({ status: "SCHEDULED", channel_name: channelName, thumbnail_status: "ok" });
  const audit = await (await request.get(`${API}/api/clips/${clip.id}/audit`)).json();
  expect(audit.map((a: { action: string }) => a.action)).toEqual(
    expect.arrayContaining(["range", "metadata", "acknowledge", "approve"]),
  );
  expect(audit[0].user_name).toBe("E2E 검수자");

  // The render plays in the editor and downloads for manual posting.
  const video = await request.get(`${API}/media/clips/${clip.id}/final.mp4?download=1`);
  expect(video.status()).toBe(200);
  expect(video.headers()["content-disposition"]).toContain("attachment");
  await page.goto(`/jobs/${jobId}/clips/${clip.id}`);
  await expect(page.getByRole("heading", { name: "렌더 결과" })).toBeVisible();
  await expect(page.getByRole("link", { name: "영상 내려받기" })).toBeVisible();
  const duration = await page.locator(".render-video").evaluate(
    (v: HTMLVideoElement) => new Promise<number>((r) => (v.readyState >= 1 ? r(v.duration) : v.addEventListener("loadedmetadata", () => r(v.duration), { once: true }))),
  );
  expect(duration).toBeCloseTo(detail.end_sec - detail.start_sec, 0);

  // The editor shows the upload; the dashboard lists it.
  await expect(page.locator(".publish-box .task-card")).toContainText("예약됨");
  // M8: an edit after the upload is pushed to the platform automatically.
  const uploadedTitle = page.locator(".meta-form input").first();
  await expect(uploadedTitle).toBeEnabled();
  await uploadedTitle.fill("업로드 뒤 고친 제목[목포MBC 뉴스데스크]");
  await page.keyboard.press("Control+s");
  await expect(page.locator(".publish-box .task-card")).toContainText("YouTube 반영됨", { timeout: 30_000 });
  const synced = await (await request.get(`${API}/api/clips/${clip.id}`)).json();
  expect(synced.publish_tasks[0].sync_status).toBe("ok");
  expect(synced.metadata.title).toBe("업로드 뒤 고친 제목[목포MBC 뉴스데스크]");
  const shots = process.env.E2E_SCREENSHOTS;
  if (shots) await page.screenshot({ path: `${shots}/editor.png`, fullPage: true });
  await page.goto("/publish");
  await expect(page.getByRole("link", { name: /E2E|1\./ }).first()).toBeVisible();
  await expect(page.locator(".publish-table")).toContainText("예약됨");
  await expect(page.locator(".summary-card").first()).toContainText(channelName);
  if (shots) {
    await page.screenshot({ path: `${shots}/publish.png`, fullPage: true });
    await page.goto("/channels");
    await expect(page.getByRole("heading", { name: "프로그램 기본 채널" })).toBeVisible();
    await page.screenshot({ path: `${shots}/channels.png`, fullPage: true });
  }

  // M9: the admin screen — a program profile edit, storage, metrics.
  await page.goto("/admin");
  await page.getByRole("button", { name: "프로그램", exact: true }).click();
  await page.getByLabel(/설명 꼬리말/).fill("{station} {program}");
  await page.getByRole("button", { name: "저장", exact: true }).click();
  await expect(page.getByText("저장했습니다")).toBeVisible();
  const programs = await (await request.get(`${API}/api/programs`)).json();
  expect(programs[0].description_footer).toBe("{station} {program}");
  if (shots) await page.screenshot({ path: `${shots}/admin-programs.png`, fullPage: true });
  await page.getByRole("button", { name: "저장 공간" }).click();
  await expect(page.getByText("보존 기간 정리")).toBeVisible();
  if (shots) await page.screenshot({ path: `${shots}/admin-storage.png`, fullPage: true });
  await page.getByRole("button", { name: "운영 지표" }).click();
  await expect(page.getByText("자동 검출률")).toBeVisible();
  if (shots) await page.screenshot({ path: `${shots}/admin-metrics.png`, fullPage: true });
});

test("an upload keeps going while the user looks at other pages", async ({ page, request }) => {
  const file = syntheticRecording();
  await request.post(`${API}/api/programs`, { data: { name: "뉴스데스크" } });
  // Slow the chunks down so the upload is still running when the user leaves the page.
  await page.route("**/api/uploads/**", async (route) => {
    if (route.request().method() === "PATCH") await new Promise((r) => setTimeout(r, 2500));
    await route.continue();
  });
  await page.goto("/upload");
  await page.locator('input[type="file"]').setInputFiles(file);
  await page.locator('input[type="date"]').fill("2026-11-04");
  await page.getByRole("button", { name: "업로드 시작" }).click();

  // In-app navigation (not a reload): the top bar shows the upload, which goes on to the end.
  await page.getByRole("navigation").getByRole("link", { name: "작업", exact: true }).click();
  await expect(page).toHaveURL(/\/jobs$/);
  await expect(page.locator(".upload-indicator")).toContainText(/업로드 중|작업 만드는 중/);
  const done = page.locator(".upload-indicator.done");
  await expect(done).toContainText(/업로드 완료: 작업 #\d+/, { timeout: 120_000 });
  await expect(page).toHaveURL(/\/jobs$/); // not taken away from the page the user is on
  await done.click();
  await expect(page).toHaveURL(/\/jobs\/\d+$/);

  // Back on the upload page: the finished upload links to its job and can start over.
  await page.getByRole("navigation").getByRole("link", { name: "녹화본 올리기" }).click();
  await expect(page.getByRole("link", { name: /작업 #\d+ 보기/ })).toBeVisible();
  await page.getByRole("button", { name: "다른 녹화본 올리기" }).click();
  await expect(page.getByRole("button", { name: "업로드 시작" })).toBeDisabled(); // no file chosen

  // Deleting the job (2026-12-01): asks first, then back to the list without it.
  const jobs = await (await request.get(`${API}/api/jobs`)).json();
  const jobId: number = jobs.items[0].id;
  await page.addInitScript(() => localStorage.setItem("news-clipper.reviewer", "E2E 검수자"));
  await page.goto(`/jobs/${jobId}`);
  await expect(page.getByText("검수 대기").first()).toBeVisible({ timeout: 60_000 });
  const shots = process.env.E2E_SCREENSHOTS;
  if (shots) await page.screenshot({ path: `${shots}/job-delete.png` });
  page.once("dialog", (d) => {
    expect(d.message()).toContain(`작업 #${jobId}`);
    void d.accept();
  });
  await page.getByRole("button", { name: "작업 삭제" }).click();
  await expect(page).toHaveURL(/\/jobs$/);
  expect((await request.get(`${API}/api/jobs/${jobId}`)).status()).toBe(404);
});
