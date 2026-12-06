// Screensaver Art (Decky plugin). Hand-written ES module using the current Decky
// plugin API (the same loader connection @decky/api compiles to); no build step needed.
const manifest = { name: "Screensaver Art" };
const API_VERSION = 2;
const loaderAPI = window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit;
if (!loaderAPI) throw new Error("[Screensaver Art] Decky loader API not initialised");
let api;
try { api = loaderAPI.connect(API_VERSION, manifest.name); }
catch (e) { api = loaderAPI.connect(1, manifest.name); }
const callable = api.callable;

// backend.call("method", arg1, arg2, ...) -> { success, result } (never throws)
const backend = {
  async call(method, ...args) {
    try { return { success: true, result: await callable(method)(...args) }; }
    catch (e) { return { success: false, result: String((e && e.message) || e) }; }
  },
};

const React = SP_REACT;
const h = React.createElement;
const { useState, useEffect, useRef, useCallback } = React;

  // ---- Steam's own screensaver setting (Settings > Customization > Screensaver)
  // Stored as client setting 16005 "screensaver_settings" = JSON string.
  function varint(n) {
    const out = [];
    while (true) { const b = n & 0x7f; n = Math.floor(n / 128); if (n) out.push(b | 0x80); else { out.push(b); return out; } }
  }
  function readSaver() {
    let v = {};
    try {
      const s = window.settingsStore && window.settingsStore.clientSettings &&
        window.settingsStore.clientSettings.screensaver_settings;
      v = (s ? JSON.parse(s) : {}).gameslideshow || {};
    } catch (e) { v = {}; }
    return { gameartwork: v.gameartwork || "recent", userscreenshots: v.userscreenshots || "general" };
  }
  function writeSaver(patch) {
    const cur = Object.assign(readSaver(), patch);
    const json = JSON.stringify({ gameslideshow: cur });
    const bytes = Array.from(new TextEncoder().encode(json));
    const msg = varint(16005 * 8 + 2).concat(varint(bytes.length), bytes);
    let bin = ""; msg.forEach((b) => { bin += String.fromCharCode(b); });
    return SteamClient.Settings.SetSetting(btoa(bin));
  }

  function ago(ts) {
    if (!ts) return "never";
    const m = Math.round((Date.now() / 1000 - ts) / 60);
    if (m < 1) return "just now";
    if (m < 60) return m + " min ago";
    const hrs = Math.round(m / 60);
    return hrs < 48 ? hrs + " h ago" : Math.round(hrs / 24) + " days ago";
  }
  function nextTime(ts) {
    if (!ts) return "–";
    const d = new Date(ts * 1000);
    const t = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    return d.toDateString() === new Date().toDateString() ? "at " + t : "tomorrow at " + t;
  }

  function GameRow({ g, busy, onShuffle, onKeep }) {
    return h(DFL.PanelSectionRow, null,
      h("div", { style: { display: "flex", flexDirection: "column", gap: 4, width: "100%", paddingBottom: 6 } },
        h(DFL.Focusable, {
          onActivate: () => !busy && !g.keep && onShuffle(g.appid),
          onClick: () => !busy && !g.keep && onShuffle(g.appid),
          focusClassName: "gpfocus", focusWithinClassName: "gpfocuswithin",
          style: { position: "relative", borderRadius: 6, overflow: "hidden", aspectRatio: "16 / 9",
                   background: "rgba(255,255,255,0.06)" },
        },
          g.img && !g.keep ? h("img", { src: g.img, style: { width: "100%", height: "100%", objectFit: "cover", display: "block",
                                                       opacity: busy ? 0.5 : 1 } }) :
            h("div", { style: { height: "100%", display: "flex", alignItems: "center", justifyContent: "center",
                                fontSize: 12, opacity: 0.7, padding: 8, textAlign: "center" } },
              g.keep ? (g.had_own_art ? "Your own art" : "Steam's default art") : "No picture yet"),
          h("div", { style: { position: "absolute", left: 0, right: 0, bottom: 0, padding: "14px 8px 4px",
                              background: "linear-gradient(transparent, rgba(0,0,0,0.85))", fontSize: 12,
                              display: "flex", justifyContent: "space-between" } },
            h("span", { style: { fontWeight: 600, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" } }, g.name),
            !g.keep ? h("span", { style: { opacity: 0.8, flexShrink: 0, marginLeft: 6 } },
              g.quality || "") : null)),
        h(DFL.ToggleField, {
          label: "Keep my own art", checked: !!g.keep, disabled: busy,
          description: g.keep ? null : "Press the picture for a new one",
          onChange: (v) => onKeep(g.appid, v),
        })));
  }

  function Content() {
    const [st, setSt] = useState(null);
    const [err, setErr] = useState("");
    const [saver, setSaver] = useState(readSaver());
    const [working, setWorking] = useState(false);
    const timer = useRef(null);
    const alive = useRef(true);

    const load = useCallback(async (thumbs) => {
      const r = await backend.call("status", !!thumbs);
      if (!alive.current) return null;
      if (!r.success) { setErr(String(r.result)); return null; }
      setErr(r.result.error || "");
      setSt((old) => {
        const n = r.result;
        if (!thumbs && old) {  // keep pictures we already have
          const imgs = {}; (old.games || []).forEach((g) => { if (g.img) imgs[g.appid + ":" + g.current] = g.img; });
          (n.games || []).forEach((g) => { const k = g.appid + ":" + g.current; if (imgs[k]) g.img = imgs[k]; });
        }
        return n;
      });
      return r.result;
    }, []);

    // While a job runs, poll lightly; when it ends, reload with pictures.
    const watch = useCallback(() => {
      clearTimeout(timer.current);
      setWorking(true);
      const tick = async () => {
        const s = await load(false);
        if (!alive.current) return;
        if (s && (s.busy || s.upscaler === "installing")) { timer.current = setTimeout(tick, 3000); return; }
        await load(true);
        setWorking(false);
      };
      timer.current = setTimeout(tick, 1500);
    }, [load]);

    useEffect(() => {
      alive.current = true;
      load(true).then((s) => { if (s && (s.busy || s.upscaler === "installing")) watch(); });
      return () => { alive.current = false; clearTimeout(timer.current); };
    }, []);

    const act = useCallback(async (method, args) => {
      const r = await backend.call(method, ...(args || []));
      if (!r.success || (r.result && r.result.ok === false)) {
        setErr(String(r.success ? r.result.error : r.result)); return;
      }
      watch();
    }, [watch]);

    const setScreens = useCallback(async (on) => {
      try { await writeSaver({ userscreenshots: on ? "general" : "none" }); } catch (e) { setErr(String(e)); }
      setTimeout(() => setSaver(readSaver()), 400);
    }, []);

    const busy = working || (st && st.busy);
    const games = (st && st.games) || [];
    const fresh = games.filter((g) => g.current && !g.keep).length;

    let line = "Loading…";
    if (st) {
      line = busy ? "Picking new pictures…" :
        fresh + " of " + games.length + " games rotating · last change " + ago(st.last_run);
    }

    return h(React.Fragment, null,
      h(DFL.PanelSection, null,
        h(DFL.PanelSectionRow, null,
          h("div", { style: { fontSize: 12, opacity: 0.85, lineHeight: 1.4 } },
            line,
            st && st.next ? h("div", null, "Next shuffle " + nextTime(Math.max(st.next, Date.now() / 1000))) : null,
            err ? h("div", { style: { color: "#ff8080" } }, err) : null)),
        h(DFL.PanelSectionRow, null,
          h(DFL.ButtonItem, { layout: "below", disabled: !!busy, onClick: () => act("shuffle") },
            busy ? "Working…" : "Shuffle now"))),
      h(DFL.PanelSection, { title: "Settings" },
        h(DFL.PanelSectionRow, null,
          h(DFL.ToggleField, {
            label: "AI upscaling", checked: !!(st && st.upscale), disabled: !st || st.size === "1080",
            description: !st ? null :
              st.size === "1080" ? "Not needed: the store screenshots already match a 1080p screen" :
              st.upscaler === "installing" ? "Downloading the upscaler (Real-ESRGAN, 47 MB)…" :
              st.upscaler === "error" ? "Upscaler download failed: " + st.upscaler_error :
              (st.upscale && st.upscaler !== "ready") ? "The upscaler downloads before the next shuffle" :
              "AI-upscales the 1080p store screenshots to " + st.size_label + " on the GPU (a few seconds each, never while a game runs)" +
              (st.upscaler === "ready" ? "" : ". Downloads Real-ESRGAN (47 MB) once."),
            onChange: async (v) => { await backend.call("set_upscale", v); watch(); },
          })),
        h(DFL.PanelSectionRow, null,
          h(DFL.DropdownItem, {
            label: "Picture size",
            description: st && st.screen ? "Your screen: " + st.screen[0] + "×" + st.screen[1] : null,
            rgOptions: [
              { data: "auto", label: "Auto" + (st && st.resolution === "auto" ? " (" + st.size_label + ")" : "") },
              { data: "1080", label: "1080p" }, { data: "1440", label: "1440p" }, { data: "2160", label: "4K" }],
            selectedOption: (st && st.resolution) || "auto",
            onChange: async (o) => { await backend.call("set_resolution", o.data); load(false); },
          })),
        h(DFL.PanelSectionRow, null,
          h(DFL.DropdownItem, {
            label: "Shuffle every",
            rgOptions: ((st && st.intervals) || [3, 6, 12, 24]).map((x) => ({ data: x, label: x + " hours" })),
            selectedOption: (st && st.interval) || 6,
            onChange: async (o) => { await backend.call("set_interval", o.data); load(false); },
          })),
        h(DFL.PanelSectionRow, null,
          h(DFL.ToggleField, {
            label: "Show my screenshots", checked: saver.userscreenshots !== "none",
            description: "Mix your own Steam screenshots into the screensaver",
            onChange: setScreens,
          }))),
      h(DFL.PanelSection, { title: "Games in the screensaver" },
        games.length ? games.map((g) => h(GameRow, {
          key: g.appid, g: g, busy: !!busy,
          onShuffle: (id) => act("shuffle_one", [id]),
          onKeep: (id, v) => act("keep", [id, v]),
        })) : h(DFL.PanelSectionRow, null, h("div", { style: { fontSize: 12, opacity: 0.7 } },
          st ? "No games yet – play something first." : "Loading…"))),
      h(DFL.PanelSection, null,
        h(DFL.PanelSectionRow, null,
          h(DFL.ButtonItem, {
            layout: "below", disabled: !!busy,
            onClick: () => DFL.showModal(h(DFL.ConfirmModal, {
              strTitle: "Put the original art back?",
              strDescription: "Every game gets its original banner back (your own custom art where you had some). Shuffle again any time.",
              strOKButtonText: "Restore",
              onOK: () => act("restore"),
            })),
          }, "Restore original art"))));
  }

  const icon = h("svg", { viewBox: "0 0 24 24", width: "1em", height: "1em", fill: "currentColor" },
    h("path", { d: "M4 4h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zm0 2v9.6l4.3-4.3a1 1 0 0 1 1.4 0l3.3 3.3 2.3-2.3a1 1 0 0 1 1.4 0L20 15.6V6H4zm12.5 1.5a1.75 1.75 0 1 1 0 3.5 1.75 1.75 0 0 1 0-3.5z" }));

export default function plugin() {
  return {
    name: manifest.name,
    titleView: h("div", { className: DFL.staticClasses.Title }, manifest.name),
    content: h(Content),
    icon: icon,
  };
}
