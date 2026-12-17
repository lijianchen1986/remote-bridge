<script setup lang="ts">
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  shallowRef,
  watch,
} from "vue";
import TerminalPane from "./TerminalPane.vue";
import type {
  ConnectionState,
  Conversation,
  ConversationEvent,
  TimelineItem,
  User,
} from "./types";

class ApiError extends Error {
  status: number;
  code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

interface BeforeInstallPromptEvent extends Event {
  prompt(): Promise<void>;
  userChoice: Promise<{ outcome: "accepted" | "dismissed"; platform: string }>;
}

interface DirectoryEntry {
  name: string;
  path: string;
}

interface DirectoryListing {
  path: string;
  name: string;
  parent: string | null;
  drives: DirectoryEntry[];
  directories: DirectoryEntry[];
  truncated: boolean;
}

const appState = ref<"loading" | "offline" | "setup" | "login" | "ready">("loading");
const user = ref<User | null>(null);
const loginForm = ref({ username: "owner", password: "" });
const loginError = ref("");
const loginBusy = ref(false);

const conversations = ref<Conversation[]>([]);
const activeId = ref<string | null>(null);
const timeline = ref<TimelineItem[]>([]);
const promptCwd = ref<string | null>(null);
const lastSeq = ref(0);
const connection = ref<ConnectionState>("offline");
const transcriptLoading = ref(false);
const input = ref("");
const inputEl = ref<HTMLInputElement | null>(null);
const transcriptEl = ref<HTMLElement | null>(null);
const atBottom = ref(true);
const drawerOpen = ref(false);
const newDialogOpen = ref(false);
const newTitle = ref("");
const newCwd = ref("");
const directoryPickerOpen = ref(false);
const directoryLoading = ref(false);
const directoryError = ref("");
const directoryListing = ref<DirectoryListing | null>(null);
const creating = ref(false);
const closeDialogOpen = ref(false);
const closing = ref(false);
const startingTerminal = ref(false);
const accountDialogOpen = ref(false);
const accountForm = ref({
  username: "",
  currentPassword: "",
  newPassword: "",
  confirmPassword: "",
});
const accountError = ref("");
const accountBusy = ref(false);
const deferredInstallPrompt = shallowRef<BeforeInstallPromptEvent | null>(null);
const installedNow = ref(false);
const isStandalone = ref(false);
const isMobileDevice = ref(false);
const isAppleMobile = ref(false);
const installGuideOpen = ref(false);
const toast = ref<{ text: string; tone: "info" | "error" } | null>(null);
let toastTimer: number | undefined;

const seenSeqs = new Set<number>();
let socket: WebSocket | null = null;
let reconnectTimer: number | undefined;
let reconnectAttempt = 0;
let socketGeneration = 0;
let heartbeatTimer: number | undefined;
let manualSocketClose = false;
let appHiddenAt = 0;

const activeConversation = computed(
  () => conversations.value.find((item) => item.id === activeId.value) ?? null,
);
const currentDirectory = computed(
  () => promptCwd.value ?? activeConversation.value?.cwd ?? "",
);
const isClosed = computed(() => activeConversation.value?.status === "closed");
const isTerminal = computed(() => activeConversation.value?.mode === "terminal");
const canSend = computed(
  () => !!activeConversation.value && !isClosed.value && connection.value === "connected",
);
const showInstallButton = computed(
  () =>
    isMobileDevice.value &&
    !isStandalone.value &&
    !installedNow.value,
);
const connectionLabel = computed(() => {
  if (isClosed.value) return "已停止";
  return {
    connected: "已连接",
    connecting: "重连中",
    offline: "暂时离线",
    closed: "已停止",
  }[connection.value];
});

function notify(text: string, tone: "info" | "error" = "info") {
  toast.value = { text, tone };
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toast.value = null;
  }, 3200);
}

async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const method = (options.method ?? "GET").toUpperCase();
  const headers = new Headers(options.headers);
  headers.set("Accept", "application/json");
  if (options.body) headers.set("Content-Type", "application/json");
  if (method !== "GET" && path !== "/api/auth/login") {
    headers.set("X-RC-CSRF", "1");
  }
  let response: Response;
  try {
    response = await fetch(path, {
      ...options,
      method,
      headers,
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new ApiError("无法连接电脑，请检查网络或隧道状态", 0, "network_error");
  }
  let payload: Record<string, unknown> = {};
  try {
    payload = (await response.json()) as Record<string, unknown>;
  } catch {
    // Empty and non-JSON error responses are represented by the HTTP status.
  }
  if (!response.ok) {
    const detail =
      typeof payload.detail === "string"
        ? payload.detail
        : typeof payload.error === "object" && payload.error
          ? String((payload.error as Record<string, unknown>).message ?? "请求失败")
          : `请求失败（${response.status}）`;
    const code =
      typeof payload.error === "object" && payload.error
        ? String((payload.error as Record<string, unknown>).code ?? "")
        : undefined;
    throw new ApiError(detail, response.status, code);
  }
  return payload as T;
}

function resetSocket() {
  socketGeneration += 1;
  manualSocketClose = true;
  if (reconnectTimer) window.clearTimeout(reconnectTimer);
  reconnectTimer = undefined;
  if (heartbeatTimer) window.clearInterval(heartbeatTimer);
  heartbeatTimer = undefined;
  if (socket) {
    const old = socket;
    socket = null;
    old.onclose = null;
    old.onmessage = null;
    old.onerror = null;
    try {
      old.close();
    } catch {
      // The socket may already be closed by the browser.
    }
  }
}

function connectionText(reason: string | null | undefined): string {
  switch (reason) {
    case "user_closed":
      return "终端进程已由你停止，可以随时在绑定目录重新启动。";
    case "server_stopped":
    case "server_restarted":
      return "服务端已重启，原来的进程已经结束；终端条目和目录仍然保留，可以重新启动。";
    case "process_exited":
      return "PowerShell 进程已经退出，可以重新启动这个终端。";
    case "backend_error":
      return "命令行后端发生错误，进程已停止，可以重新启动终端。";
    default:
      return "终端进程已经停止，可以重新启动。";
  }
}

function currentConversation(conversationId?: string): Conversation | undefined {
  const id = conversationId ?? activeId.value;
  return conversations.value.find((item) => item.id === id);
}

function applyEvent(event: ConversationEvent) {
  if (seenSeqs.has(event.seq)) return;
  seenSeqs.add(event.seq);
  lastSeq.value = Math.max(lastSeq.value, event.seq);
  const data = event.data ?? {};
  if (event.type === "user_message") {
    const text = String(data.text ?? "");
    const clientId =
      typeof data.client_message_id === "string" ? data.client_message_id : undefined;
    const pending = clientId
      ? timeline.value.find(
          (item) =>
            item.kind === "user" &&
            item.clientMessageId === clientId &&
            item.seq === undefined,
        )
      : undefined;
    if (pending?.kind === "user") {
      pending.seq = event.seq;
      pending.key = `event-${event.seq}`;
      pending.delivered = true;
      pending.failed = false;
    } else {
      timeline.value.push({
        kind: "user",
        key: `event-${event.seq}`,
        text,
        clientMessageId: clientId,
        seq: event.seq,
        delivered: true,
      });
    }
    const conversation = currentConversation();
    if (conversation && conversation.title.startsWith("对话 ")) {
      conversation.title = text.trim().slice(0, 28) || conversation.title;
    }
  } else if (event.type === "output_append") {
    const text = String(data.text ?? "");
    const last = timeline.value[timeline.value.length - 1];
    if (last?.kind === "output") {
      last.text += text;
      last.tail = "";
      last.seq = event.seq;
    } else if (text) {
      timeline.value.push({
        kind: "output",
        key: `event-${event.seq}`,
        text,
        tail: "",
        seq: event.seq,
      });
    }
  } else if (event.type === "output_replace") {
    const text = String(data.text ?? "");
    const last = timeline.value[timeline.value.length - 1];
    if (last?.kind === "output") {
      last.tail = text;
      last.seq = event.seq;
    } else {
      timeline.value.push({
        kind: "output",
        key: `event-${event.seq}`,
        text: "",
        tail: text,
        seq: event.seq,
      });
    }
  } else if (event.type === "prompt") {
    const cwd = data.cwd;
    if (typeof cwd === "string" && cwd) promptCwd.value = cwd;
  } else if (event.type === "state") {
    if (data.state === "output_truncated") {
      timeline.value.push({
        kind: "system",
        key: `event-${event.seq}`,
        text: String(data.message ?? "输出已达到保存上限。"),
        tone: "warning",
        seq: event.seq,
      });
    }
  } else if (event.type === "closed") {
    const conversation = currentConversation();
    if (conversation) {
      conversation.status = "closed";
      conversation.close_reason = String(data.reason ?? "closed");
    }
    timeline.value.push({
      kind: "system",
      key: `event-${event.seq}`,
      text: connectionText(String(data.reason ?? "")),
      tone: "closed",
      seq: event.seq,
    });
    connection.value = "closed";
    resetSocket();
  }
  scheduleScroll();
}

function scheduleScroll(force = false) {
  nextTick(() => {
    const element = transcriptEl.value;
    if (!element) return;
    if (force || atBottom.value) {
      element.scrollTop = element.scrollHeight;
      atBottom.value = true;
    }
  });
}

function onTranscriptScroll() {
  const element = transcriptEl.value;
  if (!element) return;
  atBottom.value = element.scrollHeight - element.scrollTop - element.clientHeight < 96;
}

function jumpToLatest() {
  atBottom.value = true;
  scheduleScroll(true);
}

async function refreshConversationMetadata(id: string) {
  try {
    const response = await api<{ conversation: Conversation }>(
      `/api/conversations/${encodeURIComponent(id)}`,
    );
    const index = conversations.value.findIndex((item) => item.id === id);
    if (index >= 0) conversations.value[index] = response.conversation;
  } catch {
    // A metadata refresh failure does not invalidate the transcript.
  }
}

async function readAllHistory(id: string, explicitAfter = 0): Promise<Conversation | null> {
  let after = explicitAfter;
  let latest: Conversation | null = null;
  for (let page = 0; page < 100; page += 1) {
    const response = await api<{
      conversation: Conversation | null;
      events: ConversationEvent[];
      has_more: boolean;
      next_after_seq: number;
    }>(
      `/api/conversations/${encodeURIComponent(id)}/events?after_seq=${after}&limit=2000`,
    );
    latest = response.conversation;
    for (const event of response.events) applyEvent(event);
    after = response.next_after_seq;
    if (!response.has_more) break;
  }
  return latest;
}

function scheduleReconnect(generation: number) {
  if (generation !== socketGeneration || !activeId.value) return;
  const current = currentConversation();
  if (current?.status === "closed") return;
  const delay = Math.min(12000, 800 * 2 ** Math.min(reconnectAttempt, 4)) +
    Math.round(Math.random() * 250);
  reconnectAttempt += 1;
  reconnectTimer = window.setTimeout(() => {
    if (generation === socketGeneration && activeId.value) {
      connectSocket(activeId.value);
    }
  }, delay);
}

function connectSocket(conversationId: string) {
  resetSocket();
  const generation = socketGeneration;
  manualSocketClose = false;
  connection.value = "connecting";
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  const target = `${protocol}//${window.location.host}/ws/conversations/${encodeURIComponent(
    conversationId,
  )}?after_seq=${lastSeq.value}`;
  const ws = new WebSocket(target);
  socket = ws;
  let lastSocketActivity = Date.now();
  ws.onopen = () => {
    if (generation !== socketGeneration) return;
    // The socket is not ready for input until the server acknowledges the
    // subscription with hello and returns the replay produced under the same
    // event lock. Keeping "connecting" here closes the race between creating
    // a conversation and typing before its new socket is attached.
    connection.value = "connecting";
  };
  ws.onmessage = (message) => {
    if (generation !== socketGeneration) return;
    lastSocketActivity = Date.now();
    let frame: Record<string, unknown>;
    try {
      frame = JSON.parse(String(message.data)) as Record<string, unknown>;
    } catch {
      return;
    }
    if (frame.type === "hello") {
      connection.value = frame.status === "running" ? "connected" : "closed";
      reconnectAttempt = 0;
      if (frame.status === "running") {
        if (heartbeatTimer) window.clearInterval(heartbeatTimer);
        heartbeatTimer = window.setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) {
            if (Date.now() - lastSocketActivity > 45_000) {
              // A suspended iOS web app can leave a zombie WebSocket that
              // never fires close. Replace it instead of sending into it.
              connectSocket(conversationId);
              return;
            }
            ws.send(JSON.stringify({ type: "ping" }));
          }
        }, 15000);
      }
    } else if (frame.type === "event") {
      applyEvent(frame.event as ConversationEvent);
    } else if (frame.type === "error") {
      const clientId = frame.client_message_id;
      if (typeof clientId === "string") {
        const pending = timeline.value.find(
          (item) =>
            item.kind === "user" &&
            item.clientMessageId === clientId &&
            item.seq === undefined,
        );
        if (pending?.kind === "user") {
          pending.failed = true;
          pending.delivered = false;
        }
      }
      notify(String(frame.message ?? "操作失败"), "error");
    } else if (frame.type === "ack" && frame.action === "input") {
      const clientId = frame.client_message_id;
      if (typeof clientId === "string") {
        const sent = timeline.value.find(
          (item) =>
            item.kind === "user" && item.clientMessageId === clientId,
        );
        if (sent?.kind === "user") sent.delivered = true;
      }
    } else if (frame.type === "resync") {
      void resyncActive(generation);
    } else if (frame.type === "closed") {
      connection.value = "closed";
    }
  };
  ws.onerror = () => {
    if (generation === socketGeneration) connection.value = "offline";
  };
  ws.onclose = (event) => {
    if (generation !== socketGeneration || manualSocketClose) return;
    if (heartbeatTimer) window.clearInterval(heartbeatTimer);
    heartbeatTimer = undefined;
    socket = null;
    if (event.code === 4401) {
      stopForLogin("登录已失效，请重新登录。");
      return;
    }
    const current = currentConversation();
    if (current?.status === "closed") {
      connection.value = "closed";
      return;
    }
    connection.value = "offline";
    scheduleReconnect(generation);
  };
}

async function resyncActive(generation: number) {
  if (generation !== socketGeneration || !activeId.value) return;
  const id = activeId.value;
  resetSocket();
  timeline.value = [];
  promptCwd.value = null;
  seenSeqs.clear();
  lastSeq.value = 0;
  try {
    const conversation = await readAllHistory(id);
    if (activeId.value !== id) return;
    if (conversation) await refreshConversationMetadata(id);
    if (currentConversation()?.status === "running") connectSocket(id);
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      stopForLogin("登录已失效，请重新登录。");
    } else {
      connection.value = "offline";
      notify("同步记录失败，稍后重试", "error");
      scheduleReconnect(generation);
    }
  }
}

async function openConversation(conversationId: string, forceScroll = false) {
  if (activeId.value === conversationId && isTerminal.value) {
    // Re-selecting the already open terminal must not overwrite the connection
    // state set by its live WebSocket. Just close the mobile drawer.
    drawerOpen.value = false;
    return;
  }
  resetSocket();
  activeId.value = conversationId;
  localStorage.setItem("rc_active_conversation", conversationId);
  drawerOpen.value = false;
  timeline.value = [];
  promptCwd.value = null;
  seenSeqs.clear();
  lastSeq.value = 0;
  transcriptLoading.value = true;
  connection.value = "connecting";
  try {
    if (currentConversation()?.mode === "terminal") {
      const response = await api<{ conversation: Conversation }>(
        `/api/conversations/${encodeURIComponent(conversationId)}`,
      );
      if (activeId.value !== conversationId) return;
      const index = conversations.value.findIndex(
        (item) => item.id === conversationId,
      );
      if (index >= 0) conversations.value[index] = response.conversation;
      connection.value =
        response.conversation.status === "running" ? "connecting" : "closed";
      return;
    }
    const conversation = await readAllHistory(conversationId);
    if (activeId.value !== conversationId) return;
    if (conversation) {
      const index = conversations.value.findIndex((item) => item.id === conversationId);
      if (index >= 0) conversations.value[index] = conversation;
    }
    if (currentConversation()?.status === "running") {
      connectSocket(conversationId);
    } else {
      connection.value = "closed";
    }
    if (forceScroll) scheduleScroll(true);
  } catch (error) {
    handleApiFailure(error, "无法打开对话");
  } finally {
    if (activeId.value === conversationId) transcriptLoading.value = false;
  }
}

async function loadConversations(preferred?: string) {
  const response = await api<{ conversations: Conversation[] }>("/api/conversations");
  conversations.value = response.conversations;
  const wanted = preferred ?? activeId.value ??
    localStorage.getItem("rc_active_conversation");
  const target = conversations.value.find((item) => item.id === wanted) ??
    conversations.value.find((item) => item.status === "running") ??
    conversations.value[0];
  if (target) {
    await openConversation(target.id, true);
  } else {
    activeId.value = null;
    timeline.value = [];
    promptCwd.value = null;
    connection.value = "offline";
  }
}

function handleApiFailure(error: unknown, fallback: string) {
  if (error instanceof ApiError) {
    if (error.status === 401) {
      stopForLogin("登录已失效，请重新登录。");
    } else {
      notify(error.message || fallback, "error");
    }
  } else {
    notify(fallback, "error");
  }
}

function stopForLogin(message?: string, username?: string) {
  resetSocket();
  user.value = null;
  conversations.value = [];
  activeId.value = null;
  timeline.value = [];
  promptCwd.value = null;
  appState.value = "login";
  loginForm.value.password = "";
  if (username) loginForm.value.username = username;
  loginError.value = message ?? "";
}

async function bootstrap() {
  appState.value = "loading";
  try {
    const health = await api<{ configured: boolean }>("/api/health");
    if (!health.configured) {
      appState.value = "setup";
      return;
    }
    try {
      const me = await api<{ user: User }>("/api/auth/me");
      user.value = me.user;
      appState.value = "ready";
      await loadConversations();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        stopForLogin();
      } else {
        throw error;
      }
    }
  } catch (error) {
    if (error instanceof ApiError && error.status === 0) {
      appState.value = "offline";
      return;
    }
    handleApiFailure(error, "无法连接电脑端服务");
    if (appState.value === "loading") appState.value = "login";
  }
}

async function submitLogin() {
  loginError.value = "";
  loginBusy.value = true;
  try {
    await api<{ user: User }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({
        username: loginForm.value.username.trim(),
        password: loginForm.value.password,
      }),
    });
    const me = await api<{ user: User }>("/api/auth/me");
    user.value = me.user;
    loginForm.value.password = "";
    appState.value = "ready";
    await loadConversations();
  } catch (error) {
    loginError.value =
      error instanceof ApiError ? error.message : "登录失败，请稍后重试";
  } finally {
    loginBusy.value = false;
  }
}

async function logout() {
  resetSocket();
  try {
    await api("/api/auth/logout", { method: "POST" });
  } catch {
    // Local state must still be cleared if the network disappeared.
  }
  stopForLogin();
}

function openNewDialog() {
  newTitle.value = "";
  newCwd.value = "";
  directoryListing.value = null;
  newDialogOpen.value = true;
  drawerOpen.value = false;
  void api<DirectoryListing>("/api/filesystem/directories")
    .then((listing) => {
      if (
        newDialogOpen.value &&
        !newCwd.value &&
        !directoryPickerOpen.value
      ) {
        directoryListing.value = listing;
        newCwd.value = listing.path;
      }
    })
    .catch(() => {
      // The picker will show the concrete error if the user opens it.
    });
  nextTick(() => {
    const inputElement = document.querySelector<HTMLInputElement>("#new-title");
    inputElement?.focus();
  });
}

async function loadDirectory(path = "") {
  directoryPickerOpen.value = true;
  directoryLoading.value = true;
  directoryError.value = "";
  try {
    const query = path ? `?path=${encodeURIComponent(path)}` : "";
    directoryListing.value = await api<DirectoryListing>(
      `/api/filesystem/directories${query}`,
    );
  } catch (error) {
    directoryListing.value = null;
    directoryError.value =
      error instanceof ApiError ? error.message : "无法读取文件夹";
  } finally {
    directoryLoading.value = false;
  }
}

function openDirectoryPicker() {
  void loadDirectory(newCwd.value.trim());
}

function chooseCurrentDirectory() {
  if (!directoryListing.value) return;
  newCwd.value = directoryListing.value.path;
  directoryPickerOpen.value = false;
}

async function createConversation() {
  if (creating.value) return;
  creating.value = true;
  try {
    const body: Record<string, string> = {};
    if (newTitle.value.trim()) body.title = newTitle.value.trim();
    if (newCwd.value.trim()) body.cwd = newCwd.value.trim();
    body.mode = "terminal";
    const response = await api<{ conversation: Conversation }>("/api/conversations", {
      method: "POST",
      body: JSON.stringify(body),
    });
    conversations.value.unshift(response.conversation);
    await openConversation(response.conversation.id, true);
    newDialogOpen.value = false;
    nextTick(() => inputEl.value?.focus());
  } catch (error) {
    handleApiFailure(error, "无法新建终端");
  } finally {
    creating.value = false;
  }
}

function sendMessage() {
  if (!canSend.value || !socket || socket.readyState !== WebSocket.OPEN) {
    if (connection.value !== "connected") notify("连接恢复后才能发送", "error");
    return;
  }
  const text = input.value;
  if (!text.trim()) return;
  const clientMessageId = crypto.randomUUID();
  timeline.value.push({
    kind: "user",
    key: `pending-${clientMessageId}`,
    text,
    clientMessageId,
    delivered: false,
  });
  try {
    socket.send(
      JSON.stringify({
        type: "input",
        client_message_id: clientMessageId,
        text,
      }),
    );
    input.value = "";
    atBottom.value = true;
    scheduleScroll(true);
  } catch {
    const pending = timeline.value.find(
      (item) =>
        item.kind === "user" && item.clientMessageId === clientMessageId,
    );
    if (pending?.kind === "user") {
      pending.failed = true;
      pending.delivered = false;
    }
    notify("发送失败，请等待连接恢复", "error");
  }
}

async function interruptCurrent() {
  if (!activeConversation.value || isClosed.value) return;
  if (isTerminal.value) {
    try {
      await api(
        `/api/conversations/${encodeURIComponent(activeConversation.value.id)}/interrupt`,
        { method: "POST" },
      );
    } catch (error) {
      handleApiFailure(error, "无法发送中断");
    }
    return;
  }
  if (!socket || socket.readyState !== WebSocket.OPEN) {
    notify("连接恢复后才能发送中断", "error");
    return;
  }
  socket.send(JSON.stringify({ type: "interrupt" }));
}

async function closeCurrentConversation() {
  if (!activeConversation.value || isClosed.value || closing.value) return;
  closing.value = true;
  try {
    await api(
      `/api/conversations/${encodeURIComponent(activeConversation.value.id)}/close`,
      { method: "POST" },
    );
    closeDialogOpen.value = false;
    const conversation = activeConversation.value;
    if (conversation) {
      conversation.status = "closed";
      conversation.close_reason = "user_closed";
    }
    if (conversation?.mode === "terminal") {
      resetSocket();
      connection.value = "closed";
      return;
    }
    // The WSS closed event normally arrives first. Reloading closed history
    // covers the case where REST succeeded while WSS was temporarily offline.
    if (connection.value !== "closed") {
      resetSocket();
      connection.value = "closed";
      await readAllHistory(activeConversation.value!.id, lastSeq.value);
      if (!timeline.value.some((item) => item.kind === "system" && item.tone === "closed")) {
        timeline.value.push({
          kind: "system",
          key: `closed-local-${Date.now()}`,
          text: connectionText("user_closed"),
          tone: "closed",
        });
      }
    }
  } catch (error) {
    handleApiFailure(error, "无法停止终端");
  } finally {
    closing.value = false;
  }
}

async function startActiveTerminal() {
  if (!activeConversation.value || !isClosed.value || startingTerminal.value) return;
  const id = activeConversation.value.id;
  startingTerminal.value = true;
  try {
    const response = await api<{ conversation: Conversation }>(
      `/api/conversations/${encodeURIComponent(id)}/start`,
      { method: "POST" },
    );
    const index = conversations.value.findIndex((item) => item.id === id);
    if (index >= 0) conversations.value[index] = response.conversation;
    connection.value = "connecting";
  } catch (error) {
    handleApiFailure(error, "无法启动终端");
  } finally {
    startingTerminal.value = false;
  }
}

function onTerminalConnection(state: ConnectionState) {
  if (!isTerminal.value) return;
  connection.value = state;
  if (state === "closed") {
    const conversation = currentConversation();
    if (conversation?.status === "running") {
      conversation.status = "closed";
      conversation.close_reason = "process_exited";
      void refreshConversationMetadata(conversation.id);
    }
  }
}

function onTerminalUnauthorized() {
  stopForLogin("登录已失效，请重新登录。");
}

async function deleteConversation(conversation: Conversation) {
  if (conversation.status !== "closed") return;
  try {
    await api(`/api/conversations/${encodeURIComponent(conversation.id)}`, {
      method: "DELETE",
    });
    const wasActive = activeId.value === conversation.id;
    conversations.value = conversations.value.filter((item) => item.id !== conversation.id);
    notify("终端已删除");
    if (wasActive) {
      resetSocket();
      const next = conversations.value[0];
      if (next) await openConversation(next.id, true);
      else {
        activeId.value = null;
        timeline.value = [];
        promptCwd.value = null;
        localStorage.removeItem("rc_active_conversation");
      }
    }
  } catch (error) {
    handleApiFailure(error, "无法删除终端");
  }
}

function openAccountDialog() {
  accountForm.value = {
    username: user.value?.username ?? "",
    currentPassword: "",
    newPassword: "",
    confirmPassword: "",
  };
  accountError.value = "";
  accountDialogOpen.value = true;
  drawerOpen.value = false;
}

async function submitAccountChange() {
  accountError.value = "";
  const nextUsername = accountForm.value.username.trim();
  const newPassword = accountForm.value.newPassword;
  if (nextUsername === user.value?.username && !newPassword) {
    accountError.value = "请填写新的用户名或新密码";
    return;
  }
  if (!/^[A-Za-z0-9_.-]{3,32}$/.test(nextUsername)) {
    accountError.value = "用户名需要 3–32 位，只能包含字母、数字、点、下划线和连字符";
    return;
  }
  if (newPassword && newPassword.length < 12) {
    accountError.value = "新密码至少需要 12 个字符";
    return;
  }
  if (newPassword !== accountForm.value.confirmPassword) {
    accountError.value = "两次输入的新密码不一致";
    return;
  }
  accountBusy.value = true;
  try {
    const body: Record<string, string | null> = {
      current_password: accountForm.value.currentPassword,
      username: nextUsername,
      new_password: newPassword || null,
    };
    const result = await api<{ username: string }>("/api/auth/update-credentials", {
      method: "POST",
      body: JSON.stringify(body),
    });
    accountDialogOpen.value = false;
    stopForLogin(
      "用户名或密码已更新，所有旧登录均已失效。请使用新凭据重新登录。",
      result.username,
    );
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      stopForLogin("登录已失效，请重新登录。");
    } else {
      accountError.value =
        error instanceof ApiError ? error.message : "修改凭据失败，请稍后重试";
    }
  } finally {
    accountBusy.value = false;
  }
}

function detectInstallEnvironment() {
  const userAgent = navigator.userAgent || "";
  const touchMac =
    /Macintosh/i.test(userAgent) && navigator.maxTouchPoints > 1;
  isAppleMobile.value =
    /iPhone|iPad|iPod/i.test(userAgent) || touchMac;
  isMobileDevice.value =
    isAppleMobile.value ||
    /Android|Mobile|HarmonyOS/i.test(userAgent) ||
    window.matchMedia("(pointer: coarse)").matches;
  const navigatorStandalone = (
    navigator as Navigator & { standalone?: boolean }
  ).standalone;
  isStandalone.value =
    window.matchMedia("(display-mode: standalone)").matches ||
    navigatorStandalone === true;
}

function onBeforeInstallPrompt(event: Event) {
  event.preventDefault();
  deferredInstallPrompt.value = event as BeforeInstallPromptEvent;
}

function onAppInstalled() {
  deferredInstallPrompt.value = null;
  installedNow.value = true;
  installGuideOpen.value = false;
  notify("已添加到主屏幕，可以从手机桌面打开远桥。");
}

async function startInstall() {
  if (isStandalone.value) return;
  const prompt = deferredInstallPrompt.value;
  if (prompt) {
    try {
      await prompt.prompt();
      const choice = await prompt.userChoice;
      deferredInstallPrompt.value = null;
      if (choice.outcome === "accepted") {
        installedNow.value = true;
        notify("正在添加到手机主屏幕…");
      }
      return;
    } catch {
      deferredInstallPrompt.value = null;
    }
  }
  // iOS browsers do not expose an install API. Android browsers that have not
  // fired beforeinstallprompt also receive clear manual menu instructions.
  installGuideOpen.value = true;
}

function formatTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const now = new Date();
  const sameDay = date.toDateString() === now.toDateString();
  return sameDay
    ? date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" });
}

function onVisibilityChange() {
  if (document.visibilityState === "hidden") {
    appHiddenAt = Date.now();
    return;
  }
  const hiddenFor = appHiddenAt ? Date.now() - appHiddenAt : 0;
  appHiddenAt = 0;
  if (
    document.visibilityState === "visible" &&
    activeId.value &&
    currentConversation()?.status === "running" &&
    !isTerminal.value &&
    (hiddenFor > 1500 || !socket || socket.readyState !== WebSocket.OPEN)
  ) {
    // Standalone iOS PWAs may retain an OPEN socket that is actually dead
    // after suspension. Always rebuild after a real background stay.
    connectSocket(activeId.value);
  }
}

function onPageShow(event: PageTransitionEvent) {
  if (
    event.persisted &&
    activeId.value &&
    currentConversation()?.status === "running"
  ) {
    if (isTerminal.value) {
      window.dispatchEvent(new Event("remote-console-resume"));
    } else {
      connectSocket(activeId.value);
    }
  }
}

watch(
  () => activeId.value,
  () => {
    input.value = "";
  },
);

onMounted(() => {
  detectInstallEnvironment();
  window.addEventListener("beforeinstallprompt", onBeforeInstallPrompt);
  window.addEventListener("appinstalled", onAppInstalled);
  window.addEventListener("pageshow", onPageShow);
  void bootstrap();
  document.addEventListener("visibilitychange", onVisibilityChange);
});

onBeforeUnmount(() => {
  resetSocket();
  if (toastTimer) window.clearTimeout(toastTimer);
  window.removeEventListener("beforeinstallprompt", onBeforeInstallPrompt);
  window.removeEventListener("appinstalled", onAppInstalled);
  window.removeEventListener("pageshow", onPageShow);
  document.removeEventListener("visibilitychange", onVisibilityChange);
});
</script>

<template>
  <div v-if="appState === 'loading'" class="center-screen">
    <div class="brand-mark large"><span>&gt;</span><i></i></div>
    <div class="spinner" aria-label="正在连接"></div>
    <p class="muted">正在连接你的电脑…</p>
  </div>

  <div v-else-if="appState === 'offline'" class="auth-screen">
    <div class="auth-orb orb-one"></div>
    <section class="auth-card offline-card">
      <div class="brand-lockup">
        <div class="brand-mark"><span>&gt;</span><i></i></div>
        <div><strong>远桥</strong><small>REMOTE CONSOLE</small></div>
      </div>
      <div class="offline-illustration"><span></span><i></i><i></i><i></i></div>
      <h1>电脑暂时离线</h1>
      <p class="auth-lead">应用外壳已经打开，但还没有连上电脑。请确认电脑没有休眠，远桥服务和 Cpolar 正在运行，然后重试。</p>
      <button class="primary-button full" type="button" @click="bootstrap">重新连接</button>
    </section>
  </div>

  <div v-else-if="appState === 'setup'" class="auth-screen">
    <div class="auth-orb orb-one"></div>
    <div class="auth-orb orb-two"></div>
    <section class="auth-card setup-card">
      <div class="brand-lockup">
        <div class="brand-mark"><span>&gt;</span><i></i></div>
        <div><strong>远桥</strong><small>REMOTE CONSOLE</small></div>
      </div>
      <h1>先在本机创建账户</h1>
      <p class="auth-lead">服务还没有所有者账户。请在部署电脑的项目目录执行下面命令，按提示设置自己的用户名和密码。</p>
      <div class="command-hint">uv run remote-console set-credentials</div>
      <button class="primary-button full" type="button" @click="bootstrap">我已完成，重新检查</button>
    </section>
  </div>

  <div v-else-if="appState === 'login'" class="auth-screen">
    <div class="auth-orb orb-one"></div>
    <div class="auth-orb orb-two"></div>
    <section class="auth-card">
      <div class="brand-lockup">
        <div class="brand-mark"><span>&gt;</span><i></i></div>
        <div><strong>远桥</strong><small>REMOTE CONSOLE</small></div>
      </div>
      <div class="auth-heading">
        <p class="eyebrow">安全入口</p>
        <h1>回到你的命令行</h1>
        <p class="auth-lead">输入用户名和密码。登录后会长期保持，除非你修改用户名或密码。</p>
      </div>
      <form class="auth-form" @submit.prevent="submitLogin">
        <label>
          <span>用户名</span>
          <input v-model="loginForm.username" name="username" autocomplete="username" autocapitalize="off" spellcheck="false" required />
        </label>
        <label>
          <span>密码</span>
          <input v-model="loginForm.password" name="password" type="password" autocomplete="current-password" required />
        </label>
        <p v-if="loginError" class="form-error" role="alert">{{ loginError }}</p>
        <button class="primary-button full" type="submit" :disabled="loginBusy">
          <span v-if="loginBusy" class="button-spinner"></span>
          {{ loginBusy ? "正在验证…" : "进入控制台" }}
        </button>
      </form>
      <p class="auth-footnote">登录状态通过加密 Cookie 保存在这台设备上。关闭网页或服务重启不会退出登录；修改用户名或密码会使全部旧登录失效。</p>
    </section>
  </div>

  <div v-else class="app-shell">
    <div v-if="drawerOpen" class="drawer-scrim" @click="drawerOpen = false"></div>
    <aside class="sidebar" :class="{ open: drawerOpen }">
      <div class="sidebar-head">
        <div class="brand-lockup compact">
          <div class="brand-mark small"><span>&gt;</span><i></i></div>
          <div><strong>远桥</strong><small>REMOTE CONSOLE</small></div>
        </div>
        <button class="icon-button mobile-only" type="button" aria-label="关闭侧栏" @click="drawerOpen = false">×</button>
      </div>
      <button class="new-chat-button" type="button" @click="openNewDialog">
        <span class="plus">＋</span>
        新建对话
      </button>
      <div class="sidebar-label">
        <span>我的终端</span>
        <span>{{ conversations.length }}</span>
      </div>
      <nav class="conversation-list" aria-label="对话列表">
        <p v-if="conversations.length === 0" class="sidebar-empty">还没有终端。新建一个并绑定到电脑上的工作目录。</p>
        <div
          v-for="conversation in conversations"
          :key="conversation.id"
          class="conversation-row"
          :class="{ active: conversation.id === activeId }"
        >
          <button class="conversation-main" type="button" @click="openConversation(conversation.id, true)">
            <span class="status-dot" :class="conversation.status"></span>
            <span class="conversation-copy">
              <strong>{{ conversation.title }}</strong>
              <small>{{ conversation.status === "running" ? "运行中" : "已停止" }} · {{ formatTime(conversation.updated_at) }}</small>
            </span>
          </button>
          <button
            v-if="conversation.status === 'closed'"
            class="row-delete"
            type="button"
            :aria-label="`删除终端 ${conversation.title}`"
            @click="deleteConversation(conversation)"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3m-8 0 1 13h8l1-13M10 11v5m4-5v5" /></svg>
          </button>
        </div>
      </nav>
      <div class="sidebar-foot">
        <button class="foot-button" type="button" @click="openAccountDialog">
          <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="8" r="3.5" /><path d="M5.5 20c.7-4 3-6 6.5-6s5.8 2 6.5 6" /></svg>
          账户与密码
        </button>
        <button class="foot-button" type="button" @click="logout">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 5H5v14h5m5-3 4-4-4-4m4 4H9" /></svg>
          退出登录
        </button>
        <div class="account-chip">
          <span class="avatar">{{ user?.username.slice(0, 1).toUpperCase() }}</span>
          <span><strong>{{ user?.username }}</strong><small>所有者</small></span>
          <button
            v-if="showInstallButton"
            class="account-install-button"
            type="button"
            aria-label="添加到手机屏幕"
            title="添加到手机屏幕"
            @click="startInstall"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6" y="2.5" width="12" height="19" rx="3" /><path d="M12 7v7m0 0-3-3m3 3 3-3M9.5 18h5" /></svg>
          </button>
        </div>
      </div>
    </aside>

    <main
      class="workspace"
      :data-conversation-id="activeConversation?.id ?? ''"
      :data-connection="connection"
    >
      <template v-if="activeConversation">
        <header class="workspace-head">
          <button class="icon-button mobile-only menu-button" type="button" aria-label="打开对话列表" @click="drawerOpen = true">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16" /></svg>
          </button>
          <div class="conversation-heading">
            <div class="title-line">
              <h1>{{ activeConversation.title }}</h1>
              <span class="connection-pill" :class="connection"><i></i>{{ connectionLabel }}</span>
            </div>
            <p :title="promptCwd ? 'PowerShell 当前目录' : '对话初始目录'">
              <span>{{ promptCwd ? "当前目录" : "工作目录" }}</span> {{ currentDirectory }}
            </p>
          </div>
          <div class="head-actions">
            <button
              v-if="!isClosed"
              class="action-button interrupt"
              type="button"
              :disabled="connection !== 'connected'"
              aria-label="中断当前程序 Ctrl+C"
              title="向当前程序发送 Ctrl+C，终端不会停止"
              @click="interruptCurrent"
            >
              <span class="interrupt-key">^C</span>
              <span class="action-label">中断程序</span>
            </button>
            <button
              v-if="!isClosed"
              class="action-button stop-terminal"
              type="button"
              aria-label="停止终端"
              title="停止当前 PowerShell 进程，保留终端和目录"
              @click="closeDialogOpen = true"
            >
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5v8.2" /><path d="M7.3 6.3a7.2 7.2 0 1 0 9.4 0" /></svg>
              <span class="action-label">停止终端</span>
            </button>
            <button
              v-else
              class="action-button start-terminal"
              type="button"
              aria-label="启动终端"
              title="在绑定的目录中启动一个新的 PowerShell"
              :disabled="startingTerminal"
              @click="startActiveTerminal"
            >
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13l11-6.5L8 5.5Z" fill="currentColor" stroke="none" /></svg>
              <span class="action-label">{{ startingTerminal ? "启动中…" : "启动终端" }}</span>
            </button>
          </div>
        </header>

        <div v-if="connection === 'offline' || connection === 'connecting'" class="offline-ribbon">
          <span class="pulse-dot"></span>
          {{ connection === "connecting" ? "正在恢复与电脑的实时连接…" : "暂时离线，后台命令仍会继续并保存输出" }}
        </div>

        <TerminalPane
          v-if="isTerminal"
          :key="`terminal-${activeConversation.id}`"
          :conversation-id="activeConversation.id"
          :closed="isClosed"
          @connection="onTerminalConnection"
          @unauthorized="onTerminalUnauthorized"
        />

        <template v-else>
        <section
          ref="transcriptEl"
          class="transcript"
          aria-live="polite"
          aria-label="对话内容"
          @scroll.passive="onTranscriptScroll"
        >
          <div v-if="transcriptLoading" class="transcript-loading">
            <div class="spinner small"></div><span>正在读取对话记录…</span>
          </div>
          <div v-else-if="timeline.length === 0" class="transcript-empty">
            <div class="prompt-illustration"><span>&gt;</span><i></i></div>
            <h2>终端已经就绪</h2>
            <p>在下方发送任何可以输入到 PowerShell 的命令。离开网页不会结束这个对话。</p>
            <div class="example-grid">
              <button type="button" @click="input = 'Get-Date'; inputEl?.focus()">Get-Date</button>
              <button type="button" @click="input = 'Get-Location'; inputEl?.focus()">Get-Location</button>
              <button type="button" @click="input = 'python --version'; inputEl?.focus()">python --version</button>
            </div>
          </div>
          <div v-else class="timeline">
            <template v-for="item in timeline" :key="item.key">
              <article v-if="item.kind === 'user'" class="timeline-user" :class="{ failed: item.failed }" :data-client-id="item.clientMessageId">
                <div class="user-label">
                  <span>你</span>
                  <small v-if="item.failed" class="failed">发送失败</small>
                  <small v-else-if="item.delivered" class="delivered">已送达</small>
                  <small v-else class="sending">发送中…</small>
                </div>
                <div class="user-command">{{ item.text }}</div>
              </article>
              <article v-else-if="item.kind === 'output'" class="timeline-output">
                <pre>{{ item.text }}<span class="live-tail">{{ item.tail }}</span></pre>
              </article>
              <article v-else class="timeline-system" :class="item.tone">
                <span class="system-icon">{{ item.tone === "closed" ? "■" : "!" }}</span>
                <span>{{ item.text }}</span>
              </article>
            </template>
            <div class="timeline-end-space"></div>
          </div>
          <button v-if="!atBottom && timeline.length" class="jump-latest" type="button" @click="jumpToLatest">跳到最新 ↓</button>
        </section>

        <footer class="composer-wrap">
          <div v-if="isClosed" class="closed-composer">
            <span class="closed-lock">■</span>
            <div><strong>此对话已关闭</strong><small>新建对话后可以继续向电脑发送命令</small></div>
            <button type="button" @click="openNewDialog">新建对话</button>
          </div>
          <form v-else class="composer" @submit.prevent="sendMessage">
            <span class="prompt-glyph" aria-hidden="true">&gt;</span>
            <input
              ref="inputEl"
              v-model="input"
              type="text"
              name="command"
              aria-label="发送到命令行的消息"
              placeholder="发送一条消息，或输入命令…"
              autocomplete="off"
              autocapitalize="off"
              spellcheck="false"
              enterkeyhint="send"
              maxlength="8000"
              :disabled="isClosed"
            />
            <button class="send-button" type="submit" :disabled="!canSend || !input.trim()" aria-label="发送">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 14-7-4.5 14-3.2-5.1L5 12Zm6.3 1.9L19 5" /></svg>
            </button>
          </form>
          <p class="composer-note">每条消息作为一行输入送入同一个命令行 · 关闭网页不会结束对话</p>
        </footer>
        </template>
      </template>

      <section v-else class="empty-workspace">
        <button class="icon-button mobile-only empty-menu" type="button" aria-label="打开对话列表" @click="drawerOpen = true">☰</button>
        <div class="empty-visual">
          <div class="orbit orbit-a"></div>
          <div class="orbit orbit-b"></div>
          <div class="prompt-illustration big"><span>&gt;</span><i></i></div>
        </div>
        <p class="eyebrow">REMOTE CONSOLE</p>
        <h1>把命令交给电脑，<br />把结果带回手机。</h1>
        <p>创建一个持续对话。它会一直保留在电脑上，直到你主动关闭或服务端停止。</p>
        <button class="primary-button" type="button" @click="openNewDialog"><span>＋</span> 开始第一个对话</button>
      </section>
    </main>

    <div v-if="newDialogOpen" class="modal-layer" role="presentation" @mousedown.self="newDialogOpen = false">
      <section class="modal-card" role="dialog" aria-modal="true" aria-labelledby="new-dialog-title">
        <button class="modal-close" type="button" aria-label="关闭" @click="newDialogOpen = false">×</button>
        <p class="eyebrow">新会话</p>
        <h2 id="new-dialog-title">新建交互终端</h2>
        <form @submit.prevent="createConversation">
          <label>
            <span>会话名称 <em>可选</em></span>
            <input id="new-title" v-model="newTitle" maxlength="80" placeholder="例如：部署博客" />
          </label>
          <div class="directory-field">
            <span class="directory-field-label">工作目录</span>
            <div class="directory-field-row">
              <button
                type="button"
                class="directory-selection"
                @click="openDirectoryPicker"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7.5h7l2 2h9v9.5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7.5Zm0 2V5a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v2.5" /></svg>
                <span>
                  <strong>{{ newCwd || "正在读取默认目录…" }}</strong>
                </span>
              </button>
              <button
                type="button"
                class="directory-browse-button"
                @click="openDirectoryPicker"
              >选择</button>
            </div>
          </div>
          <div class="modal-actions">
            <button class="ghost-button" type="button" @click="newDialogOpen = false">取消</button>
            <button class="primary-button" type="submit" :disabled="creating">{{ creating ? "正在启动…" : "启动会话" }}</button>
          </div>
        </form>
      </section>
    </div>

    <div
      v-if="directoryPickerOpen"
      class="modal-layer directory-layer"
      role="presentation"
      @mousedown.self="directoryPickerOpen = false"
    >
      <section
        class="modal-card directory-card"
        role="dialog"
        aria-modal="true"
        aria-labelledby="directory-dialog-title"
      >
        <button class="modal-close" type="button" aria-label="关闭" @click="directoryPickerOpen = false">×</button>
        <h2 id="directory-dialog-title">选择工作目录</h2>

        <div class="directory-path-bar">
          <button
            type="button"
            aria-label="返回上一级"
            :disabled="directoryLoading || !directoryListing?.parent"
            @click="directoryListing?.parent && loadDirectory(directoryListing.parent)"
          >↑</button>
          <code>{{ directoryListing?.path || (directoryLoading ? "正在读取…" : "目录不可用") }}</code>
        </div>

        <div v-if="directoryListing?.drives.length" class="directory-drives">
          <button
            v-for="drive in directoryListing.drives"
            :key="drive.path"
            type="button"
            :class="{ active: directoryListing.path.toUpperCase().startsWith(drive.name.toUpperCase()) }"
            @click="loadDirectory(drive.path)"
          >{{ drive.name }}</button>
        </div>

        <div class="directory-list">
          <div v-if="directoryLoading" class="directory-state">
            <div class="spinner small"></div><span>正在读取文件夹…</span>
          </div>
          <div v-else-if="directoryError" class="directory-state error">
            <span>{{ directoryError }}</span>
            <button type="button" @click="loadDirectory('')">打开默认目录</button>
          </div>
          <div v-else-if="!directoryListing?.directories.length" class="directory-state">
            这个位置没有子文件夹
          </div>
          <button
            v-for="directory in directoryListing?.directories || []"
            :key="directory.path"
            type="button"
            class="directory-entry"
            @click="loadDirectory(directory.path)"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7.5h7l2 2h9v9.5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7.5Z" /></svg>
            <span>{{ directory.name }}</span>
            <i>›</i>
          </button>
        </div>
        <p v-if="directoryListing?.truncated" class="directory-limit-note">文件夹较多，仅显示前 2000 个。</p>

        <div class="directory-actions">
          <button class="ghost-button" type="button" @click="directoryPickerOpen = false">取消</button>
          <button
            class="primary-button"
            type="button"
            :disabled="directoryLoading || !directoryListing"
            @click="chooseCurrentDirectory"
          >选择此文件夹</button>
        </div>
      </section>
    </div>

    <div v-if="closeDialogOpen" class="modal-layer" role="presentation" @mousedown.self="closeDialogOpen = false">
      <section class="modal-card danger-modal" role="alertdialog" aria-modal="true" aria-labelledby="close-dialog-title">
        <div class="danger-symbol">!</div>
        <p class="eyebrow danger-text">停止进程</p>
        <h2 id="close-dialog-title">停止这个终端？</h2>
        <p class="modal-lead">PowerShell 及其启动的子程序会被终止。终端条目和绑定的目录会保留，之后可以重新启动一个全新的 PowerShell。</p>
        <div class="modal-actions">
          <button class="ghost-button" type="button" @click="closeDialogOpen = false">保持运行</button>
          <button class="danger-button" type="button" :disabled="closing" @click="closeCurrentConversation">{{ closing ? "正在停止…" : "确认停止" }}</button>
        </div>
      </section>
    </div>

    <div v-if="installGuideOpen" class="modal-layer" role="presentation" @mousedown.self="installGuideOpen = false">
      <section class="modal-card install-guide-card" role="dialog" aria-modal="true" aria-labelledby="install-guide-title">
        <button class="modal-close" type="button" aria-label="关闭" @click="installGuideOpen = false">×</button>
        <p class="eyebrow">安装到手机</p>
        <h2 id="install-guide-title">把远桥放到主屏幕</h2>
        <template v-if="isAppleMobile">
          <p class="modal-lead">iPhone 和 iPad 需要由 Safari 的分享菜单完成添加。安装后就像 App 一样从桌面独立打开。</p>
          <div class="install-preview">
            <div class="install-app-icon"><span>&gt;_</span></div>
            <div><strong>远桥</strong><small>独立窗口 · 无地址栏 · 保留登录</small></div>
          </div>
          <ol class="install-steps">
            <li>
              <span>1</span>
              <div><strong>使用 Safari 打开此页面</strong><p>如果当前在微信或其他浏览器中，请先点“在 Safari 中打开”。</p></div>
            </li>
            <li>
              <span>2</span>
              <div><strong>点击 Safari 的分享按钮</strong><p>通常是底部中间的方框向上箭头；较新版本也可能在顶部菜单中。</p></div>
            </li>
            <li>
              <span>3</span>
              <div><strong>选择“添加到主屏幕”</strong><p>在分享菜单中向下找到这一项，再点击右上角“添加”。</p></div>
            </li>
          </ol>
          <div class="install-note">首次从桌面图标打开时，苹果可能要求重新输入一次用户名和密码。之后会像同一个网站一样长期保持登录。</div>
        </template>
        <template v-else>
          <p class="modal-lead">当前浏览器没有显示自动安装窗口，可以用浏览器菜单手动添加。</p>
          <div class="install-preview">
            <div class="install-app-icon"><span>&gt;_</span></div>
            <div><strong>远桥</strong><small>独立窗口 · 无地址栏 · 保留登录</small></div>
          </div>
          <ol class="install-steps">
            <li>
              <span>1</span>
              <div><strong>打开浏览器菜单</strong><p>点击右上角的“⋮”或“…”菜单。</p></div>
            </li>
            <li>
              <span>2</span>
              <div><strong>选择安装或添加到主屏幕</strong><p>不同浏览器中名称可能是“安装应用”“添加到主屏幕”或“添加到桌面”。</p></div>
            </li>
            <li>
              <span>3</span>
              <div><strong>确认添加</strong><p>完成后返回手机桌面，点击“远桥”图标打开。</p></div>
            </li>
          </ol>
        </template>
        <button class="primary-button full" type="button" @click="installGuideOpen = false">知道了</button>
      </section>
    </div>

    <div v-if="accountDialogOpen" class="modal-layer" role="presentation" @mousedown.self="accountDialogOpen = false">
      <section class="modal-card account-card" role="dialog" aria-modal="true" aria-labelledby="account-title">
        <button class="modal-close" type="button" aria-label="关闭" @click="accountDialogOpen = false">×</button>
        <p class="eyebrow">账户设置</p>
        <h2 id="account-title">修改用户名或密码</h2>
        <p class="modal-lead">为了确认是本人操作，需要先输入当前密码。修改成功后，包括这台设备在内的所有旧登录都会立即失效，下一次使用新凭据登录。</p>
        <form @submit.prevent="submitAccountChange">
          <label>
            <span>用户名</span>
            <input v-model="accountForm.username" name="account-username" autocomplete="username" autocapitalize="off" spellcheck="false" maxlength="32" required />
          </label>
          <label>
            <span>当前密码</span>
            <input v-model="accountForm.currentPassword" name="current-password" type="password" autocomplete="current-password" required />
          </label>
          <label>
            <span>新密码 <em>不改可留空</em></span>
            <input v-model="accountForm.newPassword" name="new-password" type="password" autocomplete="new-password" minlength="12" placeholder="至少 12 个字符" />
          </label>
          <label>
            <span>再次输入新密码</span>
            <input v-model="accountForm.confirmPassword" name="confirm-password" type="password" autocomplete="new-password" />
          </label>
          <p v-if="accountError" class="form-error" role="alert">{{ accountError }}</p>
          <div class="credential-warning">修改后不会保留任何旧的免登录状态。如果只是不想再让某部手机访问，直接改密码即可。</div>
          <div class="modal-actions">
            <button class="ghost-button" type="button" @click="accountDialogOpen = false">取消</button>
            <button class="primary-button" type="submit" :disabled="accountBusy">{{ accountBusy ? "正在更新…" : "更新并退出全部登录" }}</button>
          </div>
        </form>
      </section>
    </div>

    <Transition name="toast">
      <div v-if="toast" class="toast" :class="toast.tone" role="status">{{ toast.text }}</div>
    </Transition>
  </div>
</template>
