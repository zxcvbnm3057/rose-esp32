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
        button { padding: 8px 14px; color: inherit; background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 8px; cursor: pointer; }
        a { color: var(--primary-color); }
      </style>
      <header><ha-menu-button></ha-menu-button><h1></h1></header>
      <main><button type="button"></button><p role="status"></p><section></section></main>`;
    this.shadowRoot.querySelector("ha-menu-button").hass = this._hass;
    this.shadowRoot.querySelector("h1").textContent = this.zh ? "Rose 麦克风录音" : "Rose microphone recordings";
    const refresh = this.shadowRoot.querySelector("button");
    refresh.textContent = this.zh ? "刷新" : "Refresh";
    refresh.addEventListener("click", () => this.load());
    void this.load();
  }

  async load() {
    this.request?.abort();
    this.releaseAudio();
    const request = this.request = new AbortController();
    const status = this.shadowRoot.querySelector("p");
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
      status.textContent = boards.length ? "" : (this.zh ? "请先完成一次麦克风测试。" : "Run Test microphone to create a recording.");
      for (const board of boards) {
        const article = document.createElement("article");
        const title = document.createElement("h2");
        title.textContent = board.title;
        const load = document.createElement("button");
        load.textContent = this.zh ? "加载录音" : "Load recording";
        const feedback = document.createElement("p");
        feedback.setAttribute("role", "status");
        article.append(title, load, feedback);
        list.append(article);
        load.addEventListener("click", async () => {
          load.disabled = true;
          try {
            const blob = await (await get(`${endpoint}/${encodeURIComponent(board.id)}`)).blob();
            if (request.signal.aborted) return;
            const url = URL.createObjectURL(blob);
            this.urls.push(url);
            const player = document.createElement("audio");
            player.controls = true;
            player.src = url;
            const download = document.createElement("a");
            download.href = url;
            download.download = `rose-microphone-${board.id}.wav`;
            download.textContent = this.zh ? "下载 WAV" : "Download WAV";
            feedback.textContent = "";
            load.replaceWith(player, download);
          } catch (error) {
            if (!request.signal.aborted) {
              feedback.textContent = `${this.zh ? "无法加载录音" : "Could not load recording"} (${error.message})`;
              load.disabled = false;
            }
          }
        });
        if (entryId) load.click();
      }
    } catch (error) {
      if (!request.signal.aborted) {
        status.textContent = `${this.zh ? "无法加载录音列表" : "Could not load recordings"} (${error.message})`;
      }
    }
  }
}

customElements.define("rose-recordings", RoseRecordings);
