class RoseLiveAudio extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frame = new Int16Array(160);
    this.frameOffset = 0;
    this.inputPhase = 0;
    this.inputSum = 0;
    this.inputCount = 0;
    this.outputPhase = 0;
    this.queue = [];
    this.port.onmessage = ({ data }) => {
      if (this.queue.length >= 12) this.queue.shift();
      this.queue.push({ pcm: new Int16Array(data), offset: 0 });
    };
  }

  process(inputs, outputs) {
    const input = inputs[0][0];
    if (input) {
      for (const sample of input) {
        this.inputSum += sample;
        this.inputCount++;
        this.inputPhase += 16000;
        if (this.inputPhase < sampleRate) continue;
        this.inputPhase -= sampleRate;
        this.frame[this.frameOffset++] = Math.round(Math.max(-1, Math.min(1, this.inputSum / this.inputCount)) * 32767);
        this.inputSum = this.inputCount = 0;
        if (this.frameOffset === this.frame.length) {
          this.port.postMessage(this.frame.buffer, [this.frame.buffer]);
          this.frame = new Int16Array(160);
          this.frameOffset = 0;
        }
      }
    }
    const output = outputs[0][0];
    for (let i = 0; i < output.length; i++) {
      const current = this.queue[0];
      if (!current) break;
      output[i] = current.pcm[current.offset] / 32768;
      this.outputPhase += 16000;
      if (this.outputPhase >= sampleRate) {
        this.outputPhase -= sampleRate;
        if (++current.offset === current.pcm.length) this.queue.shift();
      }
    }
    return true;
  }
}

registerProcessor('rose-live-audio', RoseLiveAudio);
