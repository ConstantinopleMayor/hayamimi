"""Local subtitle overlay server for OBS (Mojicast-style).

Serves an overlay page at http://localhost:<port>/ suitable for an OBS
browser source (transparent background), and streams partial/final subtitle
events over SSE at /events. Designed to be driven by realtime_transcribe.py.
"""
import http.server
import json
import queue
import threading

OVERLAY_HTML = """<!doctype html>
<meta charset="utf-8">
<style>
  html, body { margin: 0; background: transparent; overflow: hidden; }
  #box {
    position: absolute; left: 0; right: 0; bottom: 4vh;
    text-align: center; font-family: "Yu Gothic UI", "Meiryo", sans-serif;
    font-size: 5vh; line-height: 1.4; color: #fff;
    text-shadow: 0 0 8px #000, 0 0 4px #000, 2px 2px 2px #000;
  }
  #final-line, #partial-line { display: block; min-height: 1.4em; }
  #partial-line { opacity: 0.75; font-style: italic; font-size: 0.8em; }
</style>
<div id="box"><span id="final-line"></span><span id="partial-line"></span></div>
<script>
  // ?show=final / ?show=partial renders only that row, so OBS can place the
  // confirmed line and the in-progress line as two independent sources.
  const mode = new URLSearchParams(location.search).get("show") || "both";
  const fin = document.getElementById("final-line");
  const par = document.getElementById("partial-line");
  if (mode === "final") par.style.display = "none";
  if (mode === "partial") fin.style.display = "none";
  let clearTimer = null;
  const es = new EventSource("/events");
  es.onmessage = (e) => {
    const ev = JSON.parse(e.data);
    // Any message -- partial included -- means the session is still live,
    // so postpone clearing the confirmed line: a run of partials right
    // after a final (the speaker keeps talking) must not let the 6s timer
    // wipe the final out from under them.
    if (clearTimer) { clearTimeout(clearTimer); clearTimer = null; }
    if (ev.type === "partial") {
      par.textContent = ev.text;
    } else if (ev.type === "final") {
      fin.textContent = ev.text;
      par.textContent = "";
    }
    clearTimer = setTimeout(() => { fin.textContent = ""; }, 6000);
  };
</script>
"""


TRANSCRIPT_HTML = """<!doctype html>
<meta charset="utf-8">
<title>Transcript</title>
<style>
  body { margin: 0; padding: 2rem; background: #111; color: #eee;
         font-family: "Yu Gothic UI", "Meiryo", sans-serif; font-size: 1.1rem; line-height: 1.8; }
  #lines p { margin: 0.2rem 0; }
  .lang { color: #888; font-size: 0.8em; margin-right: 0.6em; }
</style>
<div id="lines"></div>
<script>
  const box = document.getElementById("lines");
  const es = new EventSource("/events");
  es.onmessage = (e) => {
    const ev = JSON.parse(e.data);
    if (ev.type !== "refine") return;
    const p = document.createElement("p");
    const langTag = document.createElement("span");
    langTag.className = "lang";
    langTag.textContent = "[" + (ev.lang || "?") + "]";
    p.appendChild(langTag);
    p.appendChild(document.createTextNode(ev.text));
    box.appendChild(p);
    window.scrollTo(0, document.body.scrollHeight);
  };
</script>
"""


DASHBOARD_HTML = '<!doctype html>\n<html lang="ja">\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>hayamimi</title>\n<link rel="preconnect" href="https://fonts.googleapis.com">\n<link href="https://fonts.googleapis.com/css2?family=Shippori+Mincho+B1:wght@600;800&family=Zen+Kaku+Gothic+New:wght@400;500;700&family=IBM+Plex+Mono:wght@400;600&display=swap" rel="stylesheet">\n<style>\n  :root {\n    --ink: #0d0f13; --ink-2: #14171d; --line: #2a2f3a;\n    --paper: #ece5d8; --paper-dim: #b0a898;\n    --shu: #e04f2f;\n    --c-ja: #e04f2f; --c-en: #5b7fd4; --c-zh: #d4a13c; --c-ko: #3fae9d; --c-yue: #b06bc6; --c-xx: #7a8194;\n    --mono: "IBM Plex Mono", monospace;\n  }\n  * { box-sizing: border-box; }\n  html, body { height: 100%; }\n  body {\n    margin: 0; background: var(--ink); color: var(--paper);\n    font-family: "Zen Kaku Gothic New", "Yu Gothic UI", sans-serif;\n    background-image:\n      radial-gradient(1200px 500px at 85% -10%, rgba(224,79,47,.07), transparent 60%),\n      repeating-linear-gradient(0deg, transparent 0 2px, rgba(255,255,255,.006) 2px 4px);\n    display: flex; flex-direction: column; overflow: hidden;\n  }\n  header {\n    display: flex; align-items: baseline; gap: 1.1rem;\n    padding: .9rem 1.6rem .7rem; border-bottom: 1px solid var(--line);\n    flex: none;\n  }\n  .logotype { font-family: "Shippori Mincho B1", serif; font-weight: 800;\n    font-size: 1.7rem; letter-spacing: .12em; }\n  .logotype em { font-style: normal; color: var(--shu); }\n  .romaji { font-family: var(--mono); font-size: .72rem; letter-spacing: .3em;\n    color: var(--paper-dim); }\n  .spacer { flex: 1; }\n  .chip { font-family: var(--mono); font-size: .72rem; color: var(--paper-dim);\n    border: 1px solid var(--line); border-radius: 3px; padding: .25rem .6rem; }\n  .chip b { color: var(--paper); font-weight: 600; }\n  #live-dot { width: .55rem; height: .55rem; border-radius: 50%;\n    background: var(--c-xx); align-self: center; }\n  #live-dot.on { background: var(--shu);\n    animation: pulse 1.6s ease-out infinite; }\n  @keyframes pulse {\n    from { box-shadow: 0 0 0 0 rgba(224,79,47,.5); }\n    to { box-shadow: 0 0 0 10px rgba(224,79,47,0); } }\n\n  #partial-strip {\n    flex: none; padding: 1.2rem 1.6rem 1.1rem; min-height: 5.6rem;\n    border-bottom: 1px solid var(--line); background: var(--ink-2);\n    position: relative; overflow: hidden;\n  }\n  #partial-strip::before {\n    content: "いま聞き取り中"; position: absolute; top: .55rem; left: 1.65rem;\n    font-size: .62rem; letter-spacing: .35em; color: var(--paper-dim);\n  }\n  #partial-text {\n    font-family: "Shippori Mincho B1", serif; font-weight: 600;\n    font-size: 1.5rem; line-height: 1.5; margin-top: 1rem; min-height: 2.2rem;\n  }\n  #partial-text.idle { color: var(--paper-dim); opacity: .5; }\n  .caret { display: inline-block; width: .5em; height: 1.05em;\n    background: var(--shu); vertical-align: -0.12em; margin-left: .18em;\n    animation: blink 1s steps(2) infinite; }\n  @keyframes blink { 50% { opacity: 0; } }\n\n  main { flex: 1; display: grid; grid-template-columns: minmax(0, 7fr) minmax(0, 5fr);\n    min-height: 0; }\n  section { display: flex; flex-direction: column; min-height: 0; }\n  section + section { border-left: 1px solid var(--line); }\n  h2 { flex: none; margin: 0; padding: .7rem 1.6rem; font-size: .68rem;\n    font-weight: 700; letter-spacing: .35em; color: var(--paper-dim);\n    border-bottom: 1px solid var(--line); }\n  h2 span { color: var(--shu); }\n  .scroll { flex: 1; overflow-y: auto; padding: 1rem 1.6rem 2rem;\n    scrollbar-width: thin; scrollbar-color: var(--line) transparent; }\n\n  .final-card {\n    display: grid; grid-template-columns: auto 1fr auto; gap: .7rem;\n    align-items: baseline; padding: .55rem 0;\n    border-bottom: 1px dashed rgba(42,47,58,.7);\n    animation: rise .28s cubic-bezier(.2,.9,.3,1) both;\n  }\n  @keyframes rise { from { opacity: 0; transform: translateY(8px); } }\n  .badges { display: flex; gap: .35rem; align-items: center; }\n  .lang-badge { font-family: var(--mono); font-size: .62rem; font-weight: 600;\n    padding: .12rem .42rem; border-radius: 2px; color: var(--ink);\n    letter-spacing: .08em; }\n  .spk { font-family: var(--mono); font-size: .62rem; color: var(--paper-dim);\n    border: 1px solid var(--line); padding: .1rem .34rem; border-radius: 2px; }\n  .final-text { font-size: 1.02rem; line-height: 1.65; }\n  .lat { font-family: var(--mono); font-size: .66rem; color: var(--paper-dim); }\n  .trans-line { grid-column: 2; font-size: .85rem; color: var(--paper-dim);\n    line-height: 1.5; }\n  .trans-line b { font-family: var(--mono); font-size: .6rem; font-weight: 600;\n    color: var(--shu); margin-right: .45em; letter-spacing: .1em; }\n\n  .refine-p { margin: 0 0 1rem; font-family: "Shippori Mincho B1", serif;\n    font-weight: 600; font-size: 1.02rem; line-height: 1.9;\n    animation: rise .3s ease both; }\n  .refine-p .meta { font-family: var(--mono); font-size: .62rem; font-weight: 400;\n    color: var(--paper-dim); display: block; margin-bottom: .18rem;\n    letter-spacing: .12em; }\n  .refine-p .meta i { font-style: normal; color: var(--shu); }\n\n  footer { flex: none; display: flex; gap: 1.4rem; padding: .5rem 1.6rem;\n    border-top: 1px solid var(--line); font-family: var(--mono);\n    font-size: .66rem; color: var(--paper-dim); }\n  @media (max-width: 860px) { main { grid-template-columns: 1fr; }\n    section + section { border-left: 0; border-top: 1px solid var(--line); } }\n</style>\n<body>\n<header>\n  <div id="live-dot"></div>\n  <div class="logotype">早<em>耳</em></div>\n  <div class="romaji">hayamimi</div>\n  <div class="spacer"></div>\n  <div class="chip">確定 <b id="n-finals">0</b></div>\n  <div class="chip">平均応答 <b id="mean-lat">&ndash;</b> ms</div>\n  <div class="chip">言語 <b id="langs-seen">&ndash;</b></div>\n</header>\n\n<div id="partial-strip">\n  <div id="partial-text" class="idle">マイクの音声を待っています<span class="caret"></span></div>\n</div>\n\n<main>\n  <section>\n    <h2>確定フィード <span>LIVE</span></h2>\n    <div class="scroll" id="feed"></div>\n  </section>\n  <section>\n    <h2>清書 <span>REFINED</span></h2>\n    <div class="scroll" id="refined"></div>\n  </section>\n</main>\n\n<footer>\n  <div id="conn">connecting&hellip;</div>\n  <div>overlay: /</div>\n  <div>transcript: /transcript</div>\n</footer>\n\n<script>\n  const LANG_COLOR = { ja: "var(--c-ja)", en: "var(--c-en)", zh: "var(--c-zh)",\n                       ko: "var(--c-ko)", yue: "var(--c-yue)" };\n  const feed = document.getElementById("feed");\n  const refined = document.getElementById("refined");\n  const partial = document.getElementById("partial-text");\n  const dot = document.getElementById("live-dot");\n  let finals = 0, latSum = 0, langs = new Set(), lastCard = null, idleTimer = null;\n  const cardsBySeq = new Map();   // final seq -> card (late translations land here)\n\n  function badge(lang) {\n    const b = document.createElement("span");\n    b.className = "lang-badge";\n    b.style.background = LANG_COLOR[lang] || "var(--c-xx)";\n    b.textContent = lang || "??";\n    return b;\n  }\n  function stick(el) { el.scrollTop = el.scrollHeight; }\n\n  const es = new EventSource("/events");\n  es.onopen = () => { document.getElementById("conn").textContent = "connected"; dot.classList.add("on"); };\n  es.onerror = () => { document.getElementById("conn").textContent = "reconnecting…"; dot.classList.remove("on"); };\n  es.onmessage = (e) => {\n    const ev = JSON.parse(e.data);\n    if (ev.type === "partial") {\n      partial.classList.remove("idle");\n      partial.textContent = ev.text;\n      const c = document.createElement("span"); c.className = "caret";\n      partial.appendChild(c);\n      clearTimeout(idleTimer);\n      idleTimer = setTimeout(() => partial.classList.add("idle"), 4000);\n    } else if (ev.type === "final") {\n      const card = document.createElement("div"); card.className = "final-card";\n      const badges = document.createElement("div"); badges.className = "badges";\n      badges.appendChild(badge(ev.lang));\n      if (ev.speaker) { const s = document.createElement("span");\n        s.className = "spk"; s.textContent = ev.speaker; badges.appendChild(s); }\n      const t = document.createElement("div"); t.className = "final-text";\n      t.textContent = ev.text;\n      const lat = document.createElement("div"); lat.className = "lat";\n      lat.textContent = ev.latency_ms != null ? Math.round(ev.latency_ms) + "ms" : "";\n      card.append(badges, t, lat);\n      feed.appendChild(card); lastCard = card;\n      if (ev.seq != null) cardsBySeq.set(ev.seq, card);\n      stick(feed);\n      finals++; langs.add(ev.lang);\n      if (ev.latency_ms != null) latSum += ev.latency_ms;\n      document.getElementById("n-finals").textContent = finals;\n      document.getElementById("mean-lat").textContent = Math.round(latSum / finals);\n      document.getElementById("langs-seen").textContent = [...langs].join(" ");\n    } else if (ev.type === "translation") {\n      const host = ev.seq != null && cardsBySeq.has(ev.seq) ? cardsBySeq.get(ev.seq) : lastCard;\n      if (!host) return;\n      const tr = document.createElement("div"); tr.className = "trans-line";\n      const b = document.createElement("b"); b.textContent = "→" + ev.lang;\n      tr.appendChild(b); tr.appendChild(document.createTextNode(ev.text));\n      host.appendChild(tr); stick(feed);\n    } else if (ev.type === "refine") {\n      const p = document.createElement("p"); p.className = "refine-p";\n      const meta = document.createElement("span"); meta.className = "meta";\n      const spk = ev.speaker ? ev.speaker + " · " : "";\n      if (spk) meta.appendChild(document.createTextNode(spk));\n      const langEl = document.createElement("i");\n      langEl.textContent = ev.lang || "?";\n      meta.appendChild(langEl);\n      p.appendChild(meta); p.appendChild(document.createTextNode(ev.text));\n      refined.appendChild(p); stick(refined);\n    }\n  };\n</script>\n</body>\n</html>\n'


class SubtitleServer:
    """Fan-out of subtitle events to any number of SSE clients."""

    def __init__(self, port: int = 8833):
        self.port = port
        self._clients: list[queue.Queue] = []
        self._refines: list[str] = []  # recent refine events, replayed to new clients
        self._lock = threading.Lock()
        self._httpd = None
        self._translate_cb = None  # injected by realtime_transcribe: cb(langs_spec)
        self._lang_cb = None       # injected: cb("" for auto | lang code)
        self._lang_getter = None   # injected: () -> {mode, model, resident, en_tier}

    def set_translate_callback(self, cb):
        """Register a runtime translation-switch handler, e.g. to hot-enable
        translation from the desktop subtitle window via POST /api/translate."""
        self._translate_cb = cb

    def set_lang_mode_callback(self, cb):
        """Register the runtime recognition-model handler used by the
        settings panel's POST /api/lang-mode ("" = back to auto LID)."""
        self._lang_cb = cb

    def set_lang_mode_getter(self, getter):
        """Register the state reader for GET /api/lang-mode so a panel that
        opens later (or a launcher started with --mode single) sees the
        engine's REAL mode, not what the UI last clicked."""
        self._lang_getter = getter

    @staticmethod
    def _put_bounded(q: queue.Queue, item) -> None:
        try:
            q.put_nowait(item)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(item)
            except queue.Full:
                pass

    def publish(self, event: dict):
        data = json.dumps(event, ensure_ascii=False)
        with self._lock:
            if event.get("type") == "refine":
                self._refines.append(data)
                del self._refines[:-200]
            for q in self._clients:
                self._put_bounded(q, data)

    def partial(self, text: str):
        self.publish({"type": "partial", "text": text})

    def final(self, text: str, lang: str = "", speaker: str = "",
              latency_ms: float | None = None, tier: str = "", seq: int | None = None):
        """Publish a finalized subtitle line. `seq` (monotonic utterance id)
        lets front-ends attach the async translation events to the correct line."""
        self.publish({"type": "final", "text": text, "lang": lang,
                      "speaker": speaker, "latency_ms": latency_ms,
                      "tier": tier, "seq": seq})

    def subscribe(self) -> queue.Queue:
        """Register a new consumer; past `refine` events are replayed first.

        Used by the /events SSE handler and by ws_ingest.py to mirror the
        same broadcast onto a WebSocket ingest client.
        """
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            for past in self._refines:
                self._put_bounded(q, past)
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def shutdown(self) -> None:
        """Stop the HTTP server and unblock any connected SSE handlers."""
        with self._lock:
            clients = list(self._clients)
            httpd = self._httpd
            self._httpd = None
        for q in clients:
            self._put_bounded(q, None)
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass

    def start(self):
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep the console clean for subtitles
                pass

            def do_GET(self):
                if self.path == "/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    q = server.subscribe()
                    try:
                        while True:
                            data = q.get()
                            if data is None:
                                break
                            self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                            self.wfile.flush()
                    except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                        pass
                    finally:
                        server.unsubscribe(q)
                elif self.path == "/dashboard":
                    body = DASHBOARD_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/transcript":
                    body = TRANSCRIPT_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/api/lang-mode":
                    # read back the engine's real recognition-language state
                    getter = server._lang_getter
                    payload: dict[str, object] = {"ok": getter is not None}
                    if getter is not None:
                        try:
                            payload.update(getter() or {})
                        except Exception as exc:
                            payload = {"ok": False, "err": str(exc)}
                    else:
                        payload["err"] = "no lang-mode getter registered"
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    body = OVERLAY_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_POST(self):
                """POST /api/translate  {langs: "en,zh,ko"} | {langs: ""}  --
                hot-switch translation from the desktop subtitle window
                without restarting the server. Falls back to a 404 for any
                other path so only our own endpoint is reachable."""
                if self.path == "/api/translate":
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b"{}"
                    langs = ""
                    try:
                        payload = json.loads(raw.decode("utf-8") or "{}")
                        langs = str(payload.get("langs", ""))
                    except Exception:
                        pass
                    cb = server._translate_cb
                    ok = False
                    err = ""
                    if cb is not None:
                        try:
                            cb(langs)
                            ok = True
                        except Exception as exc:
                            err = str(exc)
                    else:
                        err = "no translate callback registered"
                    body = json.dumps({"ok": ok, "langs": langs, "err": err},
                                      ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/api/lang-mode":
                    """POST /api/lang-mode  {mode:"auto"} |
                    {mode:"manual", model:"sv"}  -- hot-switch the recognition
                    model from the settings panel. Manual pins one ASR model
                    and releases the rest (see RoutedASR.set_forced_model);
                    auto restores LID + the default model set in the
                    background. A legacy "lang" key is accepted for old
                    panels and mapped to its model."""
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b"{}"
                    mode, spec = "auto", ""
                    try:
                        payload = json.loads(raw.decode("utf-8") or "{}")
                        mode = str(payload.get("mode", "auto")).strip().lower()
                        if mode == "manual":
                            spec = str(payload.get("model")
                                       or payload.get("lang") or "").strip().lower()
                    except Exception:
                        pass
                    cb = server._lang_cb
                    result: dict[str, object] = {"ok": False, "mode": mode,
                                                 "model": spec, "err": ""}
                    if mode not in ("auto", "manual"):
                        result["err"] = f"unknown mode {mode!r}"
                    elif mode == "manual" and not spec:
                        result["err"] = "manual mode requires a model code"
                    elif cb is None:
                        result["err"] = "no lang-mode callback registered"
                    else:
                        try:
                            result.update(cb(spec if mode == "manual" else "") or {})
                            result["ok"] = True
                        except Exception as exc:
                            result["err"] = str(exc)
                    body = json.dumps(result, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_error(404)

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self
