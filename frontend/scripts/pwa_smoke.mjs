import { chromium } from "playwright-core";
import { mkdirSync, mkdtempSync } from "node:fs";
import { rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const baseUrl = process.argv[2] ?? "http://127.0.0.1:8100";
const username = process.env.RC_TEST_USERNAME ?? "owner";
const password = process.env.RC_TEST_PASSWORD;
if (!password) {
  throw new Error("Set RC_TEST_PASSWORD before running the PWA smoke test");
}
const root = resolve(import.meta.dirname, "../..");
const artifacts = resolve(root, "artifacts");
mkdirSync(artifacts, { recursive: true });
const edge =
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const browser = await chromium.launch({
  executablePath: edge,
  headless: true,
});

async function login(page) {
  await page.goto(baseUrl, { waitUntil: "networkidle" });
  await page.locator('input[name="username"]').fill(username);
  await page.locator('input[name="password"]').fill(password);
  await page.getByRole("button", { name: "进入控制台" }).click();
  await page.locator(".app-shell").waitFor({ state: "visible", timeout: 15_000 });
}

async function logout(page) {
  await page.evaluate(() =>
    fetch("/api/auth/logout", {
      method: "POST",
      headers: { "X-RC-CSRF": "1" },
    }),
  );
}

const androidProfile = mkdtempSync(join(tmpdir(), "remote-console-pwa-"));
const android = await chromium.launchPersistentContext(androidProfile, {
  executablePath: edge,
  headless: true,
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 2,
  isMobile: true,
  hasTouch: true,
  locale: "zh-CN",
  userAgent:
    "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36 EdgA/159.0.0.0",
});
const androidPage = android.pages()[0] ?? (await android.newPage());
await androidPage.addInitScript(() => {
  window.__remoteConsoleInstall = { promptSeen: false };
  window.addEventListener("beforeinstallprompt", () => {
    window.__remoteConsoleInstall.promptSeen = true;
  });
});
try {
  await login(androidPage);
  const pwa = await androidPage.evaluate(async () => {
    const registration = await navigator.serviceWorker.ready;
    const manifestResponse = await fetch("/manifest.webmanifest");
    const manifest = await manifestResponse.json();
    const iconSizes = await Promise.all(
      manifest.icons.map(
        (item) =>
          new Promise((resolveIcon, rejectIcon) => {
            const image = new Image();
            image.onload = () =>
              resolveIcon({
                src: item.src,
                width: image.naturalWidth,
                height: image.naturalHeight,
              });
            image.onerror = rejectIcon;
            image.src = item.src;
          }),
      ),
    );
    const keys = await caches.keys();
    const cachedPaths = [];
    for (const key of keys) {
      const cache = await caches.open(key);
      for (const request of await cache.keys()) {
        cachedPaths.push(new URL(request.url).pathname);
      }
    }
    return {
      manifest,
      iconSizes,
      scope: registration.scope,
      activeWorker: !!registration.active,
      cachedPaths,
    };
  });
  if (
    pwa.manifest.display !== "standalone" ||
    pwa.manifest.short_name !== "远桥" ||
    !pwa.activeWorker ||
    !pwa.scope.endsWith("/")
  ) {
    throw new Error(`invalid PWA metadata: ${JSON.stringify(pwa)}`);
  }
  const dimensions = pwa.iconSizes.map((item) => `${item.width}x${item.height}`);
  if (!dimensions.includes("192x192") || !dimensions.includes("512x512")) {
    throw new Error(`invalid icon sizes: ${dimensions.join(", ")}`);
  }
  if (pwa.cachedPaths.some((path) => path.startsWith("/api/") || path.startsWith("/ws/"))) {
    throw new Error(`sensitive endpoint was cached: ${JSON.stringify(pwa.cachedPaths)}`);
  }
  console.log("PASS  manifest, 192/512 icons, standalone mode and active service worker");
  console.log("PASS  service worker caches only app shell assets");
  if (!(await androidPage.evaluate(() => !!navigator.serviceWorker.controller))) {
    await androidPage.reload({ waitUntil: "networkidle" });
    await androidPage.waitForFunction(() => !!navigator.serviceWorker.controller);
  }

  await androidPage.waitForFunction(
    () => window.__remoteConsoleInstall.promptSeen === true,
    undefined,
    { timeout: 8_000 },
  );
  await androidPage.locator(".menu-button, .empty-menu").first().click();
  await androidPage
    .locator(".sidebar.open .account-install-button")
    .waitFor({ state: "visible" });
  console.log("PASS  Android receives install prompt and shows install button");

  await android.setOffline(true);
  await androidPage.reload({ waitUntil: "domcontentloaded" });
  await androidPage.getByText("电脑暂时离线").waitFor({
    state: "visible",
    timeout: 10_000,
  });
  await android.setOffline(false);
  console.log("PASS  installed shell opens offline and explains that the PC is offline");
  await android.setOffline(false);
  await androidPage.goto(baseUrl, { waitUntil: "networkidle" });
  await logout(androidPage);
} finally {
  await android.close();
  await rm(androidProfile, { recursive: true, force: true });
}

const apple = await browser.newContext({
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 3,
  isMobile: true,
  hasTouch: true,
  locale: "zh-CN",
  userAgent:
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.2 Mobile/15E148 Safari/604.1",
});
const applePage = await apple.newPage();
try {
  await login(applePage);
  await applePage.locator(".menu-button, .empty-menu").first().click();
  await applePage
    .locator(".sidebar.open .account-install-button")
    .click();
  await applePage.getByRole("heading", { name: "把远桥放到主屏幕" }).waitFor({
    state: "visible",
  });
  await applePage.getByText("选择“添加到主屏幕”").waitFor({ state: "visible" });
  await applePage.screenshot({
    path: resolve(artifacts, "07-install-guide-ios.png"),
  });
  console.log("PASS  iPhone shows Safari Add to Home Screen guidance");
  await logout(applePage);
} finally {
  await apple.close();
  await browser.close();
}
