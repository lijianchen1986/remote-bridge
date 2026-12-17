<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import { DoubaoSpeechClient, type SpeechSession } from "./speech";
import type { ConnectionState } from "./types";

const props = defineProps<{
  conversationId: string;
  closed: boolean;
}>();

const emit = defineEmits<{
  connection: [state: ConnectionState];
  unauthorized: [];
}>();

const host = ref<HTMLElement | null>(null);
const composerInput = ref<HTMLTextAreaElement | null>(null);
const draft = ref("");
const rawKeyboardMode = ref(false);
const connected = ref(false);
const inputMode = ref<"text" | "voice">("text");
const voiceState = ref<
  "idle" | "preparing" | "ready" | "recording" | "transcribing" | "error"
>("idle");
const voiceError = ref("");
const voiceFeedback = ref("");
const voiceDrag = ref<"center" | "cancel" | "text">("center");
const voiceDuration = ref(0);
let terminal: Terminal | null = null;
let terminalHelper: HTMLTextAreaElement | null = null;
let fitAddon: FitAddon | null = null;
let socket: WebSocket | null = null;
let observer: ResizeObserver | null = null;
let retryTimer: number | undefined;
let fitTimer: number | undefined;
let retry = 0;
let generation = 0;
let destroyed = false;
let touchStart: { x: number; y: number } | null = null;
let touchDragged = false;
let touchAxis: "vertical" | "horizontal" | null = null;
let touchLastY = 0;
let touchLastAt = 0;
let touchVelocity = 0;
let touchScrollRemainder = 0;
let touchMomentumFrame: number | undefined;
let replayTimer: number | undefined;
let deleteDelayTimer: number | undefined;
let deleteRepeatTimer: number | undefined;
let socketHeartbeatTimer: number | undefined;
let lastSocketActivity = 0;
let terminalHiddenAt = 0;
let preferredCols = 80;
let preferredRows = 24;
let lastSentCols = 0;
let lastSentRows = 0;
let speechClient: DoubaoSpeechClient | null = null;
let voiceGesture: { pointerId: number; startX: number } | null = null;
let voiceDurationTimer: number | undefined;
let voiceFeedbackTimer: number | undefined;
let voiceStartedAt = 0;
const speechSession: SpeechSession = {
  provider: "doubao",
  websocketUrl: "/api/speech/ws",
  format: "pcm",
  sampleRate: 16_000,
  max_seconds: 60,
};

const voiceHoldLabel = computed(() => {
  if (voiceState.value === "transcribing") return "正在转文字…";
  if (voiceState.value === "recording") {
    if (voiceDrag.value === "cancel") return "松开 取消";
    if (voiceDrag.value === "text") return "松开 转文字";
    return "松开 发送";
  }
  if (voiceState.value === "preparing") return "按住说话 · 正在准备";
  if (voiceState.value === "error") return "点击重试语音";
  return "按住 说话";
});

const voiceElapsedLabel = computed(() => {
  const seconds = Math.floor(voiceDuration.value / 1000);
  return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(
    seconds % 60,
  ).padStart(2, "0")}`;
});

function setConnection(state: ConnectionState) {
  connected.value = state === "connected";
  emit("connection", state);
}

function closeSocket() {
  generation += 1;
  stopTouchMomentum();
  if (socketHeartbeatTimer) window.clearInterval(socketHeartbeatTimer);
  socketHeartbeatTimer = undefined;
  if (replayTimer) window.clearTimeout(replayTimer);
  replayTimer = undefined;
  if (retryTimer) window.clearTimeout(retryTimer);
  retryTimer = undefined;
  if (socket) {
    const old = socket;
    socket = null;
    old.onopen = null;
    old.onmessage = null;
    old.onerror = null;
    old.onclose = null;
    try {
      old.close();
    } catch {
      // The socket may already be closed.
    }
  }
}

function startSocketHeartbeat(ws: WebSocket, expectedGeneration: number) {
  if (socketHeartbeatTimer) window.clearInterval(socketHeartbeatTimer);
  lastSocketActivity = Date.now();
  socketHeartbeatTimer = window.setInterval(() => {
    if (
      destroyed ||
      expectedGeneration !== generation ||
      socket !== ws
    ) {
      return;
    }
    if (Date.now() - lastSocketActivity > 45_000) {
      // iOS standalone resumes can leave an OPEN but dead socket. Force a
      // clean reconnect and replay the latest PTY snapshot.
      connect();
      return;
    }
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "ping" }));
    }
  }, 15_000);
}

function finishReplay(
  expectedGeneration: number,
  ws: WebSocket,
  finalState: "connected" | "closed" = "connected",
) {
  if (expectedGeneration !== generation || socket !== ws || !terminal) return;
  if (replayTimer) window.clearTimeout(replayTimer);
  replayTimer = undefined;
  // An empty write with a callback is queued behind all snapshot writes.
  // Only after xterm has parsed the complete replay do we allow output
  // replies or user input again.
  terminal.write("", () => {
    if (expectedGeneration !== generation || socket !== ws || !terminal) return;
    terminal.options.disableStdin = props.closed || finalState !== "connected";
    setConnection(finalState);
    if (finalState === "connected") {
      startSocketHeartbeat(ws, expectedGeneration);
      if (rawKeyboardMode.value && !props.closed) terminal.focus();
    }
  });
}

function sendInput(data: string) {
  if (props.closed || !socket || socket.readyState !== WebSocket.OPEN) return;
  socket.send(JSON.stringify({ type: "input", data }));
}

function sendControl(data: string) {
  sendInput(data);
}

function stopRepeatingBackspace() {
  if (deleteDelayTimer) window.clearTimeout(deleteDelayTimer);
  if (deleteRepeatTimer) window.clearInterval(deleteRepeatTimer);
  deleteDelayTimer = undefined;
  deleteRepeatTimer = undefined;
}

function startRepeatingBackspace(event: PointerEvent) {
  if (event.pointerType === "mouse" && event.button !== 0) return;
  stopRepeatingBackspace();
  sendInput("\x7f");
  deleteDelayTimer = window.setTimeout(() => {
    deleteRepeatTimer = window.setInterval(() => sendInput("\x7f"), 45);
  }, 360);
}

function autoGrowComposer() {
  const input = composerInput.value;
  if (!input) return;
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 132)}px`;
}

function sendTextToTerminal(raw: string): boolean {
  if (props.closed || !connected.value || !raw.trim()) return false;
  const normalized = raw.replace(/\r\n?/g, "\n").replace(/\n+$/g, "");
  if (!normalized) return false;
  const bracketed = terminal?.modes.bracketedPasteMode ?? false;
  let payload = normalized;
  if (normalized.includes("\n") && !bracketed) {
    // Never turn unrecognised multiline input into multiple shell commands.
    payload = normalized.replace(/\n/g, " ");
  }
  if (bracketed) payload = `\x1b[200~${payload}\x1b[201~`;
  sendInput(payload);
  // Submit separately after the paste boundary so TUIs such as Codex place
  // the complete edited text in their own input line before pressing Enter.
  window.setTimeout(() => sendInput("\r"), 35);
  return true;
}

function submitComposer() {
  if (!sendTextToTerminal(draft.value)) return;
  draft.value = "";
  requestAnimationFrame(() => {
    autoGrowComposer();
    if (!rawKeyboardMode.value) composerInput.value?.focus();
  });
}

function onComposerKeydown(event: KeyboardEvent) {
  if (
    event.key === "Enter" &&
    !event.shiftKey &&
    !event.isComposing
  ) {
    event.preventDefault();
    submitComposer();
  }
}

function disposeVoiceSession() {
  clearVoiceGesture();
  speechClient?.dispose();
  speechClient = null;
  voiceState.value = "idle";
  voiceError.value = "";
  inputMode.value = "text";
}

function toggleTerminalKeyMode() {
  if (props.closed || voiceState.value === "transcribing") return;
  if (rawKeyboardMode.value) {
    stopRepeatingBackspace();
    rawKeyboardMode.value = false;
    releaseTouchFocus();
    return;
  }
  // Entering terminal-key mode hides the web/voice input and restores the
  // explicit raw key rail. Do not auto-focus xterm: tapping the terminal
  // itself is what raises the mobile keyboard.
  disposeVoiceSession();
  rawKeyboardMode.value = true;
  voiceFeedback.value = "";
  composerInput.value?.blur();
  releaseTouchFocus();
}

function mergeDraftAndSpeech(text: string): string {
  const spoken = text.trim();
  if (!spoken) return draft.value;
  if (!draft.value) return spoken;
  const needsSpace =
    /[A-Za-z0-9]$/.test(draft.value) && /^[A-Za-z0-9]/.test(spoken);
  return draft.value + (needsSpace ? " " : "") + spoken;
}

function friendlySpeechError(error: unknown): string {
  const name = error instanceof DOMException ? error.name : "";
  if (name === "NotAllowedError" || name === "SecurityError") {
    return "没有麦克风权限，请在浏览器或系统设置中允许";
  }
  if (name === "NotFoundError") return "没有找到可用的麦克风";
  if (name === "NotReadableError") return "麦克风正被其他程序占用";
  if (error instanceof Error) {
    if (error.message === "SPEECH_CANCELLED") return "";
    return error.message || "语音输入失败";
  }
  return "语音输入失败，请重试";
}

function showVoiceFeedback(message: string, duration = 2600) {
  voiceFeedback.value = message;
  if (voiceFeedbackTimer) window.clearTimeout(voiceFeedbackTimer);
  voiceFeedbackTimer = window.setTimeout(() => {
    voiceFeedback.value = "";
  }, duration);
}

function prepareSpeech(): DoubaoSpeechClient | null {
  if (voiceState.value === "recording" || voiceState.value === "transcribing") {
    return speechClient;
  }
  if (speechClient && voiceState.value !== "error") return speechClient;
  speechClient?.dispose();
  const client = new DoubaoSpeechClient(speechSession);
  speechClient = client;
  voiceError.value = "";
  voiceState.value = "preparing";
  void client
    .prepare()
    .then(() => {
      if (speechClient === client && voiceState.value === "preparing") {
        voiceState.value = "ready";
      }
    })
    .catch((error) => {
      if (speechClient !== client) return;
      speechClient = null;
      voiceState.value = "error";
      voiceError.value = friendlySpeechError(error);
    });
  return client;
}

function enterVoiceMode() {
  if (props.closed || voiceState.value === "transcribing") return;
  rawKeyboardMode.value = false;
  composerInput.value?.blur();
  releaseTouchFocus();
  inputMode.value = "voice";
  voiceError.value = "";
  voiceFeedback.value = "";
  prepareSpeech();
}

function exitVoiceMode() {
  if (voiceState.value === "transcribing") return;
  clearVoiceGesture();
  speechClient?.dispose();
  speechClient = null;
  voiceState.value = "idle";
  voiceError.value = "";
  inputMode.value = "text";
  void nextTick(() => {
    autoGrowComposer();
    composerInput.value?.focus();
  });
}

function clearVoiceGesture() {
  voiceGesture = null;
  if (voiceDurationTimer) window.clearInterval(voiceDurationTimer);
  voiceDurationTimer = undefined;
  voiceDuration.value = 0;
  voiceDrag.value = "center";
}

function onVoicePointerDown(event: PointerEvent) {
  if (
    props.closed ||
    voiceState.value === "transcribing" ||
    (event.pointerType === "mouse" && event.button !== 0)
  ) {
    return;
  }
  event.preventDefault();
  let client = speechClient;
  if (!client || voiceState.value === "error") client = prepareSpeech();
  if (!client) return;
  client.begin();
  voiceError.value = "";
  voiceFeedback.value = "";
  voiceGesture = { pointerId: event.pointerId, startX: event.clientX };
  voiceDrag.value = "center";
  voiceState.value = "recording";
  voiceStartedAt = performance.now();
  voiceDuration.value = 0;
  try {
    (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
  } catch {
    // Pointer capture is optional; window-level move/up events still work.
  }
  voiceDurationTimer = window.setInterval(() => {
    if (!voiceGesture) return;
    voiceDuration.value = performance.now() - voiceStartedAt;
    if (voiceDuration.value >= speechSession.max_seconds * 1000) {
      void finalizeVoiceGesture("center");
    }
  }, 200);
}

function onVoicePointerMove(event: PointerEvent) {
  if (!voiceGesture || voiceGesture.pointerId !== event.pointerId) return;
  const dx = event.clientX - voiceGesture.startX;
  if (dx < -56) voiceDrag.value = "cancel";
  else if (dx > 56) voiceDrag.value = "text";
  else voiceDrag.value = "center";
}

function onVoicePointerUp(event: PointerEvent) {
  if (!voiceGesture || voiceGesture.pointerId !== event.pointerId) return;
  const action = voiceDrag.value;
  try {
    (event.currentTarget as HTMLElement).releasePointerCapture(event.pointerId);
  } catch {
    // Capture may already have been released by the browser.
  }
  void finalizeVoiceGesture(action);
}

function onVoicePointerCancel(event: PointerEvent) {
  if (!voiceGesture || voiceGesture.pointerId !== event.pointerId) return;
  void finalizeVoiceGesture("cancel");
}

function cancelRecordingForLeave() {
  if (voiceState.value !== "recording") return;
  const client = speechClient;
  speechClient = null;
  clearVoiceGesture();
  client?.cancel();
  voiceState.value = "idle";
  showVoiceFeedback("已取消录音");
}

async function finalizeVoiceGesture(action: "center" | "cancel" | "text") {
  if (!voiceGesture) return;
  const client = speechClient;
  clearVoiceGesture();
  if (!client) return;
  if (action === "cancel") {
    speechClient = null;
    client.cancel();
    voiceState.value = "idle";
    showVoiceFeedback("已取消本次录音，可以重新按住说话");
    return;
  }
  voiceState.value = "transcribing";
  let text: string;
  try {
    text = await client.stop();
  } catch (error) {
    if (speechClient === client) speechClient = null;
    voiceState.value = "error";
    voiceError.value = friendlySpeechError(error) || "语音转文字失败";
    return;
  }
  if (speechClient === client) speechClient = null;
  text = text.trim();
  if (!text) {
    voiceState.value = "error";
    voiceError.value = "没有识别到内容，请重新说一次";
    return;
  }
  if (action === "text") {
    draft.value = mergeDraftAndSpeech(text);
    voiceState.value = "idle";
    inputMode.value = "text";
    await nextTick();
    autoGrowComposer();
    composerInput.value?.focus();
    showVoiceFeedback("");
    return;
  }
  const combined = mergeDraftAndSpeech(text);
  if (!connected.value || props.closed) {
    draft.value = combined;
    voiceState.value = "idle";
    inputMode.value = "text";
    await nextTick();
    autoGrowComposer();
    composerInput.value?.focus();
    voiceError.value = "终端当前不可用，识别文字已放回输入框";
    return;
  }
  sendTextToTerminal(combined);
  draft.value = "";
  voiceState.value = "idle";
  showVoiceFeedback(`已发送：${text}`);
}

function onHostPointerDown() {
  if (!rawKeyboardMode.value) {
    // xterm focuses its own hidden textarea on a pointer gesture. In composer
    // mode the web textarea owns typing, so release xterm immediately after
    // its handler while leaving scroll and selection behaviour intact.
    window.setTimeout(releaseTouchFocus, 0);
  }
}

function requestTerminalSize() {
  if (
    terminal &&
    fitAddon &&
    host.value &&
    host.value.clientWidth >= 40 &&
    host.value.clientHeight >= 40
  ) {
    // Ask FitAddon for this device's capacity without resizing the shared
    // terminal. The server chooses a geometry every device can show.
    const proposed = fitAddon.proposeDimensions();
    if (
      proposed &&
      Number.isFinite(proposed.cols) &&
      Number.isFinite(proposed.rows)
    ) {
      preferredCols = Math.max(20, Math.min(240, Math.floor(proposed.cols)));
      preferredRows = Math.max(8, Math.min(100, Math.floor(proposed.rows)));
    }
  }
  if (!socket || socket.readyState !== WebSocket.OPEN) return;
  if (
    preferredCols === lastSentCols &&
    preferredRows === lastSentRows
  ) {
    return;
  }
  lastSentCols = preferredCols;
  lastSentRows = preferredRows;
  socket.send(
    JSON.stringify({
      type: "resize",
      cols: preferredCols,
      rows: preferredRows,
    }),
  );
}

function applyServerGeometry(frame: Record<string, unknown>) {
  if (!terminal) return;
  const cols = Number(frame.cols);
  const rows = Number(frame.rows);
  if (!Number.isInteger(cols) || !Number.isInteger(rows)) return;
  if (cols < 20 || cols > 240 || rows < 8 || rows > 100) return;
  if (terminal.cols !== cols || terminal.rows !== rows) {
    terminal.resize(cols, rows);
  }
}

function scheduleFit() {
  if (fitTimer) window.clearTimeout(fitTimer);
  // Keyboard animations fire many visual viewport resize events. Wait for the
  // final visible height before changing the PTY rows so TUIs redraw once.
  fitTimer = window.setTimeout(requestTerminalSize, 140);
}

function connect() {
  if (destroyed || props.closed || !terminal) {
    if (props.closed) setConnection("closed");
    return;
  }
  closeSocket();
  const currentGeneration = generation;
  setConnection("connecting");
  lastSentCols = 0;
  lastSentRows = 0;
  requestTerminalSize();
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  const url =
    `${protocol}//${window.location.host}/ws/terminal/${encodeURIComponent(
      props.conversationId,
    )}?cols=${preferredCols}&rows=${preferredRows}`;
  const ws = new WebSocket(url);
  ws.binaryType = "arraybuffer";
  socket = ws;
  ws.onopen = () => {
    lastSocketActivity = Date.now();
    if (currentGeneration === generation) {
      lastSentCols = 0;
      lastSentRows = 0;
      setConnection("connecting");
      requestTerminalSize();
    }
  };
  ws.onmessage = (event) => {
    if (currentGeneration !== generation || !terminal) return;
    lastSocketActivity = Date.now();
    if (typeof event.data === "string") {
      let frame: Record<string, unknown>;
      try {
        frame = JSON.parse(event.data) as Record<string, unknown>;
      } catch {
        return;
      }
      if (frame.type === "ready") {
        const finalState: "connected" | "closed" =
          frame.status === "running" ? "connected" : "closed";
        // Snapshot bytes follow this frame. Suppress every xterm-generated
        // reply while the historical stream is parsed; otherwise a refresh
        // answers embedded terminal queries and injects garbage into PTY.
        terminal.options.disableStdin = true;
        terminal.reset();
        applyServerGeometry(frame);
        retry = 0;
        setConnection(frame.status === "running" ? "connecting" : "closed");
        if (replayTimer) window.clearTimeout(replayTimer);
        // Backwards compatibility for a backend opened before the explicit
        // replay_complete control frame was introduced.
        replayTimer = window.setTimeout(
          () => finishReplay(currentGeneration, ws, finalState),
          600,
        );
      } else if (frame.type === "replay_complete") {
        finishReplay(
          currentGeneration,
          ws,
          frame.status === "closed" ? "closed" : "connected",
        );
      } else if (frame.type === "closed") {
        setConnection("closed");
      } else if (frame.type === "geometry") {
        applyServerGeometry(frame);
      } else if (frame.type === "resync") {
        connect();
      }
    } else if (event.data instanceof ArrayBuffer) {
      terminal.write(new Uint8Array(event.data));
    }
  };
  ws.onerror = () => {
    if (currentGeneration === generation) setConnection("offline");
  };
  ws.onclose = (event) => {
    if (currentGeneration !== generation || destroyed) return;
    socket = null;
    if (event.code === 4401) {
      emit("unauthorized");
      return;
    }
    if (props.closed || event.code === 4400) {
      setConnection("closed");
      return;
    }
    setConnection("offline");
    const delay = Math.min(10000, 700 * 2 ** Math.min(retry, 4)) +
      Math.round(Math.random() * 200);
    retry += 1;
    retryTimer = window.setTimeout(connect, delay);
  };
}

function stopTouchMomentum() {
  if (touchMomentumFrame !== undefined) {
    window.cancelAnimationFrame(touchMomentumFrame);
  }
  touchMomentumFrame = undefined;
  touchVelocity = 0;
}

function scrollTerminalByPixels(deltaY: number): boolean {
  if (!terminal || !host.value || deltaY === 0) return true;
  const row = host.value.querySelector<HTMLElement>(".xterm-rows > div");
  const rowHeight =
    row?.getBoundingClientRect().height ||
    Math.max(
      8,
      (terminal.options.fontSize ?? 13) *
        (terminal.options.lineHeight ?? 1.14),
    );
  touchScrollRemainder += deltaY;
  const wholeLines = Math.trunc(touchScrollRemainder / rowHeight);
  if (wholeLines === 0) return true;
  touchScrollRemainder -= wholeLines * rowHeight;
  const before = terminal.buffer.active.viewportY;
  // A downward swipe moves towards older lines, which is a negative xterm
  // scroll delta. Xterm clamps at both ends of the scrollback buffer.
  terminal.scrollLines(-wholeLines);
  return terminal.buffer.active.viewportY !== before;
}

function startTouchMomentum(initialVelocity: number) {
  stopTouchMomentum();
  let velocity = Math.max(-2.8, Math.min(2.8, initialVelocity));
  if (Math.abs(velocity) < 0.055) return;
  let lastAt = performance.now();
  const step = (now: number) => {
    const elapsed = Math.min(32, Math.max(1, now - lastAt));
    lastAt = now;
    const moved = scrollTerminalByPixels(velocity * elapsed);
    velocity *= Math.pow(0.93, elapsed / 16.67);
    if (!moved || Math.abs(velocity) < 0.025 || destroyed) {
      touchMomentumFrame = undefined;
      touchVelocity = 0;
      return;
    }
    touchMomentumFrame = window.requestAnimationFrame(step);
  };
  touchMomentumFrame = window.requestAnimationFrame(step);
}

function onTouchStart(event: TouchEvent) {
  stopTouchMomentum();
  if (event.touches.length !== 1) {
    touchStart = null;
    touchAxis = null;
    return;
  }
  const point = event.touches[0];
  touchStart = { x: point.clientX, y: point.clientY };
  touchLastY = point.clientY;
  touchLastAt = performance.now();
  touchScrollRemainder = 0;
  touchAxis = null;
  touchDragged = false;
}

function onTouchMove(event: TouchEvent) {
  if (!touchStart || event.touches.length !== 1) return;
  const point = event.touches[0];
  const dx = point.clientX - touchStart.x;
  const dy = point.clientY - touchStart.y;
  if (!touchAxis) {
    if (Math.hypot(dx, dy) <= 8) return;
    touchAxis = Math.abs(dy) >= Math.abs(dx) ? "vertical" : "horizontal";
    touchDragged = true;
    releaseTouchFocus();
    if (touchAxis === "horizontal") return;
  }
  if (touchAxis !== "vertical") return;
  const now = performance.now();
  const stepY = point.clientY - touchLastY;
  const elapsed = Math.max(1, now - touchLastAt);
  const instantaneous = stepY / elapsed;
  touchVelocity = touchVelocity * 0.35 + instantaneous * 0.65;
  scrollTerminalByPixels(stepY);
  touchLastY = point.clientY;
  touchLastAt = now;
}

function releaseTouchFocus() {
  // xterm may focus its helper textarea as part of a touch gesture. A swipe is
  // for scrolling, not typing, so release it immediately and keep the title
  // bar visible. Shell input is not affected.
  const active = document.activeElement;
  if (
    active instanceof HTMLElement &&
    active.classList.contains("xterm-helper-textarea")
  ) {
    active.blur();
  }
}

function onTouchEnd() {
  const shouldCoast =
    touchAxis === "vertical" &&
    performance.now() - touchLastAt < 90 &&
    Math.abs(touchVelocity) >= 0.055;
  if (shouldCoast) startTouchMomentum(touchVelocity);
  if (touchDragged || !rawKeyboardMode.value) releaseTouchFocus();
  touchStart = null;
  touchDragged = false;
  touchAxis = null;
}

function onTouchCancel() {
  stopTouchMomentum();
  releaseTouchFocus();
  touchStart = null;
  touchDragged = false;
  touchAxis = null;
}

function onTerminalData(data: string) {
  // xterm reports terminal focus using CSI I / CSI O when a program enabled
  // mode 1004. Switching between Phone and browser would otherwise inject
  // these control sequences into PowerShell/Codex (looking like garbage and
  // sometimes ringing the terminal bell).
  const filtered = data.replace(/\x1b\[[IO]/g, "");
  if (filtered) sendInput(filtered);
}

function releaseInputOnLeave(clearComposition = false) {
  const active = document.activeElement;
  if (
    active instanceof HTMLTextAreaElement &&
    active.classList.contains("xterm-helper-textarea")
  ) {
    if (clearComposition) active.value = "";
    active.blur();
  }
}

function onWindowBlur() {
  stopTouchMomentum();
  releaseInputOnLeave(true);
  cancelRecordingForLeave();
}

function onDocumentFocusIn(event: FocusEvent) {
  if (
    !rawKeyboardMode.value &&
    event.target instanceof HTMLTextAreaElement &&
    event.target === terminalHelper
  ) {
    event.target.blur();
  }
}

function onVisibilityChanged() {
  if (document.visibilityState === "hidden") {
    stopTouchMomentum();
    terminalHiddenAt = Date.now();
    releaseInputOnLeave(true);
    cancelRecordingForLeave();
    return;
  }
  const hiddenFor = terminalHiddenAt ? Date.now() - terminalHiddenAt : 0;
  terminalHiddenAt = 0;
  if (
    !destroyed &&
    !props.closed &&
    terminal &&
    (hiddenFor > 1500 || !socket || socket.readyState !== WebSocket.OPEN)
  ) {
    connect();
  }
}

function onRemoteConsoleResume() {
  if (!destroyed && !props.closed && terminal) connect();
}

watch(
  () => props.closed,
  (closed) => {
    stopTouchMomentum();
    if (closed) {
      setConnection("closed");
      if (terminal) terminal.options.disableStdin = true;
      clearVoiceGesture();
      speechClient?.dispose();
      speechClient = null;
      voiceState.value = "idle";
      inputMode.value = "text";
    } else if (terminal) {
      // A stopped terminal workspace received a brand-new PowerShell process.
      // Clear the old screen and subscribe to the fresh PTY run.
      terminal.options.disableStdin = false;
      connect();
    }
  },
);

onMounted(() => {
  if (!host.value) return;
  terminal = new Terminal({
    cursorBlink: true,
    cursorStyle: "block",
    fontFamily: '"Cascadia Mono", Consolas, "Courier New", monospace',
    fontSize: window.innerWidth < 600 ? 12 : 13,
    lineHeight: 1.14,
    letterSpacing: 0,
    scrollback: 8000,
    convertEol: false,
    allowTransparency: false,
    disableStdin: props.closed,
    theme: {
      background: "#0b1117",
      foreground: "#d8e5e2",
      cursor: "#75e8c1",
      cursorAccent: "#0b1117",
      selectionBackground: "#2b5d5866",
      black: "#1c252c",
      red: "#ff8178",
      green: "#75e8c1",
      yellow: "#efbd70",
      blue: "#65cce9",
      magenta: "#c69bf0",
      cyan: "#62d7d1",
      white: "#d8e5e2",
      brightBlack: "#718489",
      brightRed: "#ff9b94",
      brightGreen: "#9af4d5",
      brightYellow: "#f5d395",
      brightBlue: "#8de0f5",
      brightMagenta: "#d8b9f5",
      brightCyan: "#91ece7",
      brightWhite: "#f4fbf9",
    },
  });
  fitAddon = new FitAddon();
  terminal.loadAddon(fitAddon);
  terminal.open(host.value);
  const helperTextarea = host.value.querySelector<HTMLTextAreaElement>(
    ".xterm-helper-textarea",
  );
  terminalHelper = helperTextarea;
  if (helperTextarea) {
    helperTextarea.setAttribute("autocomplete", "off");
    helperTextarea.setAttribute("autocapitalize", "off");
    helperTextarea.setAttribute("autocorrect", "off");
    helperTextarea.setAttribute("spellcheck", "false");
    helperTextarea.setAttribute("enterkeyhint", "send");
  }
  terminal.onData(onTerminalData);
  observer = new ResizeObserver(scheduleFit);
  observer.observe(host.value);
  window.addEventListener("resize", scheduleFit);
  window.visualViewport?.addEventListener("resize", scheduleFit);
  window.addEventListener("blur", onWindowBlur);
  window.addEventListener("pagehide", onWindowBlur);
  document.addEventListener("visibilitychange", onVisibilityChanged);
  window.addEventListener("remote-console-resume", onRemoteConsoleResume);
  document.addEventListener("focusin", onDocumentFocusIn);
  requestAnimationFrame(() => {
    requestTerminalSize();
    connect();
  });
});

onBeforeUnmount(() => {
  destroyed = true;
  clearVoiceGesture();
  stopRepeatingBackspace();
  if (voiceFeedbackTimer) window.clearTimeout(voiceFeedbackTimer);
  speechClient?.dispose();
  speechClient = null;
  closeSocket();
  if (fitTimer) window.clearTimeout(fitTimer);
  stopTouchMomentum();
  observer?.disconnect();
  window.removeEventListener("resize", scheduleFit);
  window.visualViewport?.removeEventListener("resize", scheduleFit);
  window.removeEventListener("blur", onWindowBlur);
  window.removeEventListener("pagehide", onWindowBlur);
  document.removeEventListener("visibilitychange", onVisibilityChanged);
  window.removeEventListener("remote-console-resume", onRemoteConsoleResume);
  document.removeEventListener("focusin", onDocumentFocusIn);
  terminal?.dispose();
  terminal = null;
  terminalHelper = null;
  fitAddon = null;
});
</script>

<template>
  <div
    class="terminal-pane"
    :class="{
      'terminal-key-mode': rawKeyboardMode,
      'voice-input-mode': inputMode === 'voice',
    }"
  >
    <div
      ref="host"
      class="xterm-host"
      aria-label="交互终端"
      @touchstart.passive="onTouchStart"
      @touchmove.passive="onTouchMove"
      @touchend.passive="onTouchEnd"
      @touchcancel="onTouchCancel"
      @pointerdown.capture="onHostPointerDown"
      @pointerup.capture="onHostPointerDown"
      @click.capture="onHostPointerDown"
    ></div>
    <div
      v-if="!rawKeyboardMode && !closed"
      class="terminal-web-composer"
      :class="{ 'voice-mode': inputMode === 'voice' }"
    >
      <template v-if="inputMode === 'text'">
        <button
          type="button"
          class="voice-mode-button voice-trigger"
          aria-label="切换到语音输入"
          title="语音输入"
          :disabled="closed"
          @mousedown.prevent
          @click="enterVoiceMode"
        >
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M5 10.2c1.1 1.05 1.1 2.55 0 3.6" />
            <path d="M9 7.9c2.6 2.35 2.6 5.85 0 8.2" />
            <path d="M13.4 5.4c4.4 3.8 4.4 9.4 0 13.2" />
          </svg>
        </button>
        <textarea
          ref="composerInput"
          v-model="draft"
          class="terminal-web-input"
          rows="1"
          aria-label="发送到终端的文字"
          placeholder="输入内容，发送到当前终端…"
          autocomplete="off"
          autocapitalize="off"
          autocorrect="off"
          spellcheck="false"
          enterkeyhint="send"
          :disabled="closed"
          @input="autoGrowComposer"
          @keydown="onComposerKeydown"
        ></textarea>
        <button
          class="terminal-send-button"
          type="button"
          aria-label="发送到终端"
          :disabled="closed || !connected || !draft.trim()"
          @mousedown.prevent
          @click="submitComposer"
        >
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 14-7-4.5 14-3.2-5.1L5 12Zm6.3 1.9L19 5" /></svg>
        </button>
      </template>

      <template v-else>
        <button
          type="button"
          class="voice-mode-button voice-return"
          aria-label="返回文字输入"
          title="返回文字输入"
          :disabled="voiceState === 'transcribing'"
          @mousedown.prevent
          @click="exitVoiceMode"
        >
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="2.5" y="6" width="19" height="12" rx="2.5" /><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10" /></svg>
        </button>
        <button
          type="button"
          class="voice-hold-button"
          :class="{
            recording: voiceState === 'recording',
            cancel: voiceState === 'recording' && voiceDrag === 'cancel',
            totext: voiceState === 'recording' && voiceDrag === 'text',
            error: voiceState === 'error',
          }"
          :disabled="closed || voiceState === 'transcribing'"
          @pointerdown="onVoicePointerDown"
          @pointermove="onVoicePointerMove"
          @pointerup="onVoicePointerUp"
          @pointercancel="onVoicePointerCancel"
          @contextmenu.prevent
        >
          <svg v-if="voiceState !== 'recording'" viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3" /><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3" /></svg>
          <span class="voice-hold-copy">
            <strong>{{ voiceHoldLabel }}</strong>
            <small v-if="voiceState !== 'recording'">左侧取消 · 右侧转文字</small>
          </span>
        </button>
      </template>
    </div>
    <div
      v-else-if="!closed"
      class="terminal-shortcuts"
      aria-label="终端快捷按键"
    >
      <button type="button" @mousedown.prevent @click="sendControl('\x1b')">Esc</button>
      <button type="button" @mousedown.prevent @click="sendControl('\t')">Tab</button>
      <button
        type="button"
        class="repeat-key"
        aria-label="退格，按住连续删除"
        title="轻点删除一个字符，按住连续删除"
        @pointerdown.prevent="startRepeatingBackspace"
        @pointerup="stopRepeatingBackspace"
        @pointercancel="stopRepeatingBackspace"
        @pointerleave="stopRepeatingBackspace"
        @contextmenu.prevent
      >⌫</button>
      <button type="button" @mousedown.prevent @click="sendControl('\r')">Enter</button>
      <span class="key-separator"></span>
      <button type="button" aria-label="方向键上" @mousedown.prevent @click="sendControl('\x1b[A')">↑</button>
      <button type="button" aria-label="方向键下" @mousedown.prevent @click="sendControl('\x1b[B')">↓</button>
      <button type="button" aria-label="方向键左" @mousedown.prevent @click="sendControl('\x1b[D')">←</button>
      <button type="button" aria-label="方向键右" @mousedown.prevent @click="sendControl('\x1b[C')">→</button>
    </div>
    <button
      v-if="!closed"
      type="button"
      class="input-mode-toggle"
      :class="{ terminal: rawKeyboardMode }"
      :aria-pressed="rawKeyboardMode"
      :aria-label="rawKeyboardMode ? '切换到网页输入' : '切换到终端按键'"
      :disabled="closed || voiceState === 'transcribing'"
      @mousedown.prevent
      @click="toggleTerminalKeyMode"
    >
      <svg v-if="!rawKeyboardMode" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="6" width="18" height="12" rx="2.5" /><path d="M7 10h.01M11 10h.01M15 10h.01M7 14h10" /></svg>
      <span v-else class="mode-aa" aria-hidden="true">Aa</span>
      <span>{{ rawKeyboardMode ? "网页输入" : "终端按键" }}</span>
    </button>
    <Transition name="toast">
      <div
        v-if="!closed && inputMode === 'voice' && voiceState === 'recording'"
        class="voice-drag-overlay"
        role="status"
      >
        <div class="voice-zone voice-zone-cancel" :class="{ active: voiceDrag === 'cancel' }">
          <span>←</span><strong>松开取消</strong>
        </div>
        <div class="voice-zone voice-zone-center" :class="{ active: voiceDrag === 'center' }">
          <div class="voice-wave" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></div>
          <strong>松开发送</strong>
          <small>{{ voiceElapsedLabel }}</small>
        </div>
        <div class="voice-zone voice-zone-text" :class="{ active: voiceDrag === 'text' }">
          <strong>转文字</strong><span>→</span>
        </div>
      </div>
    </Transition>
    <div
      v-if="!closed && inputMode === 'voice' && (voiceError || voiceFeedback)"
      class="voice-feedback"
      :class="{ error: !!voiceError }"
      role="status"
    >
      {{ voiceError || voiceFeedback }}
    </div>
  </div>
</template>
