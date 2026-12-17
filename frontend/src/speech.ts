export interface SpeechSession {
  provider: "doubao";
  websocketUrl: string;
  format: "pcm";
  sampleRate: number;
  max_seconds: number;
}

interface ServerSpeechEvent {
  type?: "ready" | "final" | "error";
  text?: string;
  message?: string;
}

function downsample(
  input: Float32Array,
  inputRate: number,
  outputRate = 16_000,
): Float32Array {
  if (inputRate === outputRate) return input;
  const ratio = inputRate / outputRate;
  const length = Math.floor(input.length / ratio);
  const output = new Float32Array(length);
  for (let index = 0; index < length; index += 1) {
    const start = Math.floor(index * ratio);
    const end = Math.min(Math.floor((index + 1) * ratio), input.length);
    let sum = 0;
    for (let source = start; source < end; source += 1) {
      sum += input[source] ?? 0;
    }
    output[index] = sum / Math.max(1, end - start);
  }
  return output;
}

function pcm16(input: Float32Array): ArrayBuffer {
  const output = new Int16Array(input.length);
  for (let index = 0; index < input.length; index += 1) {
    const sample = Math.max(-1, Math.min(1, input[index] ?? 0));
    output[index] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
  }
  return output.buffer;
}

export class DoubaoSpeechClient {
  private socket: WebSocket | null = null;
  private stream: MediaStream | null = null;
  private context: AudioContext | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private worklet: AudioWorkletNode | null = null;
  private processor: ScriptProcessorNode | null = null;
  private gain: GainNode | null = null;
  private started = false;
  private startedReady = false;
  private recording = false;
  private stopping = false;
  private completed = false;
  private cancelled = false;
  private finalText = "";
  private pendingAudio: ArrayBuffer[] = [];
  private startedResolve: (() => void) | null = null;
  private startedReject: ((error: Error) => void) | null = null;
  private startedTimer: number | null = null;
  private stopResolve: ((text: string) => void) | null = null;
  private stopReject: ((error: Error) => void) | null = null;
  private stopTimer: number | null = null;

  constructor(private readonly session: SpeechSession) {}

  /** Acquire the microphone and open the speech stream while idle. */
  async prepare(): Promise<void> {
    if (!window.isSecureContext) {
      throw new Error("语音输入需要 HTTPS 安全连接");
    }
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error("当前浏览器不支持麦克风录音");
    }
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      if (this.cancelled) throw new Error("SPEECH_CANCELLED");
      await this.setupAudio();
      if (this.cancelled) throw new Error("SPEECH_CANCELLED");
      await this.connect();
      await this.waitForStarted();
    } catch (error) {
      this.dispose();
      throw error;
    }
  }

  /** Start letting captured microphone chunks flow to the backend. */
  begin(): void {
    if (this.completed) return;
    this.recording = true;
  }

  /** Stop capture, finalize the utterance, and resolve with final text. */
  async stop(): Promise<string> {
    if (this.completed) return this.finalText;
    this.recording = false;
    this.stopping = true;
    this.stopAudio();
    const socket = this.socket;
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      this.completed = true;
      throw new Error("语音识别连接已经断开");
    }
    socket.send(JSON.stringify({ type: "stop" }));
    return new Promise<string>((resolve, reject) => {
      this.stopResolve = resolve;
      this.stopReject = reject;
      this.stopTimer = window.setTimeout(() => {
        this.fail(new Error("语音转文字超时，请重试"));
      }, 35_000);
    });
  }

  /** Discard the current utterance and close the upstream session. */
  cancel(): void {
    if (this.completed) {
      this.stopAudio();
      return;
    }
    this.cancelled = true;
    this.recording = false;
    this.stopping = true;
    this.completed = true;
    this.stopAudio();
    this.clearTimers();
    this.rejectStart(new Error("SPEECH_CANCELLED"));
    if (this.socket?.readyState === WebSocket.OPEN) {
      this.socket.send(JSON.stringify({ type: "cancel" }));
    }
    this.socket?.close();
    this.socket = null;
    this.stopReject?.(new Error("SPEECH_CANCELLED"));
    this.stopResolve = null;
    this.stopReject = null;
  }

  dispose(): void {
    this.cancel();
  }

  private async connect(): Promise<void> {
    const url = new URL(this.session.websocketUrl, window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    socket.binaryType = "arraybuffer";
    this.socket = socket;
    await new Promise<void>((resolve, reject) => {
      const timer = window.setTimeout(() => {
        reject(new Error("连接语音识别服务超时"));
      }, 15_000);
      socket.onopen = () => {
        window.clearTimeout(timer);
        resolve();
      };
      socket.onerror = () => {
        window.clearTimeout(timer);
        reject(new Error("无法连接语音识别服务"));
      };
      socket.onmessage = (event) => {
        if (typeof event.data !== "string") return;
        let payload: ServerSpeechEvent;
        try {
          payload = JSON.parse(event.data) as ServerSpeechEvent;
        } catch {
          return;
        }
        this.handleServerEvent(payload);
      };
      socket.onclose = (event) => {
        if (this.completed || this.cancelled) return;
        const error = new Error(
          event.reason ? `语音识别已断开：${event.reason}` : "语音识别连接已断开",
        );
        this.fail(error);
      };
    });
  }

  private waitForStarted(): Promise<void> {
    if (this.started) return Promise.resolve();
    return new Promise<void>((resolve, reject) => {
      this.startedResolve = resolve;
      this.startedReject = reject;
      this.startedTimer = window.setTimeout(() => {
        this.fail(new Error("语音识别准备超时"));
      }, 20_000);
    });
  }

  private handleServerEvent(event: ServerSpeechEvent): void {
    if (event.type === "ready") {
      this.started = true;
      this.startedReady = true;
      if (this.startedTimer !== null) window.clearTimeout(this.startedTimer);
      this.startedTimer = null;
      this.startedResolve?.();
      this.startedResolve = null;
      this.startedReject = null;
      for (const chunk of this.pendingAudio) this.socket?.send(chunk);
      this.pendingAudio = [];
      return;
    }
    if (event.type === "final") {
      this.completed = true;
      this.finalText = event.text?.trim() ?? "";
      this.clearTimers();
      this.stopResolve?.(this.finalText);
      this.stopResolve = null;
      this.stopReject = null;
      return;
    }
    if (event.type === "error") {
      this.fail(new Error(event.message || "语音识别失败"));
    }
  }

  private fail(error: Error): void {
    if (this.completed && !this.stopReject && !this.startedReject) return;
    this.completed = true;
    this.stopAudio();
    this.clearTimers();
    this.rejectStart(error);
    this.stopReject?.(error);
    this.stopReject = null;
    this.stopResolve = null;
    this.socket?.close();
    this.socket = null;
  }

  private rejectStart(error: Error): void {
    if (this.startedTimer !== null) window.clearTimeout(this.startedTimer);
    this.startedTimer = null;
    this.startedReject?.(error);
    this.startedResolve = null;
    this.startedReject = null;
  }

  private clearTimers(): void {
    if (this.startedTimer !== null) window.clearTimeout(this.startedTimer);
    if (this.stopTimer !== null) window.clearTimeout(this.stopTimer);
    this.startedTimer = null;
    this.stopTimer = null;
  }

  private async setupAudio(): Promise<void> {
    if (!this.stream) throw new Error("无法获取麦克风");
    const AudioContextClass =
      window.AudioContext ??
      (window as typeof window & { webkitAudioContext?: typeof AudioContext })
        .webkitAudioContext;
    if (!AudioContextClass) throw new Error("当前浏览器不支持音频采集");
    const context = new AudioContextClass();
    this.context = context;
    await context.resume();
    this.source = context.createMediaStreamSource(this.stream);
    this.gain = context.createGain();
    this.gain.gain.value = 0;
    this.gain.connect(context.destination);
    if (context.audioWorklet) {
      const workletUrl = new URL(
        "/speech-pcm-worklet.js",
        window.location.origin,
      ).toString();
      await context.audioWorklet.addModule(workletUrl);
      this.worklet = new AudioWorkletNode(
        context,
        "remote-console-pcm-capture",
      );
      this.worklet.port.onmessage = (event) => {
        this.sendAudio(event.data as Float32Array);
      };
      this.source.connect(this.worklet);
      this.worklet.connect(this.gain);
      return;
    }
    const bufferSize = Math.max(2048, Math.round(context.sampleRate * 0.1));
    this.processor = context.createScriptProcessor(bufferSize, 1, 1);
    this.processor.onaudioprocess = (event) => {
      const input = event.inputBuffer.getChannelData(0);
      this.sendAudio(downsample(new Float32Array(input), context.sampleRate));
    };
    this.source.connect(this.processor);
    this.processor.connect(this.gain);
  }

  private sendAudio(input: Float32Array): void {
    if (!this.recording || this.stopping || this.completed || !this.socket) return;
    const chunk = pcm16(input);
    if (this.startedReady && this.socket.readyState === WebSocket.OPEN) {
      this.socket.send(chunk);
    } else {
      this.pendingAudio.push(chunk);
      if (this.pendingAudio.length > 600) this.pendingAudio.shift();
    }
  }

  private stopAudio(): void {
    this.recording = false;
    if (this.worklet) {
      this.worklet.port.onmessage = null;
      this.worklet.disconnect();
    }
    if (this.processor) {
      this.processor.onaudioprocess = null;
      this.processor.disconnect();
    }
    this.source?.disconnect();
    this.gain?.disconnect();
    for (const track of this.stream?.getTracks() ?? []) track.stop();
    void this.context?.close();
    this.worklet = null;
    this.processor = null;
    this.source = null;
    this.gain = null;
    this.context = null;
    this.stream = null;
  }
}
