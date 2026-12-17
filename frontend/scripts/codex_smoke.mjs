import { chromium } from "playwright-core";
import { mkdirSync } from "node:fs";
import { resolve } from "node:path";

const baseUrl = process.argv[2] ?? "http://127.0.0.1:8100";
const username = process.env.RC_TEST_USERNAME ?? "owner";
const password = process.env.RC_TEST_PASSWORD;
if (!password) {
  throw new Error("Set RC_TEST_PASSWORD before running the Codex TUI smoke test");
}
const root = resolve(import.meta.dirname, "../..");
const artifacts = resolve(root, "artifacts");
mkdirSync(artifacts, { recursive: true });
const edge =
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const browser = await chromium.launch({
  executablePath: edge,
  headless: true,
  args: ["--disable-gpu", "--disable-features=msEdgeFirstRunExperience"],
});
const context = await browser.newContext({
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 2,
  isMobile: true,
  hasTouch: true,
  locale: "zh-CN",
  colorScheme: "dark",
});
const page = await context.newPage();
let conversationId;
const sentFrames = [];
page.on("websocket", (socket) => {
  if (socket.url().includes("/ws/terminal/")) {
    socket.on("framesent", (event) => sentFrames.push(String(event.payload)));
  }
});
try {
  await page.goto(baseUrl, { waitUntil: "networkidle" });
  await page.locator('input[name="username"]').fill(username);
  await page.locator('input[name="password"]').fill(password);
  await page.getByRole("button", { name: "进入控制台" }).click();
  await page.locator(".app-shell").waitFor({ state: "visible", timeout: 15_000 });
  const created = await page.evaluate(
    async ({ title, cwd }) => {
      const response = await fetch("/api/conversations", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-RC-CSRF": "1" },
        body: JSON.stringify({ title, cwd, mode: "terminal" }),
      });
      return { status: response.status, body: await response.json() };
    },
    { title: "Codex 真实 TUI 自测", cwd: root },
  );
  if (created.status !== 201) throw new Error(JSON.stringify(created));
  conversationId = created.body.conversation.id;
  await page.evaluate((id) => {
    localStorage.setItem("rc_active_conversation", id);
  }, conversationId);
  await page.reload({ waitUntil: "networkidle" });
  await page.locator(".terminal-pane .xterm-screen").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  await page.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  await page.locator(".terminal-web-input").fill("codex --no-daemon --yolo");
  await page.locator(".terminal-send-button").click();
  try {
    await page.waitForFunction(
      () => {
        const text = document.querySelector(".xterm-rows")?.textContent ?? "";
        return /Codex|OpenAI/i.test(text);
      },
      undefined,
      { timeout: 30_000 },
    );
  } catch (error) {
    const screen =
      (await page.locator(".xterm-rows").textContent()) ?? "";
    throw new Error(
      `Codex did not appear. screen=${JSON.stringify(screen.slice(-1500))} frames=${JSON.stringify(sentFrames.slice(-5))}`,
      { cause: error },
    );
  }
  await page.waitForTimeout(1200);
  const screenText =
    (await page.locator(".xterm-rows").textContent()) ?? "";
  if (/term is set to .*dumb|interactive TUI may not work/i.test(screenText)) {
    throw new Error("Codex still reports a dumb terminal");
  }
  await page.screenshot({ path: resolve(artifacts, "06-codex-tui-mobile.png") });
  console.log("PASS  real codex --no-daemon --yolo TUI renders in xterm");
  console.log("PASS  no TERM=dumb warning in the terminal buffer");

  sentFrames.length = 0;
  await page.reload({ waitUntil: "networkidle" });
  await page.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  await page.waitForFunction(
    () => /Codex|OpenAI/i.test(document.querySelector(".xterm-rows")?.textContent ?? ""),
    undefined,
    { timeout: 15_000 },
  );
  await page.waitForTimeout(1_200);
  const replayInputFrames = sentFrames.filter((payload) => {
    try {
      return JSON.parse(payload).type === "input";
    } catch {
      return false;
    }
  });
  if (replayInputFrames.length) {
    throw new Error(
      `Codex refresh injected input: ${JSON.stringify(replayInputFrames)}`,
    );
  }
  console.log("PASS  refreshing the Codex TUI does not inject cursor replies");
  await page.locator(".action-button.interrupt").click();
  await page.waitForTimeout(400);
  await page.locator(".action-button.interrupt").click();
  await page.waitForTimeout(500);
  await page.evaluate(
    async (id) => {
      await fetch(`/api/conversations/${id}/close`, {
        method: "POST",
        headers: { "X-RC-CSRF": "1" },
      });
      await fetch(`/api/conversations/${id}`, {
        method: "DELETE",
        headers: { "X-RC-CSRF": "1" },
      });
      await fetch("/api/auth/logout", {
        method: "POST",
        headers: { "X-RC-CSRF": "1" },
      });
    },
    conversationId,
  );
} finally {
  await browser.close();
}
