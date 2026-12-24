// Qubo faces card: pick a recent face from the doorbell, type a name, teach it.
// Served and registered by the qubo_doorbell integration; add it from the dashboard card picker.

class QuboFacesCard extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) {
      this._render();
      this._load();
    }
  }

  connectedCallback() {
    this._timer = setInterval(() => this._load(true), 60000);
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  getCardSize() {
    return 6;
  }

  static getStubConfig() {
    return {};
  }

  async _load(quiet) {
    if (!this._hass) return;
    try {
      const res = await this._hass.callWS({ type: "qubo_doorbell/faces" });
      const sig = JSON.stringify((res.photos || []).map((p) => [p.id, p.name]).concat(res.names || []));
      if (quiet && sig === this._sig) return; // nothing new: don't redraw under the user's typing
      this._sig = sig;
      this._photos = res.photos || [];
      this._names = res.names || [];
      if (!this._photos.find((p) => p.id === this._selected)) {
        this._selected = this._photos.length ? this._photos[0].id : null;
      }
      this._draw();
      if (!quiet) this._status("", "");
    } catch (err) {
      this._status(`Could not load faces: ${err.message || err}`, "error");
    }
  }

  _render() {
    const root = this.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>
        ha-card { padding: 16px; }
        .head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
        .title { font-size: 1.2em; font-weight: 500; }
        button { font: inherit; cursor: pointer; border: none; border-radius: 6px; padding: 8px 14px; }
        .refresh { background: none; color: var(--primary-color); padding: 4px 8px; }
        .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(84px, 1fr)); gap: 8px; }
        .face { cursor: pointer; border: 3px solid transparent; border-radius: 8px; overflow: hidden;
                background: var(--secondary-background-color); text-align: center; font-size: 0.75em; }
        .face img { width: 100%; aspect-ratio: 1; object-fit: cover; display: block; }
        .face.sel { border-color: var(--primary-color); }
        .face .n { padding: 2px 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .face .t { color: var(--secondary-text-color); padding-bottom: 3px; }
        .big { display: flex; gap: 16px; margin-top: 16px; align-items: flex-start; flex-wrap: wrap; }
        .big img { width: 180px; height: 180px; object-fit: cover; border-radius: 8px; }
        .form { flex: 1; min-width: 180px; display: flex; flex-direction: column; gap: 8px; }
        .meta { color: var(--secondary-text-color); font-size: 0.9em; }
        input { font: inherit; padding: 8px; border-radius: 6px; border: 1px solid var(--divider-color);
                background: var(--card-background-color); color: var(--primary-text-color); }
        .teach { background: var(--primary-color); color: var(--text-primary-color, #fff); }
        .teach[disabled] { opacity: 0.5; cursor: default; }
        .msg { padding: 8px 10px; border-radius: 6px; display: none; }
        .msg.ok { display: block; background: rgba(67,160,71,0.15); color: var(--success-color, #43a047); }
        .msg.error { display: block; background: rgba(219,68,55,0.15); color: var(--error-color, #db4437); }
        .empty { color: var(--secondary-text-color); padding: 12px 0; }
      </style>
      <ha-card>
        <div class="head"><span class="title">Qubo faces</span>
          <button class="refresh" title="Refresh">Refresh</button></div>
        <div class="grid"></div>
        <div class="big"></div>
      </ha-card>`;
    root.querySelector(".refresh").addEventListener("click", () => this._load());
  }

  _fmt(iso) {
    const d = new Date(iso);
    return d.toLocaleString([], { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
  }

  _draw() {
    const root = this.shadowRoot;
    const grid = root.querySelector(".grid");
    const big = root.querySelector(".big");
    grid.innerHTML = "";
    if (!this._photos.length) {
      grid.innerHTML = `<div class="empty">No faces yet. New motion or ring photos with a face appear here.</div>`;
      big.innerHTML = "";
      return;
    }
    for (const p of this._photos) {
      const el = document.createElement("div");
      el.className = "face" + (p.id === this._selected ? " sel" : "");
      el.innerHTML = `<img src="${p.thumb}" alt=""><div class="n"></div><div class="t"></div>`;
      el.querySelector(".n").textContent = p.name === "unknown" ? "unknown" : p.name;
      el.querySelector(".t").textContent = this._fmt(p.time);
      el.addEventListener("click", () => {
        this._selected = p.id;
        this._draw();
        this._status("", "");
      });
      grid.appendChild(el);
    }
    const p = this._photos.find((x) => x.id === this._selected) || this._photos[0];
    const typed = big.querySelector("input") ? big.querySelector("input").value : "";
    big.innerHTML = `
      <img src="${p.thumb}" alt="">
      <div class="form">
        <div class="meta"></div>
        <input list="qubo-names" placeholder="Who is this? e.g. mei" maxlength="32">
        <datalist id="qubo-names"></datalist>
        <button class="teach">Teach face</button>
        <div class="msg"></div>
      </div>`;
    big.querySelector(".meta").textContent =
      `${this._fmt(p.time)} · ${p.file}` + (p.faces > 1 ? ` · ${p.faces} faces (the largest is used)` : "") +
      (p.name !== "unknown" ? ` · currently: ${p.name}` : "");
    const dl = big.querySelector("datalist");
    for (const n of this._names) {
      const o = document.createElement("option");
      o.value = n;
      dl.appendChild(o);
    }
    const input = big.querySelector("input");
    input.value = typed;
    const btn = big.querySelector(".teach");
    const go = () => this._teach(p, input.value.trim(), btn);
    btn.addEventListener("click", go);
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
  }

  async _teach(p, name, btn) {
    if (!name) {
      this._status("Type a name first.", "error");
      return;
    }
    if (!/^[A-Za-z0-9][A-Za-z0-9 _-]{0,31}$/.test(name)) {
      this._status("Use letters, numbers, spaces, - or _ (max 32).", "error");
      return;
    }
    btn.disabled = true;
    btn.textContent = "Teaching…";
    try {
      const res = await this._hass.callWS({ type: "qubo_doorbell/teach", photo: p.id, name });
      await this._load(true);
      this._status(`Saved as ${res.name}` + (res.photos ? ` (${res.photos} photos of ${res.name} now).` : "."), "ok");
    } catch (err) {
      this._status(err.message || String(err), "error");
      btn.disabled = false;
      btn.textContent = "Teach face";
    }
  }

  _status(text, kind) {
    const el = this.shadowRoot && this.shadowRoot.querySelector(".msg");
    if (!el) return;
    el.textContent = text;
    el.className = "msg" + (kind ? " " + kind : "");
  }
}

customElements.define("qubo-faces-card", QuboFacesCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "qubo-faces-card",
  name: "Qubo faces",
  description: "Pick a recent doorbell face and teach the Qubo vision app who it is.",
});
