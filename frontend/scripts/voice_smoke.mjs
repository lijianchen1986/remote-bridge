import { chromium } from "playwright-core";
import { resolve } from "node:path";

const baseUrl = process.argv[2] ?? "http://127.0.0.1:8100";
const username = process.env.RC_TEST_USERNAME ?? "owner";
const password = process.env.RC_TEST_PASSWORD;
if (!password) {
  throw new Error("Set RC_TEST_PASSWORD before running the voice smoke test");
}
const root = resolve(import.meta.dirname, "../..");
const audioFile = resolve(root, "artifacts/voice-test.wav");
const edge =
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const browser = await chromium.launch({
  executablePath: edge,
  headless: true,
  args: [
    "--disable-gpu",
    "--use-fake-ui-for-media-stream",
    "--use-fake-device-for-media-stream",
    `--use-file-for-fake-audio-capture=${audioFile}`,
  ],
});
const context = await browser.newContext({
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 2,
  isMobile: true,
  hasTouch: true,
  locale: "zh-CN",
  permissions: ["microphone"],
});
const page = await context.newPage();
const sentTerminalFrames = [];
page.on("websocket", (socket) => {
  if (socket.url().includes("/ws/terminal/")) {
    socket.on("framesent", (event) => sentTerminalFrames.push(String(event.payload)));
  }
});

async function pointer(type, x, y = 730) {
  await page.locator(".voice-hold-button").dispatchEvent(type, {
    pointerId: 7,
    pointerType: "touch",
    isPrimary: true,
    button: 0,
    buttons: type === "pointerup" ? 0 : 1,
    clientX: x,
    clientY: y,
  });
}

async function waitVoiceReady() {
  await page
    .locator(".voice-hold-button", { hasText: "按住 说话" })
    .waitFor({ state: "visible", timeout: 25_000 });
}

let conversationId;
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
    { title: "豆包语音输入自测", cwd: root },
  );
  if (created.status !== 201) throw new Error(JSON.stringify(created));
  conversationId = created.body.conversation.id;
  await page.reload({ waitUntil: "networkidle" });
  await page.locator(".terminal-web-input").waitFor({ state: "visible" });
  await page.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 15_000,
  });

  await page.getByRole("button", { name: "切换到语音输入" }).click();
  await waitVoiceReady();
  const voiceModeGeometry = await page.evaluate(() => {
    const composer = document.querySelector(".terminal-web-composer")?.getBoundingClientRect();
    const trigger = document.querySelector(".voice-return")?.getBoundingClientRect();
    const hold = document.querySelector(".voice-hold-button")?.getBoundingClientRect();
    if (!composer || !trigger || !hold) return null;
    const centerX = trigger.left + trigger.width / 2;
    const centerY = trigger.top + trigger.height / 2;
    const radius = 16;
    return {
      leftGap: centerX - radius - composer.left,
      rightGap: hold.left - (centerX + radius),
      topGap: centerY - radius - hold.top,
      bottomGap: hold.bottom - (centerY + radius),
    };
  });
  if (
    !voiceModeGeometry ||
    Math.abs(voiceModeGeometry.leftGap - voiceModeGeometry.rightGap) > 1 ||
    Math.abs(voiceModeGeometry.topGap - voiceModeGeometry.bottomGap) > 1
  ) {
    throw new Error(`voice-mode keyboard icon is not centered: ${JSON.stringify(voiceModeGeometry)}`);
  }
  console.log("PASS  microphone permission, PCM worklet and Doubao session are ready");

  const beforeCancelFrames = sentTerminalFrames.length;
  await pointer("pointerdown", 300);
  await page.locator(".voice-drag-overlay").waitFor({ state: "visible" });
  await page.getByText("松开取消").waitFor({ state: "visible" });
  await page.getByText("转文字").waitFor({ state: "visible" });
  await page.screenshot({
    path: resolve(root, "artifacts/08-voice-recording-mobile.png"),
  });
  await pointer("pointermove", 190);
  await page.locator(".voice-zone-cancel.active").waitFor({ state: "visible" });
  await pointer("pointerup", 190);
  await page.getByText("已取消本次录音", { exact: false }).waitFor({
    state: "visible",
    timeout: 10_000,
  });
  if (sentTerminalFrames.length !== beforeCancelFrames) {
    throw new Error("cancelled voice input sent data to the terminal");
  }
  console.log("PASS  left swipe cancels locally and sends nothing to the terminal");

  await waitVoiceReady();
  await pointer("pointerdown", 300);
  await page.waitForTimeout(3200);
  await pointer("pointermove", 405);
  await page.locator(".voice-zone-text.active").waitFor({ state: "visible" });
  await pointer("pointerup", 405);
  const composer = page.locator(".terminal-web-input");
  await composer.waitFor({ state: "visible", timeout: 35_000 });
  await page.waitForFunction(
    () => {
      const input = document.querySelector(".terminal-web-input");
      return input instanceof HTMLTextAreaElement && input.value.trim().length > 0;
    },
    undefined,
    { timeout: 35_000 },
  );
  const converted = await composer.inputValue();
  if (!converted.includes("查看")) {
    throw new Error(`unexpected converted text: ${converted}`);
  }
  console.log(`PASS  right swipe returns editable text: ${converted}`);

  await composer.fill("");
  await page.getByRole("button", { name: "切换到语音输入" }).click();
  await waitVoiceReady();
  sentTerminalFrames.length = 0;
  await pointer("pointerdown", 300);
  await page.waitForTimeout(3200);
  await pointer("pointerup", 300);
  await page.getByText("已发送：", { exact: false }).waitFor({
    state: "visible",
    timeout: 35_000,
  });
  const directFrames = sentTerminalFrames.filter((payload) => {
    try {
      return JSON.parse(payload).type === "input";
    } catch {
      return false;
    }
  });
  if (!directFrames.some((payload) => payload.includes("查看"))) {
    throw new Error(`direct voice send missing from terminal frames: ${JSON.stringify(directFrames)}`);
  }
  console.log("PASS  center release transcribes and directly submits to terminal");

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
