const endpoint = "/api/rose/microphone_recordings";

class RoseRecordings extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.urls = [];
  }

  set hass(hass) {
    this._hass = hass;
    if (this.isConnected && !this.initialized) this.initialize();
  }

  connectedCallback() {
    if (this._hass && !this.initialized) this.initialize();
  }

  disconnectedCallback() {
    this.initialized = false;
    this.request?.abort();
    clearTimeout(this.poll);
    this.releaseAudio();
  }

  releaseAudio() {
    for (const url of this.urls) URL.revokeObjectURL(url);
    this.urls = [];
  }

  initialize() {
    this.initialized = true;
    this.zh = this._hass.language?.startsWith("zh");
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; color: var(--primary-text-color); }
        header { display: flex; align-items: center; gap: 12px; padding: 12px 16px; }
        main { max-width: 1000px; margin: auto; padding: 16px; }
        article { margin-block: 24px; }
        h1, h2, h3 { margin: 0; }
        h1, h2 { font-size: 1.25rem; }
        h3 { font-size: 1rem; margin-bottom: 12px; }
        .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr)); gap: 16px; margin-top: 12px; }
        .card { min-width: 0; padding: 16px; background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 12px; }
        .actions { display: flex; flex-wrap: wrap; gap: 8px; }
        .diagnostics { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 12px; margin: 16px 0 0; }
        .diagnostics dt { color: var(--secondary-text-color); font-size: .875rem; }
        .diagnostics dd { margin: 4px 0 0; overflow-wrap: anywhere; }
        .primary { background: var(--primary-color); color: var(--text-primary-color); border-color: transparent; }
        button:disabled { opacity: .55; cursor: default; }
        input[type=file] { max-width: 100%; margin: 8px 0; }
        audio { display: block; width: 100%; margin-block: 12px; }
        .text { white-space: pre-wrap; overflow-wrap: anywhere; }
        button { padding: 8px 14px; color: inherit; background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 8px; cursor: pointer; }
        a { color: var(--primary-color); }
      </style>
      <header><ha-menu-button></ha-menu-button><h1></h1></header>
      <main><button id="refresh" type="button"></button> <button id="clear" type="button"></button><p id="clear-result" role="status"></p><p id="status" role="status"></p><section></section></main>`;
    this.shadowRoot.querySelector("ha-menu-button").hass = this._hass;
    this.shadowRoot.querySelector("h1").textContent = this.zh ? "Rose 语音调试" : "Rose voice diagnostics";
    const refresh = this.shadowRoot.querySelector("#refresh");
    refresh.textContent = this.zh ? "刷新" : "Refresh";
    refresh.addEventListener("click", () => this.load());
    const clear = this.shadowRoot.querySelector("#clear");
    const result = this.shadowRoot.querySelector("#clear-result");
    clear.textContent = this.zh ? "清理所有抓包" : "Clear all captures";
    clear.addEventListener("click", async () => {
      clear.disabled = true;
      try {
        const response = await this._hass.fetchWithAuth(endpoint, { method: "DELETE" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        if (!this.isConnected || clear !== this.shadowRoot.querySelector("#clear")) return;
        result.textContent = this.zh ? "已清理所有卫星的抓包" : "Captures cleared for all satellites";
        void this.load();
      } catch (error) {
        result.textContent = `${this.zh ? "清理失败" : "Could not clear captures"} (${error.message})`;
      } finally {
        clear.disabled = false;
      }
    });
    void this.load();
  }

  async load() {
    this.request?.abort();
    clearTimeout(this.poll);
    this.releaseAudio();
    const request = this.request = new AbortController();
    const status = this.shadowRoot.querySelector("#status");
    const list = this.shadowRoot.querySelector("section");
    list.replaceChildren();
    status.textContent = this.zh ? "正在加载…" : "Loading…";
    const get = async (path) => {
      const response = await this._hass.fetchWithAuth(path, { signal: request.signal, cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response;
    };
    try {
      const entryId = new URLSearchParams(location.search).get("entry_id");
      const recordings = await (await get(endpoint)).json();
      const boards = entryId ? recordings.filter((board) => board.id === entryId) : recordings;
      if (request.signal.aborted) return;
      status.textContent = boards.length ? "" : (this.zh ? "没有可用的语音卫星。" : "No voice satellite is available.");
      const updates = [];
      for (const board of boards) {
        const article = document.createElement("article");
        const title = document.createElement("h2");
        title.textContent = board.title;
        const wake = document.createElement("p");
        const session = document.createElement("p");
        const bitrate = document.createElement("p");
        const modelInput = document.createElement("p");
        const transcript = document.createElement("div");
        const tracks = document.createElement("div");
        const grid = document.createElement("div");
        grid.className = "grid";
        article.append(title, grid);
        const controls = this.addCard(grid, "卫星操作", "Satellite controls");
        const actions = this.addControls(controls, board.id, request.signal);
        const processing = this.addProcessingControls(controls, board.id, request.signal);
        const diagnostics = document.createElement("dl");
        diagnostics.className = "diagnostics";
        const level = this.addMetric(diagnostics, "麦克风音量", "Microphone level");
        const wakeTest = this.addMetric(diagnostics, "唤醒词测试", "Wake word test");
        controls.append(diagnostics);
        const conversation = this.addCard(grid, "语音会话", "Voice session");
        conversation.append(wake, session, bitrate, modelInput, transcript);
        const recordingsCard = this.addCard(grid, "录音", "Recordings");
        const noRecordings = document.createElement("p");
        noRecordings.textContent = this.zh ? "暂无录音" : "No recordings yet";
        recordingsCard.append(noRecordings, tracks);
        const tools = this.addCard(grid, "浏览器测试与播放", "Browser test and playback");
        const showSatelliteWake = this.wakeIndicator(wake, this.zh ? "卫星" : "Satellite", request.signal);
        const browserDiagnostics = document.createElement("dl");
        browserDiagnostics.className = "diagnostics";
        const browserWake = this.addMetric(browserDiagnostics, "唤醒词测试", "Wake word test");
        browserWake.setAttribute("role", "status");
        const showBrowserWake = this.wakeIndicator(browserWake, this.zh ? "浏览器" : "Browser", request.signal);
        tools.append(browserDiagnostics);
        this.addBrowserWakeTest(tools, board.id, request.signal, showBrowserWake);
        this.addUpload(tools, board.id, request.signal);
        list.append(article);
        const path = `${endpoint}/${encodeURIComponent(board.id)}`;
        const trackNames = ["microphone", "input", "output", "playback_raw", "playback_processed"];
        const labels = this.zh ? ["麦克风测试", "模型输入", "模型输出", "播放测试 · 处理前", "播放测试 · 处理后"]
          : ["Microphone test", "Model input", "Model output", "Playback test · Before processing", "Playback test · After processing"];
        const players = labels.map((label, index) => {
          const container = document.createElement("div");
          const load = document.createElement("button");
          load.type = "button";
          load.textContent = label;
          const feedback = document.createElement("p");
          feedback.setAttribute("role", "status");
          container.append(load, feedback);
          container.hidden = true;
          tracks.append(container);
          load.addEventListener("click", async () => {
          load.disabled = true;
          const source = load.dataset.source;
          try {
            const blob = await (await get(source)).blob();
            if (request.signal.aborted || source !== load.dataset.source) return;
            const previous = container.querySelector("audio");
            if (previous) {
              URL.revokeObjectURL(previous.src);
              this.urls = this.urls.filter((url) => url !== previous.src);
            }
            const url = URL.createObjectURL(blob);
            this.urls.push(url);
            const player = document.createElement("audio");
            player.controls = true;
            player.src = url;
            const download = document.createElement("a");
            download.href = url;
            download.download = `rose-${trackNames[index]}-${board.id}.wav`;
            download.textContent = this.zh ? "下载 WAV" : "Download WAV";
            feedback.textContent = "";
            container.replaceChildren(load, feedback, player, download);
          } catch (error) {
            if (!request.signal.aborted) {
              feedback.textContent = `${this.zh ? "无法加载录音" : "Could not load recording"} (${error.message})`;
            }
          } finally {
            load.disabled = false;
          }
          });
          return { container, load, feedback };
        });
        let selectedSession;
        updates.push(async () => {
          const data = await (await get(`${path}/status`)).json();
          if (request.signal.aborted) return;
          const value = data.wake_test?.level;
          level.textContent = typeof value === "number" ? `${value.toFixed(1)} dBFS` : "—";
          const testLabels = this.zh
            ? { idle: "空闲", listening: "正在监听", detected: "已识别唤醒词", engine_unavailable: "唤醒词引擎不可用", no_detection: "未识别到唤醒词", no_audio: "未收到麦克风音频" }
            : { idle: "Idle", listening: "Listening", detected: "Wake word detected", engine_unavailable: "Wake word engine unavailable", no_detection: "No wake word detected", no_audio: "No microphone audio received" };
          const test = data.wake_test;
          wakeTest.textContent = [testLabels[test?.wake_status ?? "idle"], test?.wake_word, test?.wake_count].filter(Boolean).join(" · ");
          actions(data.audio_ready, data.duplex, data.conversation_pending_or_active);
          processing(data);
          showSatelliteWake(data.wake);
          const callState = data.session?.active ? (this.zh ? "通话中" : "In conversation")
            : data.conversation_pending_or_active ? (this.zh ? "正在连接" : "Connecting") : (this.zh ? "空闲" : "Idle");
          const echoState = this.zh ? (data.echo_cancellation ? "HA 回声消除已开启" : "HA 回声消除已关闭")
            : (data.echo_cancellation ? "HA echo cancellation on" : "HA echo cancellation off");
          session.textContent = `${callState} · ${echoState}`;
          const rate = (track) => ((data.session?.tracks[track]?.bitrate ?? 0) / 1000).toFixed(1);
          bitrate.textContent = this.zh
            ? `模型输入 ${rate("input")} kbps · 模型输出 ${rate("output")} kbps`
            : `Model input ${rate("input")} kbps · Model output ${rate("output")} kbps`;
          const receivedAt = this.formatTimestamp(data.session?.input_timestamp);
          modelInput.hidden = !receivedAt;
          modelInput.textContent = `${this.zh ? "模型输入开始" : "Model input started"} · ${receivedAt}`;
          transcript.replaceChildren(...(data.session?.text ?? []).map(({ role, text, partial, timestamp }) => {
            const row = document.createElement("p");
            row.className = "text";
            const name = role === "user" ? (this.zh ? "你" : "You") : (this.zh ? "模型" : "Model");
            row.textContent = [name, this.formatTimestamp(timestamp), `${text}${partial ? "…" : ""}`].filter(Boolean).join(" · ");
            return row;
          }));
          for (const [index, track] of trackNames.entries()) {
            const { container, load, feedback } = players[index];
            const metadata = data.session?.tracks[track];
            container.hidden = index === 0 ? !data.microphone : index >= 3 ? !data.playback_recording : !metadata?.bytes;
            load.dataset.source = index === 0 ? path : index >= 3 ? `${path}/${track}` : `${path}/${track}?session=${data.session?.id ?? ""}`;
            if ((index === 1 || index === 2) && selectedSession !== data.session?.id) {
              const previous = container.querySelector("audio");
              if (previous) {
                URL.revokeObjectURL(previous.src);
                this.urls = this.urls.filter((url) => url !== previous.src);
                container.replaceChildren(load, feedback);
              }
              feedback.textContent = "";
            }
            load.textContent = metadata?.truncated ? `${labels[index]} (${this.zh ? "前 120 秒" : "first 120 seconds"})` : labels[index];
          }
          selectedSession = data.session?.id;
          noRecordings.hidden = players.some(({ container }) => !container.hidden);
        });
      }
      const poll = async () => {
        try {
          await Promise.all(updates.map((update) => update()));
          if (!request.signal.aborted) status.textContent = "";
        } catch (error) {
          if (!request.signal.aborted) status.textContent = `${this.zh ? "无法更新调试状态" : "Could not update diagnostics"} (${error.message})`;
        } finally {
          if (!request.signal.aborted) this.poll = setTimeout(poll, 1000);
        }
      };
      if (updates.length) await poll();
    } catch (error) {
      if (!request.signal.aborted) {
        status.textContent = `${this.zh ? "无法加载录音列表" : "Could not load recordings"} (${error.message})`;
      }
    }
  }

  addCard(grid, zh, en) {
    const card = document.createElement("section");
    card.className = "card";
    const heading = document.createElement("h3");
    heading.textContent = this.zh ? zh : en;
    card.append(heading);
    grid.append(card);
    return card;
  }

  addMetric(list, zh, en) {
    const group = document.createElement("div");
    const label = document.createElement("dt");
    label.textContent = this.zh ? zh : en;
    const value = document.createElement("dd");
    value.textContent = "—";
    group.append(label, value);
    list.append(group);
    return value;
  }

  formatTimestamp(timestamp) {
    if (!Number.isFinite(timestamp)) return "";
    return new Date(timestamp * 1000).toLocaleString(this._hass.language, {
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3,
    });
  }

  wakeIndicator(element, source, signal) {
    let latest;
    let detected = false;
    let seen = false;
    let timer;
    const statuses = this.zh ? {
      verifying: "正在复核", confirmed: "复核通过", rejected: "Voice Support 拒绝了此次唤醒",
      unavailable: "Voice Support 未就绪或不支持此唤醒词", timed_out: "复核超时",
      no_verdict: "Voice Support 未返回复核结果", missing_audio: "缺少唤醒词音频",
      invalid_boundary: "复核返回的音频边界无效", verification_error: "复核出错",
      unconfirmed: "未获复核确认",
    } : {
      verifying: "Verifying", confirmed: "Verified", rejected: "Rejected by Voice Support",
      unavailable: "Voice Support unavailable for this wake word", timed_out: "Verification timed out",
      no_verdict: "Voice Support returned no verdict", missing_audio: "Wake word audio missing",
      invalid_boundary: "Invalid verified audio boundary", verification_error: "Verification failed",
      unconfirmed: "Not verified",
    };
    const render = () => {
      const label = detected ? (this.zh ? "已检测到" : "Detected") : (this.zh ? "未检测到" : "Not detected");
      const timestamp = this.formatTimestamp(latest?.timestamp);
      const lastDetection = timestamp && `${this.zh ? "最近检测" : "Last detection"}: ${timestamp}`;
      const verification = statuses[latest?.status];
      element.textContent = [source, latest?.phrase ?? "Hey Jarvis", label, lastDetection, verification].filter(Boolean).join(" · ");
    };
    render();
    signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
    return (result, fresh = false) => {
      const event = Number.isFinite(result?.timestamp) ? result : undefined;
      if (event?.timestamp !== latest?.timestamp) {
        clearTimeout(timer);
        detected = Boolean(event && (fresh || seen || Date.now() - event.timestamp * 1000 < 1000));
        if (detected) timer = setTimeout(() => { detected = false; render(); }, 1000);
        latest = event;
        render();
      } else if (event?.status !== latest?.status) {
        latest = event;
        render();
      }
      seen = true;
    };
  }

  addControls(card, id, signal) {
    const actions = document.createElement("div");
    actions.className = "actions";
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    card.append(actions, status);
    let ready = false;
    let duplex = false;
    let busy = false;
    let conversation = false;
    const controls = [
      ["conversation", "开始语音对话", "Start voice conversation"],
      ["stop", "停止语音对话", "Stop voice conversation"],
      ["microphone", "测试麦克风", "Test microphone"],
      ["speaker", "测试扬声器", "Test speaker"],
    ];
    const update = () => {
      for (const [action, button] of buttons) {
        button.disabled = busy || (action === "stop" ? !conversation : conversation || !ready || (!duplex && action !== "speaker"));
      }
    };
    const buttons = controls.map(([action, zh, en]) => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = this.zh ? zh : en;
      if (action === "conversation") button.className = "primary";
      actions.append(button);
      button.addEventListener("click", async () => {
        busy = true;
        update();
        status.textContent = this.zh ? "正在执行…" : "Working…";
        try {
          const response = await this._hass.fetchWithAuth(`/api/rose/voice_control/${encodeURIComponent(id)}/${action}`, {
            method: "POST", signal,
          });
          if (!response.ok) {
            const body = await response.json().catch(() => null);
            throw new Error(body?.message ?? `HTTP ${response.status}`);
          }
          status.textContent = "";
        } catch (error) {
          if (!signal.aborted) status.textContent = `${this.zh ? "操作失败" : "Action failed"} (${error.message})`;
        } finally {
          busy = false;
          update();
        }
      });
      return [action, button];
    });
    update();
    return (audioReady, hasDuplex, callPendingOrActive) => {
      if (!busy && (ready !== audioReady || duplex !== hasDuplex)) {
        status.textContent = audioReady ? "" : (this.zh ? "请连接卫星并开启音频。" : "Connect the satellite and turn on Audio.");
      }
      ready = audioReady;
      duplex = hasDuplex;
      conversation = callPendingOrActive;
      update();
    };
  }

  addProcessingControls(card, id, signal) {
    const form = document.createElement("form");
    form.className = "actions";
    const settings = [
      ["echo_cancellation", this.zh ? "HA 回声消除" : "HA echo cancellation"],
      ["noise_suppression", this.zh ? "HA 降噪" : "HA noise suppression"],
    ];
    const inputs = settings.map(([key, text]) => {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.disabled = true;
      label.append(input, text);
      form.append(label);
      return [key, input];
    });
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = this.zh ? "保存音频设置" : "Save audio settings";
    save.disabled = true;
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    form.append(save);
    card.append(form, status);
    let dirty = false;
    let saving = false;
    let busy = false;
    const update = () => {
      for (const [, input] of inputs) input.disabled = saving || busy;
      save.disabled = !dirty || saving || busy;
    };
    form.addEventListener("change", () => { dirty = true; update(); });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      saving = true;
      update();
      try {
        const options = Object.fromEntries(inputs.map(([key, input]) => [`voice_${key}`, input.checked]));
        const response = await this._hass.fetchWithAuth(`/api/rose/voice_control/${encodeURIComponent(id)}/processing`, {
          method: "POST", signal, headers: { "Content-Type": "application/json" }, body: JSON.stringify(options),
        });
        if (!response.ok) {
          const body = await response.json().catch(() => null);
          throw new Error(body?.message ?? `HTTP ${response.status}`);
        }
        dirty = false;
        status.textContent = this.zh ? "已保存，卫星将重载" : "Saved. The satellite will reload.";
      } catch (error) {
        if (!signal.aborted) status.textContent = error.message;
      } finally {
        saving = false;
        update();
      }
    });
    return (data) => {
      if (!dirty && !saving) for (const [key, input] of inputs) input.checked = Boolean(data[key]);
      busy = data.audio_processing_busy;
      update();
    };
  }

  addBrowserWakeTest(article, id, signal, showResult) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = this.zh ? "用浏览器麦克风测试 Hey Jarvis" : "Test Hey Jarvis with browser microphone";
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    article.append(button, status);
    button.addEventListener("click", async () => {
      button.disabled = true;
      let stream;
      let context;
      let timer;
      const stop = () => {
        stream?.getTracks().forEach((track) => track.stop());
        stream = undefined;
        if (context && context.state !== "closed") void context.close();
        context = undefined;
      };
      try {
        if (!navigator.mediaDevices?.getUserMedia) {
          throw new Error(this.zh ? "请通过 HTTPS 或 localhost 访问 HA" : "Open HA over HTTPS or localhost");
        }
        status.textContent = this.zh ? "等待麦克风授权…" : "Waiting for microphone permission…";
        context = new AudioContext();
        stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 } });
        if (signal.aborted) return;
        await context.audioWorklet.addModule(new URL(`./rose-wake-capture.js${new URL(import.meta.url).search}`, import.meta.url));
        if (signal.aborted) return;
        const frames = [];
        const node = new AudioWorkletNode(context, "rose-wake-capture", { numberOfOutputs: 0 });
        const source = context.createMediaStreamSource(stream);
        await context.resume();
        if (signal.aborted) return;
        status.textContent = this.zh ? "正在录音，请说 Hey Jarvis" : "Recording. Say Hey Jarvis.";
        let finish;
        await new Promise((resolve) => {
          finish = resolve;
          node.port.onmessage = ({ data }) => {
            if (frames.length >= 500) return;
            frames.push(data);
            if (frames.length === 500) resolve();
          };
          signal.addEventListener("abort", resolve, { once: true });
          timer = setTimeout(resolve, 5500);
          source.connect(node);
        });
        signal.removeEventListener("abort", finish);
        source.disconnect();
        node.port.onmessage = null;
        stop();
        if (signal.aborted) return;
        if (!frames.length) throw new Error(this.zh ? "没有收到麦克风音频" : "No microphone audio received");
        status.textContent = this.zh ? "正在检测唤醒词…" : "Checking wake word…";
        const response = await this._hass.fetchWithAuth(`/api/rose/browser_wake_test/${encodeURIComponent(id)}`, {
          method: "POST", body: new Blob(frames, { type: "application/octet-stream" }), signal,
        });
        const result = await response.json().catch(() => null);
        if (!response.ok) throw new Error(result?.message ?? `HTTP ${response.status}`);
        if (result.status !== "not_detected") showResult(result, true);
        status.textContent = "";
      } catch (error) {
        if (!signal.aborted) status.textContent = `${this.zh ? "测试失败" : "Test failed"} (${error.message})`;
      } finally {
        clearTimeout(timer);
        stop();
        button.disabled = false;
      }
    });
  }

  addUpload(article, id, signal) {
        const file = document.createElement("input");
        file.type = "file";
        file.accept = ".wav,audio/wav";
        file.setAttribute("aria-label", this.zh ? "选择 WAV 文件" : "Choose a WAV file");
        const play = document.createElement("button");
        play.type = "button";
        play.textContent = this.zh ? "上传并播放到卫星" : "Upload and play on satellite";
        play.disabled = true;
        file.addEventListener("change", () => { play.disabled = !file.files.length; });
        const status = document.createElement("p");
        status.setAttribute("role", "status");
        article.append(file, play, status);
        play.addEventListener("click", async () => {
          const wav = file.files[0];
          if (!wav) return;
          file.disabled = play.disabled = true;
          status.textContent = this.zh ? "正在上传和播放…" : "Uploading and playing…";
          try {
            const response = await this._hass.fetchWithAuth(`/api/rose/voice_debug_playback/${encodeURIComponent(id)}`, {
              method: "POST", body: wav, headers: { "Content-Type": "audio/wav" }, signal,
            });
            if (!response.ok) {
              const body = await response.json().catch(() => null);
              throw new Error(body?.message ?? `HTTP ${response.status}`);
            }
            status.textContent = this.zh ? "播放完成" : "Playback finished";
          } catch (error) {
            if (!signal.aborted) status.textContent = `${this.zh ? "播放失败" : "Playback failed"} (${error.message})`;
          } finally {
            file.disabled = play.disabled = false;
          }
        });
  }
}

customElements.define("rose-recordings", RoseRecordings);
