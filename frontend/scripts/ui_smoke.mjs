import { chromium } from "playwright-core";
import { mkdirSync } from "node:fs";
import { resolve } from "node:path";

const baseUrl = process.argv[2] ?? "http://127.0.0.1:8000";
const username = process.env.RC_TEST_USERNAME ?? "owner";
const password = process.env.RC_TEST_PASSWORD;
if (!password) {
  throw new Error("Set RC_TEST_PASSWORD before running the Edge UI smoke test");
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
const errors = [];
page.on("console", (message) => {
  if (message.type() === "error") errors.push(message.text());
});
page.on("pageerror", (error) => errors.push(error.message));

try {
  await page.goto(baseUrl, { waitUntil: "networkidle" });
  await page.locator('input[name="password"]').waitFor({ state: "visible" });
  await page.screenshot({ path: resolve(artifacts, "01-login-mobile.png") });
  await page.locator('input[name="username"]').fill(username);
  await page.locator('input[name="password"]').fill(password);
  await page.getByRole("button", { name: "进入控制台" }).click();
  await page.locator(".app-shell").waitFor({ state: "visible", timeout: 15_000 });
  errors.length = 0;
  console.log("PASS  Edge mobile viewport: password-only login");

  const conversationTitle = `交互终端自测 ${Date.now()}`;
  if (await page.locator(".empty-workspace").isVisible()) {
    await page.locator(".empty-workspace .primary-button").click();
  } else {
    await page.locator(".menu-button, .empty-menu").first().click();
    await page.locator(".sidebar.open .new-chat-button").click();
  }
  await page.locator("#new-title").fill(conversationTitle);
  if (await page.getByText("服务端会在这个目录启动", { exact: false }).count()) {
    throw new Error("obsolete new-session explanation is still displayed");
  }
  if (await page.locator('.modal-card input[placeholder*="默认目录"]').count()) {
    throw new Error("working directory is still a manual-only text input");
  }
  await page.locator(".directory-browse-button").click();
  await page.locator(".directory-card").waitFor({ state: "visible" });
  await page.locator(".directory-list .directory-entry").first().waitFor({
    state: "visible",
    timeout: 10_000,
  });
  const directoryPath = await page.locator(".directory-path-bar code").textContent();
  if (!directoryPath?.includes("remote-ssh")) {
    throw new Error(`unexpected default directory: ${directoryPath}`);
  }
  if (!(await page.locator(".directory-list .directory-entry").count())) {
    throw new Error("directory chooser did not list child folders");
  }
  if (await page.getByRole("button", { name: "使用默认目录" }).count()) {
    throw new Error("obsolete default-directory action is still displayed");
  }
  if (await page.getByText("服务端默认目录", { exact: false }).count()) {
    throw new Error("obsolete default-directory wording is still displayed");
  }
  const directoryLayout = await page.evaluate(() => {
    const drives = document.querySelector(".directory-drives")?.getBoundingClientRect();
    const list = document.querySelector(".directory-list")?.getBoundingClientRect();
    const selection = document.querySelector(".directory-selection")?.getBoundingClientRect();
    return {
      drivesOverlap: !!drives && !!list && drives.bottom > list.top + 1,
      selectionHeight: selection?.height ?? 999,
    };
  });
  if (directoryLayout.drivesOverlap || directoryLayout.selectionHeight > 44) {
    throw new Error(`directory layout is not compact/overlap-free: ${JSON.stringify(directoryLayout)}`);
  }
  await page.screenshot({ path: resolve(artifacts, "09-directory-picker-mobile.png") });
  await page.getByRole("button", { name: "选择此文件夹" }).click();
  await page.locator(".directory-card").waitFor({ state: "hidden" });
  if (!(await page.locator(".directory-selection strong").textContent())?.includes("remote-ssh")) {
    throw new Error("chosen directory was not returned to the new-session form");
  }
  if (await page.locator(".mode-picker").count()) {
    throw new Error("obsolete conversation mode picker is still displayed");
  }
  if (await page.getByText("文字对话", { exact: true }).count()) {
    throw new Error("obsolete text-chat option is still displayed");
  }
  await page.getByRole("button", { name: "启动会话" }).click();
  await page.locator(".terminal-pane .xterm-screen").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  await page.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  await page.locator(".terminal-web-input").waitFor({ state: "visible" });
  console.log("PASS  Windows directory picker selects cwd; new session opens as interactive terminal");
  await page.screenshot({ path: resolve(artifacts, "02-console-mobile.png") });

  // Re-selecting the active terminal must keep the existing live connection.
  await page.locator(".menu-button").click();
  await page
    .locator(".sidebar.open .conversation-main", { hasText: conversationTitle })
    .click();
  await page.locator(".sidebar.open").waitFor({ state: "hidden" });
  await page.waitForTimeout(300);
  await page.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 5_000,
  });
  console.log("PASS  clicking the active terminal again keeps it connected");

  await page.locator(".terminal-web-input").fill("Write-Output 'KEEP_STOPPED_SCREEN'");
  await page.locator(".terminal-send-button").click();
  await page.waitForFunction(
    () => document.querySelector(".xterm-rows")?.textContent?.includes("KEEP_STOPPED_SCREEN"),
    undefined,
    { timeout: 10_000 },
  );
  await page.locator(".action-button.stop-terminal").click();
  await page.getByRole("button", { name: "确认停止" }).click();
  await page.locator(".connection-pill.closed").waitFor({
    state: "visible",
    timeout: 10_000,
  });
  await page.getByRole("button", { name: "启动终端" }).waitFor({
    state: "visible",
  });
  if (!(await page.locator(".xterm-rows").textContent())?.includes("KEEP_STOPPED_SCREEN")) {
    throw new Error("stopped terminal no longer shows its previous screen");
  }
  if (await page.locator(".terminal-stopped-bar").count()) {
    throw new Error("obsolete stopped-terminal footer is still displayed");
  }
  const stoppedId = await page.locator(".workspace").getAttribute("data-conversation-id");
  await page.getByRole("button", { name: "启动终端" }).click();
  await page.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  if (
    (await page.locator(".workspace").getAttribute("data-conversation-id")) !==
    stoppedId
  ) {
    throw new Error("restarting the terminal created a different workspace");
  }
  console.log("PASS  stopping keeps terminal entity; restart launches a fresh process in place");
  await page.locator(".action-button.stop-terminal").click();
  await page.getByRole("button", { name: "确认停止" }).click();
  await page.locator(".connection-pill.closed").waitFor({ state: "visible" });

  await page.locator(".menu-button").click();
  await page.locator(".sidebar.open .foot-button", { hasText: "账户与密码" }).click();
  await page.locator(".account-card").waitFor({ state: "visible" });
  if (await page.getByText("登录设备").count()) {
    throw new Error("removed device-management UI is still present");
  }
  await page.locator(".account-card").getByRole("button", { name: "取消" }).click();
  console.log("PASS  account settings remain available");

  const conversations = await page.evaluate(async () =>
    (await (await fetch("/api/conversations")).json()).conversations,
  );
  for (const conversation of conversations.filter(
    (item) => item.title === conversationTitle,
  )) {
    await page.evaluate(
      async (id) =>
        fetch(`/api/conversations/${id}`, {
          method: "DELETE",
          headers: { "X-RC-CSRF": "1" },
        }),
      conversation.id,
    );
  }
  await page.evaluate(() =>
    fetch("/api/auth/logout", {
      method: "POST",
      headers: { "X-RC-CSRF": "1" },
    }),
  );
  if (errors.length) throw new Error(`browser errors: ${errors.join(" | ")}`);
} finally {
  await browser.close();
}
