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
        main { max-width: 680px; margin: auto; padding: 16px; }
        article { margin-block: 12px; padding: 16px; border: 1px solid var(--divider-color); border-radius: 12px; }
        h1, h2 { font-size: 1.125rem; margin: 0; }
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
        const transcript = document.createElement("div");
        const tracks = document.createElement("div");
        article.append(title, wake, session, bitrate, transcript, tracks);
        this.addUpload(article, board.id, request.signal);
        list.append(article);
        const path = `${endpoint}/${encodeURIComponent(board.id)}`;
        const labels = this.zh ? ["麦克风测试", "模型输入", "模型输出"] : ["Microphone test", "Model input", "Model output"];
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
            download.download = `rose-${["microphone", "model-input", "model-output"][index]}-${board.id}.wav`;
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
          const wakeStatus = { detected: this.zh ? "已检测" : "Detected", confirmed: this.zh ? "复核通过" : "Confirmed", unconfirmed: this.zh ? "未通过复核" : "Unconfirmed" };
          const level = data.wake_test?.level;
          wake.textContent = data.wake
            ? `${data.wake.phrase} · ${wakeStatus[data.wake.status]}`
            : (this.zh ? "等待唤醒词检测" : "Waiting for wake word detection");
          if (typeof level === "number") wake.textContent += ` · ${level.toFixed(1)} dBFS`;
          session.textContent = data.session?.active ? (this.zh ? "通话中" : "In conversation") : (this.zh ? "空闲" : "Idle");
          const rate = (track) => ((data.session?.tracks[track]?.bitrate ?? 0) / 1000).toFixed(1);
          bitrate.textContent = this.zh
            ? `模型输入 ${rate("input")} kbps · 模型输出 ${rate("output")} kbps`
            : `Model input ${rate("input")} kbps · Model output ${rate("output")} kbps`;
          transcript.replaceChildren(...(data.session?.text ?? []).map(({ role, text, partial }) => {
            const row = document.createElement("p");
            row.className = "text";
            const name = role === "user" ? (this.zh ? "你" : "You") : (this.zh ? "模型" : "Model");
            row.textContent = `${name} · ${text}${partial ? "…" : ""}`;
            return row;
          }));
          for (const [index, track] of ["microphone", "input", "output"].entries()) {
            const { container, load, feedback } = players[index];
            const metadata = data.session?.tracks[track];
            container.hidden = index === 0 ? !data.microphone : !metadata?.bytes;
            load.dataset.source = index === 0 ? path : `${path}/${track}?session=${data.session?.id ?? ""}`;
            if (index && selectedSession !== data.session?.id) {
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
