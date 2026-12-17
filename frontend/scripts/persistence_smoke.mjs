import { chromium } from "playwright-core";
import { mkdtempSync } from "node:fs";
import { rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

const baseUrl = process.argv[2] ?? "http://127.0.0.1:8000";
const username = process.env.RC_TEST_USERNAME ?? "owner";
const password = process.env.RC_TEST_PASSWORD;
if (!password) {
  throw new Error("Set RC_TEST_PASSWORD before running the persistence smoke test");
}

const edge =
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const profile = mkdtempSync(join(tmpdir(), "remote-console-edge-"));
const options = {
  executablePath: edge,
  headless: true,
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 2,
  isMobile: true,
  hasTouch: true,
  locale: "zh-CN",
  colorScheme: "dark",
  args: ["--disable-gpu", "--disable-features=msEdgeFirstRunExperience"],
};

async function openEdge() {
  return chromium.launchPersistentContext(profile, options);
}

try {
  let context = await openEdge();
  let page = context.pages()[0] ?? (await context.newPage());
  await page.goto(baseUrl, { waitUntil: "networkidle" });
  await page.locator('input[name="username"]').fill(username);
  await page.locator('input[name="password"]').fill(password);
  await page.getByRole("button", { name: "进入控制台" }).click();
  await page.locator(".app-shell").waitFor({ state: "visible", timeout: 15_000 });
  console.log("PASS  Edge login with username and password only");
  // Closing the whole browser process does not send the app's logout request.
  await context.close();

  context = await openEdge();
  page = context.pages()[0] ?? (await context.newPage());
  await page.goto(baseUrl, { waitUntil: "networkidle" });
  await page.locator(".app-shell").waitFor({ state: "visible", timeout: 15_000 });
  const me = await page.evaluate(async () => {
    const response = await fetch("/api/auth/me", { credentials: "same-origin" });
    return { status: response.status, body: await response.json() };
  });
  if (me.status !== 200 || me.body.user.username !== username) {
    throw new Error(`persistent login failed: ${JSON.stringify(me)}`);
  }
  if (await page.locator('input[name="password"]').count()) {
    throw new Error("login form unexpectedly reappeared");
  }
  console.log("PASS  Edge was fully closed and reopened; login remained valid");
  await page.evaluate(() =>
    fetch("/api/auth/logout", {
      method: "POST",
      headers: { "X-RC-CSRF": "1" },
    }),
  );
  await context.close();
} finally {
  await rm(profile, { recursive: true, force: true });
}
