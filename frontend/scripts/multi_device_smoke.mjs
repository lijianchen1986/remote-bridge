import { chromium } from "playwright-core";

const baseUrl = process.argv[2] ?? "http://127.0.0.1:8102";
const username = process.env.RC_TEST_USERNAME ?? "owner";
const password = process.env.RC_TEST_PASSWORD;
if (!password) {
  throw new Error("Set RC_TEST_PASSWORD before running the multi-device test");
}

const edge =
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const browser = await chromium.launch({
  executablePath: edge,
  headless: true,
  args: ["--disable-gpu", "--disable-features=msEdgeFirstRunExperience"],
});

async function waitUntil(predicate, description, timeout = 15_000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 80));
  }
  throw new Error(`Timed out waiting for ${description}`);
}

function monitorTerminal(page) {
  const controls = [];
  page.on("websocket", (socket) => {
    if (!socket.url().includes("/ws/terminal/")) return;
    socket.on("framereceived", (event) => {
      if (typeof event.payload !== "string") return;
      try {
        const frame = JSON.parse(event.payload);
        if (frame && typeof frame === "object") controls.push(frame);
      } catch {
        // Binary frames are handled by xterm; only control frames are parsed.
      }
    });
  });
  return controls;
}

async function login(page) {
  await page.goto(baseUrl, { waitUntil: "networkidle" });
  await page.locator('input[name="username"]').fill(username);
  await page.locator('input[name="password"]').fill(password);
  await page.getByRole("button", { name: "进入控制台" }).click();
  await page.locator(".app-shell").waitFor({ state: "visible", timeout: 15_000 });
}

async function terminalContains(page, text) {
  await page.waitForFunction(
    (needle) =>
      document.querySelector(".xterm-rows")?.textContent?.includes(needle) ?? false,
    text,
    { timeout: 15_000 },
  );
}

async function sendLine(page, command) {
  await page.locator(".terminal-web-input").fill(command);
  await page.locator(".terminal-send-button").click();
}

const desktopContext = await browser.newContext({
  viewport: { width: 1280, height: 800 },
  locale: "zh-CN",
  colorScheme: "dark",
});
const mobileContext = await browser.newContext({
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 2,
  isMobile: true,
  hasTouch: true,
  locale: "zh-CN",
  colorScheme: "dark",
});

let conversationId = "";
try {
  const desktop = await desktopContext.newPage();
  const desktopControls = monitorTerminal(desktop);
  await login(desktop);
  const created = await desktop.evaluate(async () => {
    const response = await fetch("/api/conversations", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-RC-CSRF": "1",
      },
      body: JSON.stringify({
        mode: "terminal",
        title: "多设备共享终端自测",
      }),
    });
    return { status: response.status, body: await response.json() };
  });
  if (created.status !== 201) {
    throw new Error(`create terminal failed: ${JSON.stringify(created)}`);
  }
  conversationId = created.body.conversation.id;
  await desktop.evaluate((id) => {
    localStorage.setItem("rc_active_conversation", id);
  }, conversationId);
  await desktop.reload({ waitUntil: "networkidle" });
  await desktop
    .locator(`.workspace[data-conversation-id="${conversationId}"] .connection-pill.connected`)
    .waitFor({ state: "visible", timeout: 15_000 });

  await sendLine(desktop, "Write-Output ('DESKTOP_' + 'FIRST_MULTI')");
  await terminalContains(desktop, "DESKTOP_FIRST_MULTI");
  await desktop.waitForTimeout(350);
  const desktopReady = desktopControls.find(
    (frame) => frame.type === "ready" && frame.status === "running",
  );
  const desktopGeometry = desktopControls
    .filter((frame) => frame.type === "geometry")
    .at(-1);
  const desktopAlone = desktopGeometry ?? desktopReady;
  if (!desktopAlone) throw new Error("desktop never received terminal geometry");

  const mobile = await mobileContext.newPage();
  const mobileControls = monitorTerminal(mobile);
  await login(mobile);
  await mobile
    .locator(`.workspace[data-conversation-id="${conversationId}"] .connection-pill.connected`)
    .waitFor({ state: "visible", timeout: 15_000 });
  await terminalContains(mobile, "DESKTOP_FIRST_MULTI");
  console.log("PASS  phone joining a desktop terminal replays the existing screen");

  await waitUntil(
    () =>
      desktopControls.some(
        (frame) =>
          frame.type === "geometry" &&
          frame.cols === mobileControls.find((item) => item.type === "ready")?.cols &&
          frame.rows === mobileControls.find((item) => item.type === "ready")?.rows,
      ),
    "desktop to receive the shared geometry",
  );
  const mobileReady = mobileControls.find((frame) => frame.type === "ready");
  const desktopShared = desktopControls
    .filter((frame) => frame.type === "geometry")
    .at(-1);
  if (
    !mobileReady ||
    !desktopShared ||
    mobileReady.cols !== desktopShared.cols ||
    mobileReady.rows !== desktopShared.rows
  ) {
    throw new Error(
      `devices disagree on geometry: mobile=${JSON.stringify(mobileReady)} desktop=${JSON.stringify(desktopShared)}`,
    );
  }
  const renderedRows = await mobile.locator(".xterm-rows > div").count();
  if (renderedRows !== mobileReady.rows) {
    throw new Error(
      `mobile rendered ${renderedRows} rows, expected shared ${mobileReady.rows}`,
    );
  }
  console.log(
    `PASS  both devices use one shared geometry (${mobileReady.cols}x${mobileReady.rows})`,
  );

  await sendLine(mobile, "Write-Output ('MOBILE_' + 'LIVE_MULTI')");
  await terminalContains(mobile, "MOBILE_LIVE_MULTI");
  await terminalContains(desktop, "MOBILE_LIVE_MULTI");
  await sendLine(desktop, "Write-Output ('DESKTOP_' + 'AFTER_MOBILE')");
  await terminalContains(desktop, "DESKTOP_AFTER_MOBILE");
  await terminalContains(mobile, "DESKTOP_AFTER_MOBILE");
  console.log("PASS  input and live output are shared in both directions");

  const priorGeometryCount = desktopControls.filter(
    (frame) => frame.type === "geometry",
  ).length;
  await mobileContext.close();
  await waitUntil(
    () =>
      desktopControls
        .filter((frame) => frame.type === "geometry")
        .slice(priorGeometryCount)
        .some(
          (frame) =>
            frame.cols === desktopAlone.cols &&
            frame.rows === desktopAlone.rows,
        ),
    "desktop to regain its own geometry after phone disconnects",
  );
  console.log("PASS  desktop geometry recovers after the phone leaves");

  const result = await desktop.evaluate(async (id) => {
    const closed = await fetch(`/api/conversations/${id}/close`, {
      method: "POST",
      headers: { "X-RC-CSRF": "1" },
    });
    const deleted = await fetch(`/api/conversations/${id}`, {
      method: "DELETE",
      headers: { "X-RC-CSRF": "1" },
    });
    const logout = await fetch("/api/auth/logout", {
      method: "POST",
      headers: { "X-RC-CSRF": "1" },
    });
    return {
      closed: closed.status,
      deleted: deleted.status,
      logout: logout.status,
    };
  }, conversationId);
  if (
    result.closed !== 200 ||
    result.deleted !== 200 ||
    result.logout !== 200
  ) {
    throw new Error(`cleanup failed: ${JSON.stringify(result)}`);
  }
} finally {
  await desktopContext.close().catch(() => {});
  await mobileContext.close().catch(() => {});
  await browser.close();
}
