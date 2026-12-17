import { chromium } from "playwright-core";
import { mkdirSync } from "node:fs";
import { resolve } from "node:path";

const baseUrl = process.argv[2] ?? "http://127.0.0.1:8100";
const username = process.env.RC_TEST_USERNAME ?? "owner";
const password = process.env.RC_TEST_PASSWORD;
if (!password) {
  throw new Error("Set RC_TEST_PASSWORD before running the terminal UI smoke test");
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
page.on("pageerror", (error) => errors.push(error.message));
const sentTerminalFrames = [];
page.on("websocket", (socket) => {
  if (!socket.url().includes("/ws/terminal/")) return;
  socket.on("framesent", (event) => {
    sentTerminalFrames.push(String(event.payload));
  });
});

async function terminalContains(text, timeout = 15_000) {
  await page.waitForFunction(
    (needle) =>
      document.querySelector(".xterm-rows")?.textContent?.includes(needle) ?? false,
    text,
    { timeout },
  );
}

async function sendLine(command) {
  const composer = page.locator(".terminal-web-input");
  await composer.fill(command);
  await page.locator(".terminal-send-button").click();
}

async function swipeTerminal(fromRatio, toRatio) {
  const client = await context.newCDPSession(page);
  const box = await page.locator(".xterm-host").boundingBox();
  if (!box) throw new Error("terminal host is not visible for touch scrolling");
  const x = box.x + box.width / 2;
  const fromY = box.y + box.height * fromRatio;
  const toY = box.y + box.height * toRatio;
  try {
    await client.send("Input.dispatchTouchEvent", {
      type: "touchStart",
      touchPoints: [{ x, y: fromY }],
    });
    for (let step = 1; step <= 12; step += 1) {
      await client.send("Input.dispatchTouchEvent", {
        type: "touchMove",
        touchPoints: [{ x, y: fromY + ((toY - fromY) * step) / 12 }],
      });
      await page.waitForTimeout(20);
    }
    await client.send("Input.dispatchTouchEvent", {
      type: "touchEnd",
      touchPoints: [],
    });
  } finally {
    await client.detach();
  }
}

try {
  await page.goto(baseUrl, { waitUntil: "networkidle" });
  await page.locator('input[name="username"]').fill(username);
  await page.locator('input[name="password"]').fill(password);
  await page.getByRole("button", { name: "进入控制台" }).click();
  await page.locator(".app-shell").waitFor({ state: "visible", timeout: 15_000 });
  errors.length = 0;

  if (await page.locator(".empty-workspace").isVisible()) {
    await page.locator(".empty-workspace .primary-button").click();
  } else {
    await page.locator(".menu-button").click();
    await page.locator(".sidebar.open .new-chat-button").click();
  }
  await page.locator("#new-title").fill("Codex 交互终端自测");
  if (await page.locator(".mode-picker").count()) {
    throw new Error("obsolete terminal/chat mode picker is still present");
  }
  const createdResponse = page.waitForResponse(
    (response) =>
      response.url().endsWith("/api/conversations") &&
      response.request().method() === "POST",
  );
  await page.getByRole("button", { name: "启动会话" }).click();
  const conversation = (await (await createdResponse).json()).conversation;
  if (conversation.mode !== "terminal") {
    throw new Error(`expected terminal mode, received ${conversation.mode}`);
  }
  const workspace = page.locator(
    `.workspace[data-conversation-id="${conversation.id}"]`,
  );
  await workspace.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  await workspace.locator(".xterm-screen").waitFor({ state: "visible" });
  await page.locator(".terminal-web-input").waitFor({ state: "visible" });
  console.log("PASS  Edge mobile viewport: xterm terminal connects over WSS");

  const voiceGeometry = await page.evaluate(() => {
    const composer = document.querySelector(".terminal-web-composer")?.getBoundingClientRect();
    const trigger = document.querySelector(".voice-trigger")?.getBoundingClientRect();
    const input = document.querySelector(".terminal-web-input")?.getBoundingClientRect();
    if (!composer || !trigger || !input) return null;
    const centerX = trigger.left + trigger.width / 2;
    const centerY = trigger.top + trigger.height / 2;
    const radius = 16;
    return {
      leftGap: centerX - radius - composer.left,
      rightGap: input.left - (centerX + radius),
      topGap: centerY - radius - input.top,
      bottomGap: input.bottom - (centerY + radius),
    };
  });
  if (
    !voiceGeometry ||
    Math.abs(voiceGeometry.leftGap - voiceGeometry.rightGap) > 1 ||
    Math.abs(voiceGeometry.topGap - voiceGeometry.bottomGap) > 1
  ) {
    throw new Error(`voice icon is not centered: ${JSON.stringify(voiceGeometry)}`);
  }
  console.log("PASS  voice circle has equal left/right and top/bottom spacing");

  await sendLine(`[Console]::Write("$([char]27)[?1004h")`);
  await page.waitForTimeout(350);
  sentTerminalFrames.length = 0;
  await page.evaluate(() => {
    const input = document.querySelector(".xterm-helper-textarea");
    if (input instanceof HTMLTextAreaElement) input.focus();
    window.dispatchEvent(new Event("blur"));
  });
  await page.waitForTimeout(250);
  const leakedFocusReport = sentTerminalFrames.some((payload) => {
    try {
      const data = JSON.parse(payload).data;
      return typeof data === "string" && /\u001b\[[IO]/.test(data);
    } catch {
      return false;
    }
  });
  if (leakedFocusReport) {
    throw new Error("terminal focus report leaked as command input");
  }

  if (await page.locator(".terminal-shortcuts").count()) {
    throw new Error("terminal shortcut rail should be hidden in web input mode");
  }
  // Default composer mode: tapping the display must not focus xterm's hidden
  // input. Only the explicit raw-keyboard switch changes that behaviour.
  const screenBox = await page.locator(".xterm-screen").boundingBox();
  if (!screenBox) throw new Error("terminal screen is not visible");
  await page.touchscreen.tap(screenBox.x + 80, screenBox.y + 35);
  await page.waitForTimeout(100);
  const terminalTapReleased = await page.evaluate(
    () =>
      !document.activeElement?.classList.contains("xterm-helper-textarea"),
  );
  if (!terminalTapReleased) {
    throw new Error("tapping the terminal focused the raw xterm input");
  }
  await page.locator(".input-mode-toggle", { hasText: "终端按键" }).click();
  await page.locator(".terminal-shortcuts").waitFor({ state: "visible" });
  if (await page.locator(".terminal-web-input").count()) {
    throw new Error("web input remained visible in terminal key mode");
  }
  for (const label of ["Esc", "Tab", "⌫", "Enter", "↑", "↓", "←", "→"]) {
    if (!(await page.locator(".terminal-shortcuts button", { hasText: label }).count())) {
      throw new Error(`terminal key mode is missing ${label}`);
    }
  }
  await page.touchscreen.tap(screenBox.x + 80, screenBox.y + 35);
  await page.waitForTimeout(100);
  const rawKeyboardFocused = await page.evaluate(
    () =>
      document.activeElement?.classList.contains("xterm-helper-textarea") ??
      false,
  );
  if (!rawKeyboardFocused) {
    throw new Error("terminal key mode did not focus xterm input");
  }
  await page.locator(".input-mode-toggle", { hasText: "网页输入" }).click();
  await page.locator(".terminal-web-input").waitFor({ state: "visible" });
  if (await page.locator(".terminal-shortcuts").count()) {
    throw new Error("terminal shortcut rail remained visible after returning to web input");
  }
  // A swipe is for scrolling. Even if xterm focused its input during the
  // gesture, the end of a drag must release it instead of leaving the
  // virtual keyboard open.
  const keyboardBlurred = await page.evaluate(() => {
    const host = document.querySelector(".xterm-host");
    const input = document.querySelector(".xterm-helper-textarea");
    if (!(host instanceof HTMLElement) || !(input instanceof HTMLTextAreaElement)) {
      return false;
    }
    input.focus();
    const touch = (x, y) =>
      new Touch({
        identifier: 1,
        target: host,
        clientX: x,
        clientY: y,
      });
    host.dispatchEvent(
      new TouchEvent("touchstart", {
        touches: [touch(150, 320)],
        changedTouches: [touch(150, 320)],
        bubbles: true,
      }),
    );
    host.dispatchEvent(
      new TouchEvent("touchmove", {
        touches: [touch(150, 255)],
        changedTouches: [touch(150, 255)],
        bubbles: true,
      }),
    );
    host.dispatchEvent(
      new TouchEvent("touchend", {
        touches: [],
        changedTouches: [touch(150, 255)],
        bubbles: true,
      }),
    );
    return document.activeElement !== input;
  });
  if (!keyboardBlurred) {
    throw new Error("dragging the terminal left the virtual keyboard focused");
  }
  // A shorter visual viewport simulates a phone keyboard opening. The header
  // and menu button must remain inside the visible range.
  await page.setViewportSize({ width: 390, height: 560 });
  await page.waitForTimeout(250);
  const headerBox = await page.locator(".workspace-head").boundingBox();
  const menuBox = await page.locator(".menu-button").boundingBox();
  const keyboardLayout = await page.evaluate(() => {
    const keys = document
      .querySelector(".terminal-web-composer")
      ?.getBoundingClientRect();
    return {
      open: document.documentElement.classList.contains("keyboard-open"),
      appHeight: getComputedStyle(document.documentElement)
        .getPropertyValue("--app-height")
        .trim(),
      keysBottom: keys?.bottom ?? -1,
      viewportHeight: window.innerHeight,
    };
  });
  if (
    !headerBox ||
    !menuBox ||
    headerBox.y < -1 ||
    menuBox.y < 0 ||
    menuBox.y + menuBox.height > 560 ||
    !keyboardLayout.open ||
    Math.abs(keyboardLayout.keysBottom - keyboardLayout.viewportHeight) > 2
  ) {
    throw new Error(
      `keyboard layout invalid: ${JSON.stringify({ headerBox, menuBox, keyboardLayout })}`,
    );
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForTimeout(250);
  console.log("PASS  keyboard-height shrink keeps header, menu and composer row visible");
  console.log("PASS  focus reports are filtered and leaving the app cannot inject input");

  await sendLine("Write-Output 'TERM_UI_OK'");
  await terminalContains("TERM_UI_OK");
  console.log("PASS  xterm renders streamed ConPTY output");

  await sendLine("1..160 | ForEach-Object { 'SCROLL_ROW_' + $_ }");
  await terminalContains("SCROLL_ROW_160");
  const visibleRowsBefore = await page.evaluate(() =>
    [...(document.querySelector(".xterm-rows")?.textContent ?? "").matchAll(/SCROLL_ROW_(\d+)/g)]
      .map((match) => Number(match[1])),
  );
  const oldestBefore = Math.min(...visibleRowsBefore);
  sentTerminalFrames.length = 0;
  await swipeTerminal(0.28, 0.72);
  await page.waitForFunction(
    (previousOldest) => {
      const values = [
        ...(document.querySelector(".xterm-rows")?.textContent ?? "").matchAll(
          /SCROLL_ROW_(\d+)/g,
        ),
      ].map((match) => Number(match[1]));
      return values.length > 0 && Math.min(...values) < previousOldest - 4;
    },
    oldestBefore,
    { timeout: 5_000 },
  );
  await swipeTerminal(0.72, 0.28);
  await terminalContains("SCROLL_ROW_160");
  const scrollInjectedInput = sentTerminalFrames.some((payload) => {
    try {
      return JSON.parse(payload).type === "input";
    } catch {
      return false;
    }
  });
  if (scrollInjectedInput) {
    throw new Error("touch scrolling injected input into the terminal");
  }
  console.log("PASS  touch swipes scroll terminal history with inertia and do not send input");

  await sendLine(
    `python -c "import sys,time;sys.stdout.write('\\x1b[?1049h\\x1b[2J\\x1b[3;5HFULLSCREEN_TUI_OK');sys.stdout.flush();time.sleep(1.2);sys.stdout.write('\\x1b[?1049l')"`,
  );
  await terminalContains("FULLSCREEN_TUI_OK");
  await page.screenshot({ path: resolve(artifacts, "05-terminal-mobile.png") });
  console.log("PASS  alternate screen and cursor-positioned TUI content is rendered");
  await page.waitForTimeout(1400);

  await sendLine("Start-Sleep 20");
  await page.waitForTimeout(450);
  await page.locator(".action-button.interrupt").click();
  await page.waitForTimeout(500);
  await sendLine("Write-Output 'AFTER_RAW_CTRLC'");
  await terminalContains("AFTER_RAW_CTRLC");
  console.log("PASS  header interrupt sends raw Ctrl+C and keeps the session");

  const composer = page.locator(".terminal-web-input");
  await composer.fill("native-delete-check");
  await composer.press("End");
  await page.keyboard.press("Backspace");
  if ((await composer.inputValue()) !== "native-delete-chec") {
    throw new Error("native web input backspace did not edit the draft");
  }
  await composer.fill("");
  console.log("PASS  native web input owns deletion; old shortcut bar is absent");

  // Refreshing replays the saved raw terminal stream. xterm must not answer
  // terminal queries embedded in that replay or send focus reports back.
  sentTerminalFrames.length = 0;
  await page.reload({ waitUntil: "networkidle" });
  await page.locator(".terminal-web-input").waitFor({ state: "visible" });
  await page.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  await terminalContains("AFTER_RAW_CTRLC");
  await page.waitForTimeout(350);
  const injectedAfterRefresh = sentTerminalFrames.filter((payload) => {
    try {
      return JSON.parse(payload).type === "input";
    } catch {
      return false;
    }
  });
  if (injectedAfterRefresh.length) {
    throw new Error(
      `refresh injected ${injectedAfterRefresh.length} input frame(s): ${JSON.stringify(injectedAfterRefresh)}`,
    );
  }
  console.log("PASS  browser refresh replays screen without sending terminal replies or garbage");

  // Simulates the pageshow/BFCache resume signal used by an installed app.
  sentTerminalFrames.length = 0;
  await page.evaluate(() =>
    window.dispatchEvent(new Event("remote-console-resume")),
  );
  await page.locator(".connection-pill.connected").waitFor({
    state: "visible",
    timeout: 15_000,
  });
  await terminalContains("AFTER_RAW_CTRLC");
  await page.waitForTimeout(250);
  const injectedOnResume = sentTerminalFrames.filter((payload) => {
    try {
      return JSON.parse(payload).type === "input";
    } catch {
      return false;
    }
  });
  if (injectedOnResume.length) {
    throw new Error(`resume injected input: ${JSON.stringify(injectedOnResume)}`);
  }
  console.log("PASS  foreground resume reconnects and replays without injecting input");

  await workspace.locator(".action-button.stop-terminal").click();
  await page.getByRole("button", { name: "确认停止" }).click();
  await workspace.locator(".connection-pill.closed").waitFor({
    state: "visible",
    timeout: 10_000,
  });
  console.log("PASS  closing an interactive terminal ends the session");

  const result = await page.evaluate(async (id) => {
    const deleted = await fetch(`/api/conversations/${id}`, {
      method: "DELETE",
      headers: { "X-RC-CSRF": "1" },
    });
    const logout = await fetch("/api/auth/logout", {
      method: "POST",
      headers: { "X-RC-CSRF": "1" },
    });
    return { deleted: deleted.status, logout: logout.status };
  }, conversation.id);
  if (result.deleted !== 200 || result.logout !== 200) {
    throw new Error(`cleanup failed: ${JSON.stringify(result)}`);
  }
  if (errors.length) throw new Error(`page errors: ${errors.join(" | ")}`);
} finally {
  await browser.close();
}
