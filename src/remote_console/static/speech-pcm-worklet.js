class RemoteConsolePcmCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.targetSampleRate = 16000;
    this.ratio = sampleRate / this.targetSampleRate;
    this.phase = 0;
    this.output = [];
    this.chunkSize = 1600;
  }

  process(inputs) {
    const input = inputs[0]?.[0];
    if (!input || input.length === 0) return true;

    while (this.phase < input.length) {
      const index = Math.floor(this.phase);
      const nextIndex = Math.min(index + 1, input.length - 1);
      const fraction = this.phase - index;
      this.output.push(
        input[index] * (1 - fraction) + input[nextIndex] * fraction,
      );
      this.phase += this.ratio;
    }
    this.phase -= input.length;

    while (this.output.length >= this.chunkSize) {
      const chunk = new Float32Array(this.output.splice(0, this.chunkSize));
      this.port.postMessage(chunk, [chunk.buffer]);
    }
    return true;
  }
}

registerProcessor("remote-console-pcm-capture", RemoteConsolePcmCapture);
