class RoseWakeCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.offset = 0;
    this.frame = new DataView(new ArrayBuffer(320));
  }

  process(inputs) {
    for (const sample of inputs[0][0] ?? []) {
      this.sum += sample;
      this.count++;
      this.phase += 16000;
      if (this.phase < sampleRate) continue;
      this.phase -= sampleRate;
      const value = Math.max(-1, Math.min(1, this.sum / this.count));
      this.frame.setInt16(this.offset, Math.round(value * 32767), true);
      this.offset += 2;
      this.sum = this.count = 0;
      if (this.offset === 320) {
        this.port.postMessage(this.frame.buffer, [this.frame.buffer]);
        this.frame = new DataView(new ArrayBuffer(320));
        this.offset = 0;
      }
    }
    return true;
  }
}

registerProcessor("rose-wake-capture", RoseWakeCapture);
