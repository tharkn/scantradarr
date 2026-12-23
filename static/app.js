const view = document.getElementById("view");
let langs = null;     // { default, languages: { code: { name, forms } } }
let leave = null;      // stops the current screen's timer
let dirty = () => false; // are there unsaved changes on this screen?

// ------------------------------------------------------------------ icons

const shapes = {
  library: "M4 4h4v16H4zM10 4h4v16h-4zM16.5 5.2l3.4-.9 3 15.4-3.4.8z",
  activity: "M3 12h4l3-8 4 16 3-8h4",
  glossary: "M12 6c-2-1.6-5-2-9-2v14c4 0 7 .4 9 2 2-1.6 5-2 9-2V4c-4 0-7 .4-9 2zM12 6v14",
  back: "M15 5l-7 7 7 7", next: "M9 5l7 7-7 7", close: "M6 6l12 12M18 6L6 18",
  download: "M12 4v11M7 11l5 5 5-5M4 20h16", redo: "M20 12a8 8 0 1 1-2.5-5.8M20 3v5h-5",
  edit: "M4 20l1-4L16 5l3 3L8 19zM14 7l3 3", translate: "M3 6h10M8 3v3M5 6c1 4 4 7 7 8M11 6c-1 4-4 7-8 8M12 21l4.5-11L21 21M13.6 17h5.8",
  settings: "M4 7h9M19 7h1M4 17h1M11 17h9M16 4.500a2.500 2.500 0 1 0 0 5a2.500 2.500 0 1 0 0-5M8 14.500a2.500 2.500 0 1 0 0 5a2.500 2.500 0 1 0 0-5",
  folder: "M3 6h6l2 2.500h10V19H3z",
  draw: "M20 4l-9 9M13 7l4 4M8 13c-2 0-3 1.600-3 3.500 0 1.500-1 2.500-2 3 4 1 8 0 8-3.500 0-1.700-1.300-3-3-3z",
  zoom: "M10.500 4a6.500 6.500 0 1 0 0 13a6.500 6.500 0 1 0 0-13M15.500 15.500l5 5M10.500 7.500v6M7.500 10.500h6",
  log: "M5 6h14M5 12h14M5 18h9", check: "M12 3.500l9.500 16.500h-19zM12 10v4.500M12 17.300v.2",
};
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg"), path = document.createElementNS(svg.namespaceURI, "path");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("class", "icon"); svg.setAttribute("aria-hidden", "true");
  path.setAttribute("d", shapes[name]); svg.append(path);
  return svg;
}

// ---------------------------------------------------------------- helpers

function h(tag, props = {}, ...children) {
  const [name, ...classes] = tag.split(".");
  const node = document.createElement(name);
  if (classes.length) node.className = classes.join(" ");
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && typeof value !== "string") node[key] = value;
    else if (value !== null && value !== undefined && value !== false) node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

const notice = document.getElementById("notice");
let version = null, outdated = false, back = null; // back: resolves when the server answers again

/* While the app restarts, the proxy answers in its place, or nobody does. One loop waits for all requests. */
function away() {
  return back ??= (async () => {
    notice.replaceChildren("Scantradarr is not answering, it is probably restarting. This page reconnects by itself.");
    do await new Promise((done) => setTimeout(done, 1500));
    while (!await fetch("/healthz", { cache: "no-store" }).then((r) => r.ok, () => false));
    back = null;
    notice.replaceChildren();
  })();
}

/* This script is older than the server. Load the new one, unless that would lose something being written. */
function update() {
  outdated = true;
  if (!dirty() && !document.activeElement?.closest("input, textarea, select")) return location.reload();
  notice.replaceChildren("Scantradarr was updated. ", h("button.btn.small", { onclick: () => location.reload() }, "Reload this page"));
}

async function api(path, method = "GET", body) {
  const reply = await fetch(path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body && JSON.stringify(body) }).catch(() => null);
  if (!reply || [502, 503, 504].includes(reply.status) && !reply.headers.get("Content-Type")?.includes("json")) {
    const wait = away();
    if (method !== "GET") throw new Error("Scantradarr is not answering. Try again when it is back.");
    await wait;
    return api(path);
  }
  const now = reply.headers.get("X-Version");
  version ??= now;
  if (now && now !== version && !outdated) update();
  if (reply.status === 401) { location.href = "/login"; return new Promise(() => {}); }
  const data = await reply.json().catch(() => ({}));
  if (!reply.ok) throw new Error(typeof data.detail === "string" ? data.detail : `The server refused the request (${reply.status}).`);
  return data;
}

let toastTimer;
function toast(text, bad = false) {
  const box = document.getElementById("toast");
  box.textContent = text;
  box.className = bad ? "bad" : "";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (box.textContent = ""), bad ? 9000 : 4000);
}

const attempt = (action) => async (event) => {
  const button = event?.currentTarget;
  if (button instanceof HTMLButtonElement) button.disabled = true;
  try { await action(event); } catch (error) { toast(error.message, true); } finally { if (button instanceof HTMLButtonElement) button.disabled = false; }
};
const count = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
const q = encodeURIComponent;
const reviewLink = (path, page = 1, line = "") => `/review/${q(path)}/${page}${line && `/${q(line)}`}`;

function every(seconds, action) {
  let busy = false; // a request that waits for the server must not pile up
  const timer = setInterval(async () => {
    if (document.hidden || busy) return;
    busy = true;
    try { await action(); } catch {} finally { busy = false; }
  }, seconds * 1000);
  return () => clearInterval(timer);
}

const iconButton = (name, label, props) => h(props.href ? "a.btn.small" : "button.btn.small", { title: label, "aria-label": label, ...props }, icon(name));
const pill = (text, colour) => h(`span.pill.${colour}`, {}, text);
const size = (bytes) => bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : bytes >= 1e6 ? `${Math.round(bytes / 1e6)} MB` : `${Math.max(1, Math.round(bytes / 1e3))} kB`;
const seriesLink = (name) => `/series/${q(name)}`;
const coverOf = (name) => `/api/cover?series=${q(name)}`;
const empty = (name, title, ...hint) => h("div.empty", {}, icon(name), h("h2", {}, title), h("p", {}, ...hint));

/* Every screen is a toolbar with the title and tools, above the content. */
function screen(title, tools, ...content) {
  view.replaceChildren(h("div.toolbar", {}, h("h1", {}, title), ...tools), h("div.content", {}, ...content));
}

function cover(name) {
  const img = h("img", { src: coverOf(name), alt: "", loading: "lazy" });
  img.addEventListener("error", () => img.remove());
  return img;
}

function stateOf(file, queue) {
  const item = queue.items.find((i) => i.path === file.path);
  if (item?.state === "waiting" || item?.state === "running") return item.state;
  if (file.translated) return file.linked ? "linked" : "done";
  return item?.state === "failed" ? "failed" : "todo";
}
const pills = { waiting: ["In the queue", "gray"], running: ["Translating", "blue"], done: ["Translated", "green"], linked: ["Already translated", "green"], failed: ["Failed", "red"], todo: ["Not translated", "orange"] };

const languageName = (code) => langs.languages[code].name;
const supported = () => `Only ${Object.values(langs.languages).map((l) => l.name).join(", ")} is supported for now.`;
// the supported languages that are checked in Settings, and the one a series has already
const languageOptions = (chosen, wanted = langs.wanted) => Object.entries(langs.languages).filter(([code]) => code === chosen || wanted.includes(code)).map(([code, l]) => h("option", { value: code, selected: code === chosen }, l.name));

function showCount(queue) {
  const open = queue.items.filter((i) => i.state === "waiting" || i.state === "running").length;
  for (const badge of document.querySelectorAll(".queued")) badge.textContent = open || "";
}

const showChecks = (found) => { document.getElementById("to-check").textContent = found.count || ""; };
const linesAreFine = (path, lines) => api("/api/attention/fine", "POST", { path, lines });

// ---------------------------------------------------------------- library

async function libraryScreen() {
  let series, snapshot = "", filter = "", show = "all";
  const grid = h("div.posters"), total = h("span.dim");
  const search = h("input", { type: "search", placeholder: "Search library", "aria-label": "Search library", oninput: () => { filter = search.value.trim().toLowerCase(); draw(); } });
  const which = h("select", { "aria-label": "Show", onchange: () => { show = which.value; draw(); } },
    h("option", { value: "all" }, "All series"), h("option", { value: "todo" }, "Not finished"), h("option", { value: "done" }, "All translated"));

  function draw() {
    const shown = series.filter((s) => {
      const done = s.files.filter((f) => f.translated).length;
      return s.name.toLowerCase().includes(filter) && (show === "all" || (show === "done") === (done === s.files.length && done > 0));
    });
    total.textContent = shown.length === series.length ? "" : `${shown.length} of ${series.length}`;
    if (!series.length) return grid.replaceChildren(empty("library", "No CBZ files found", "Choose the folder that holds your series in ", h("a", { href: "/settings" }, "Settings"), "."));
    if (!shown.length) return grid.replaceChildren(empty("library", "No matches", "No series fits this search."));
    grid.replaceChildren(...shown.map((s) => {
      const done = s.files.filter((f) => f.translated).length, bar = h("i");
      bar.style.width = `${s.files.length ? done / s.files.length * 100 : 0}%`;
      bar.classList.toggle("full", done === s.files.length);
      return h("a.poster", { href: seriesLink(s.name) }, cover(s.name),
        h("span.poster-text", {}, h("strong", {}, s.name), h("small", {}, `${done} / ${s.files.length}`)), h("span.poster-bar", {}, bar));
    }));
  }

  async function load() {
    const [found, queue] = await Promise.all([api("/api/library"), api("/api/queue")]);
    showCount(queue);
    const now = JSON.stringify(found);
    if (now !== snapshot) { snapshot = now; series = found; draw(); }
  }
  await load();
  screen("Library", [total, which, search], grid);
  return every(10, load);
}

// ----------------------------------------------------------------- series

const backToLibrary = () => h("a.btn", { href: "/" }, icon("back"), "Library");

/* Cover, progress, language and the two tabs, shared by the files and the glossary of a series. */
function banner(name, tab) {
  const summary = h("p.dim"), progress = h("i");
  const language = h("select", { id: "language", onchange: attempt(async () => {
    if (dirty() && !confirm("Leave without saving your changes?")) { language.value = before; return; }
    await api("/api/series", "PUT", { series: name, language: language.value || null });
    dirty = () => false;
    toast("Language saved");
    await route(true);
  }) });
  let before = "";
  const automatic = h("input", { type: "checkbox", id: "automatic", onchange: attempt(async () => {
    const on = automatic.checked;
    try { await api("/api/series/automatic", "PUT", { series: name, automatic: on }); } catch (error) { automatic.checked = !on; throw error; }
    toast(on ? "This series is translated automatically" : "This series is only translated when you ask");
  }) }), schedule = h("a", { href: "/settings" });
  const link = (key, icons, text, to) => h("a", { href: to, "aria-current": key === tab && "page" }, icon(icons), text);
  return {
    node: h("div.head", {},
      h("div.banner", {}, h("div.backdrop", {}, cover(name)), h("div.cover", {}, cover(name)), h("div.about", {}, h("h2", {}, name), summary, h("div.meter", {}, progress),
        h("div.language", {}, h("label", { for: "language" }, "Translate into"), language, h("span", {}, supported())),
        h("div.language", {}, automatic, h("label", { for: "automatic" }, "Translate automatically"), schedule))),
      h("div.tabs", {}, link("files", "library", "Files", seriesLink(name)), link("glossary", "glossary", "Glossary", `${seriesLink(name)}/glossary`))),
    update({ files, language: code, own_language: own, automatic: on, scheduled }) {
      if (document.activeElement !== automatic) automatic.checked = on;
      schedule.textContent = scheduled ? "Schedule" : "The schedule is off";
      before = own ? code : "";
      if (document.activeElement !== language)
        language.replaceChildren(h("option", { value: "", selected: !own }, `Default (${languageName(langs.default)})`), ...languageOptions(own && code));
      const done = files.filter((f) => f.translated).length;
      summary.textContent = `${done} of ${count(files.length, "file")} in ${languageName(code)}, ${size(files.reduce((sum, f) => sum + f.size, 0))} in the library`;
      progress.style.width = `${files.length ? done / files.length * 100 : 0}%`;
      progress.classList.toggle("full", done === files.length);
    },
  };
}

async function seriesScreen(name) {
  const picked = new Set();
  let last = null, series, queue, snapshot = "";
  const body = h("div"), bar = h("div.selection", { hidden: true }), top = banner(name, "files"), rest = h("button.btn", { onclick: () => { series.files.filter((f) => ["todo", "failed"].includes(state(f))).forEach((f) => picked.add(f.path)); draw(); } });
  const state = (file) => stateOf(file, queue);
  const drawable = () => series.files.filter((f) => state(f) === "done"); // translated here, and not in the queue
  const redrawAll = h("button.btn", { onclick: (e) => redrawn(drawable())(e) }, icon("draw"), "Redraw all");

  const add = (files, redo = false, redraw = false) => attempt(async () => {
    queue = await api("/api/queue", "POST", { paths: files.map((f) => f.path), redo, redraw });
    files.forEach((f) => picked.delete(f.path));
    showCount(queue); draw();
    toast(`${count(files.length, "file")} added to the queue`);
  });
  const again = (files) => (event) => confirm(`Translate ${count(files.length, "file")} from scratch, even if already in ${languageName(series.language)}? This replaces your corrections and uses your Claude plan.`) && add(files, true)(event);

  const redrawn = (files) => (event) => confirm(`Draw the pages of ${files.length === 1 ? files[0].label : count(files.length, "file")} again? The translation and your corrections are kept, Claude is not used, and lines that don't fit are checked again. Glossary checks stay as they are.`) && add(files, false, true)(event);

  function pick(files, index, shift) {
    const on = !picked.has(files[index].path), from = shift && last !== null && last.group === files[0].volume ? last.index : index;
    for (const f of files.slice(Math.min(from, index), Math.max(from, index) + 1))
      if (!["waiting", "running"].includes(state(f))) on ? picked.add(f.path) : picked.delete(f.path);
    last = { group: files[0].volume, index };
    draw();
  }

  function table(title, files) {
    if (!files.length) return null;
    const free = files.filter((f) => !["waiting", "running"].includes(state(f)));
    const all = h("input", { type: "checkbox", "aria-label": `Select all ${title.toLowerCase()}`, checked: free.length > 0 && free.every((f) => picked.has(f.path)), onchange: () => { free.forEach((f) => all.checked ? picked.add(f.path) : picked.delete(f.path)); draw(); } });
    return h("section", {}, h("h2.group", {}, title, h("span.dim", {}, `${files.filter((f) => f.translated).length} / ${files.length}`)),
      h("table.files", {}, h("thead", {}, h("tr", {}, h("th.tick", {}, all), h("th", {}, "Title"), h("th.size", {}, "Size"), h("th.status", {}, "Status"), h("th.acts", {}))),
        h("tbody", {}, files.map((f, i) => {
          const now = state(f), busy = now === "waiting" || now === "running";
          return h(`tr${picked.has(f.path) ? ".picked" : ""}`, {},
            h("td.tick", {}, h("input", { type: "checkbox", "data-key": f.path, "aria-label": `Select ${f.label}`, checked: picked.has(f.path), disabled: busy, onclick: (e) => pick(files, i, e.shiftKey) })),
            h("td", {}, now === "done" ? h("a", { href: reviewLink(f.path) }, f.label) : f.label), h("td.size.dim", {}, size(f.size)), h("td.status", {}, pill(...pills[now])),
            h("td.acts", {}, h("div", {},
              now === "done" && [iconButton("edit", `Review ${f.label}`, { href: reviewLink(f.path) }), iconButton("draw", `Redraw ${f.label}`, { onclick: redrawn([f]) }), iconButton("download", `Download ${f.label}`, { href: `/api/download?path=${q(f.path)}` })],
              now === "linked" && iconButton("download", `Download ${f.label}`, { href: `/api/download?path=${q(f.path)}` }),
              (now === "todo" || now === "failed") && iconButton("translate", `Translate ${f.label}`, { onclick: add([f]) }))));
        }))));
  }

  function draw() {
    const focus = document.activeElement?.dataset?.key;
    const { files, orphans } = series, left = files.filter((f) => ["todo", "failed"].includes(state(f))).length;
    top.update(series);
    rest.hidden = !left;
    rest.textContent = `Select ${left} not translated`;
    redrawAll.hidden = !drawable().length;
    body.replaceChildren(...[table("Volumes", files.filter((f) => f.volume)), table("Chapters", files.filter((f) => !f.volume)),
      orphans.length > 0 && h("section", {}, h("h2.group", {}, "English version gone"),
        h("p.dim", {}, "These were usually merged into a volume. Their translation is reused when you translate that volume."),
        h("table.files", {}, h("tbody", {}, orphans.map((f) => h("tr", {}, h("td", {}, f.label), h("td.acts", {}, h("div", {}, h("button.btn.small", { onclick: attempt(async () => {
          if (!confirm(`Delete the translated version of ${f.label}? Its translation stays saved for reuse.`)) return;
          await api(`/api/translated?path=${q(f.path)}`, "DELETE"); await load(); toast("Deleted");
        }) }, "Delete translated file"))))))))].filter(Boolean));
    if (focus) body.querySelector(`[data-key="${CSS.escape(focus)}"]`)?.focus();
    const chosen = files.filter((f) => picked.has(f.path)), todo = chosen.filter((f) => ["todo", "failed"].includes(state(f))), redo = chosen.filter((f) => ["done", "linked"].includes(state(f))), drawn = redo.filter((f) => !f.linked);
    bar.hidden = !chosen.length;
    bar.replaceChildren(...[h("p", {}, `${count(chosen.length, "file")} selected (${size(chosen.reduce((sum, f) => sum + f.size, 0))})`),
      h("button.btn", { onclick: () => { picked.clear(); draw(); } }, "Clear selection"),
      drawn.length > 0 && h("button.btn", { onclick: redrawn(drawn) }, icon("draw"), `Redraw ${count(drawn.length, "file")}`),
      redo.length > 0 && h("button.btn", { onclick: again(redo) }, icon("redo"), redo.some((f) => f.linked) ? `Translate ${redo.length} anyway` : `Translate ${redo.length} again`),
      todo.length > 0 && h("button.btn.primary", { onclick: add(todo) }, icon("translate"), `Translate ${count(todo.length, "file")}`)].filter(Boolean));
  }

  async function load() {
    const [found, now] = await Promise.all([api("/api/library"), api("/api/queue")]);
    const mine = found.find((s) => s.name === name);
    if (!mine) throw new Error("This series is not in the library any more.");
    showCount(now);
    const key = JSON.stringify([mine, now.items.map((i) => [i.path, i.state])]);
    if (key !== snapshot) { snapshot = key; series = mine; queue = now; draw(); }
  }
  await load();
  screen("", [backToLibrary(), h("span.gap"), redrawAll, rest], top.node,
    body, bar);
  return every(5, load);
}

// --------------------------------------------------------------- activity

const stages = { download: ["Downloading a model", "MB"], read: ["Reading", "page"], translate: ["Translating", "part"], letter: ["Lettering", "page"] };

async function activityScreen(tab) {
  const history = tab === "history", body = h("div"), open = new Set();
  let snapshot = "";
  const act = (path, method, done) => attempt(async () => { draw(await api(path, method)); if (done) toast(done); });

  function bar(i) {
    if (i.state !== "running") return null;
    const [verb, unit] = stages[i.stage] ?? stages.read, fill = h("i");
    fill.style.width = `${i.total ? i.done / i.total * 100 : 0}%`;
    return h("div.progress", {}, fill, h("span", {}, i.total ? `${verb}, ${unit} ${i.done} of ${i.total}` : verb));
  }

  function rows(i) {
    const label = `${i.series} ${i.label}`, shown = open.has(i.id);
    const row = h("tr", {},
      h("td", {}, i.state === "done" && !i.linked ? h("a", { href: reviewLink(i.path) }, label) : label, i.message && h("div.problem", {}, i.message)),
      h("td.status", {}, pill(...(i.redraw && i.state === "running" ? ["Redrawing", "blue"] : i.redraw && i.state === "done" ? ["Redrawn", "green"]
        : i.pages && i.state === "running" ? ["Reading again", "blue"] : i.pages && i.state === "done" ? ["Read again", "green"] : pills[i.linked ? "linked" : i.state]))),
      history ? h("td.when.dim", {}, i.finished ? new Date(i.finished * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "") : h("td.bar", {}, bar(i)),
      h("td.acts", {}, h("div", {},
        i.state === "done" && !i.linked && iconButton("edit", `Review ${label}`, { href: reviewLink(i.path) }),
        i.state === "failed" && iconButton("redo", `Try ${label} again`, { onclick: attempt(async () => { draw(await api("/api/queue", "POST", { paths: [i.path], redraw: !!i.redraw, pages: i.pages })); toast("Added to the queue"); }) }),
        i.log.length > 0 && iconButton("log", `Log of ${label}`, { "aria-expanded": String(shown), onclick: () => { shown ? open.delete(i.id) : open.add(i.id); snapshot = ""; load().catch(() => {}); } }),
        (i.state === "waiting" || i.state === "running") && iconButton("close", `${i.state === "running" ? "Stop" : "Remove"} ${label}`, { onclick: (e) => (i.state === "waiting" || confirm("Stop this translation? Finished parts are kept.")) && act(`/api/queue/${i.id}`, "DELETE", i.state === "running" ? "Stopped" : "Removed")(e) }))));
    return shown ? [row, h("tr.log", {}, h("td", { colSpan: 4 }, h("pre", {}, i.log.join("\n"))))] : [row];
  }

  function draw(queue) {
    showCount(queue);
    const now = JSON.stringify(queue);
    if (now === snapshot) return;
    snapshot = now;
    const focus = document.activeElement?.closest?.("table") ? document.activeElement.getAttribute("aria-label") : null;
    const items = queue.items.filter((i) => history === ["done", "failed"].includes(i.state));
    history ? items.sort((a, b) => b.finished - a.finished) : items.sort((a, b) => (b.state === "running") - (a.state === "running"));
    const until = queue.paused?.until && new Date(queue.paused.until * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const auto = queue.automatic;
    body.replaceChildren(...[
      !history && auto.enabled && h("p.dim.plan", {}, auto.now ? `Automatic translation is on until ${auto.until}: ${auto.done} of ${count(auto.files, "file")} done. ` : `Automatic translation starts at ${auto.from}, for up to ${count(auto.files, "file")}. `, h("a", { href: "/settings" }, "Change the schedule")),
      queue.paused && h("div.notice", {}, h("p", {}, h("strong", {}, "The queue is paused. "), queue.paused.message, until ? ` It tries again at ${until}.` : " Fix this, then resume."), h("button.btn", { onclick: act("/api/queue/resume", "POST") }, "Resume now")),
      items.length ? h("table.files", {}, h("thead", {}, h("tr", {}, h("th", {}, "Title"), h("th.status", {}, "Status"), h(history ? "th.when" : "th.bar", {}, history ? "Finished" : "Progress"), h("th.acts", {}))), h("tbody", {}, items.flatMap(rows)))
        : history ? empty("activity", "No history yet", "Finished translations show up here.") : empty("activity", "The queue is empty", "Pick volumes or chapters in the ", h("a", { href: "/" }, "library"), "."),
    ].filter(Boolean));
    if (focus) body.querySelector(`[aria-label="${CSS.escape(focus)}"]`)?.focus();
  }

  const load = async () => draw(await api("/api/queue"));
  await load();
  screen(history ? "History" : "Queue", [], body);
  return every(2, load);
}

// --------------------------------------------------------------- to check

async function checkScreen() {
  const body = h("div.checks"), kind = h("select", { "aria-label": "Show", onchange: () => draw() },
    h("option", { value: "" }, "Everything"), h("option", { value: "fit" }, "Too long for its space"), h("option", { value: "missing" }, "Not translated"), h("option", { value: "glossary" }, "Differs from the glossary"));
  let data, snapshot = "";

  const fine = (file, lines) => attempt(async () => {
    const buttons = [...body.querySelectorAll(".fine")], at = buttons.indexOf(document.activeElement);
    await linesAreFine(file.path, lines.map((l) => l.id));
    await load();
    if (at >= 0) [...body.querySelectorAll(".fine")].slice(0, at + 1).pop()?.focus();
  });

  function line(file, l) {
    const link = reviewLink(file.path, l.page, l.id), picture = h("img", { src: `/api/crop?path=${q(file.path)}&line=${q(l.id)}&v=${file.version}`, alt: "", loading: "lazy" });
    picture.addEventListener("error", () => picture.remove());
    return h("li", {}, h("a.crop", { href: link, "aria-label": `Review page ${l.page}: ${l.text || l.en}` }, picture),
      h("div.said", {}, l.problems.map((p) => h("p.warning", {}, p.message)), h("p", { lang: file.language }, l.text || l.en), l.text && h("p.dim", {}, l.en), h("p.dim", {}, `Page ${l.page}`)),
      h("div.choices", {}, h("a.btn.small", { href: link }, icon("edit"), "Correct"), h("button.btn.small.fine", { onclick: fine(file, [l]) }, "It's fine")));
  }

  function draw() {
    const files = data.files.map((f) => ({ ...f, lines: f.lines.filter((l) => !kind.value || l.problems.some((p) => p.kind === kind.value)) })).filter((f) => f.lines.length);
    body.replaceChildren(...[
      !kind.value && data.stopped && h("div.notice", {}, h("p", {}, h("strong", {}, "The queue is stopped. "), data.stopped), h("a.btn", { href: "/activity" }, "Open the queue")),
      !kind.value && data.failed.length > 0 && h("section", {}, h("h2.group", {}, "Failed"), h("table.files", {}, h("tbody", {}, data.failed.map((i) => h("tr", {},
        h("td", {}, `${i.series} ${i.label}`, h("div.problem", {}, i.message)),
        h("td.decide", {}, h("div", {}, h("button.btn.small", { onclick: attempt(async () => { showCount(await api("/api/queue", "POST", { paths: [i.path], redraw: !!i.redraw, pages: i.pages })); await load(); toast("Added to the queue"); }) }, "Try again"),
          h("button.btn.small", { onclick: attempt(async () => { await api(`/api/queue/${i.id}/seen`, "POST"); await load(); }) }, "Dismiss")))))))),
      ...files.map((f) => h("section", {}, h("h2.group", {}, h("a", { href: seriesLink(f.series) }, f.series), ` ${f.label}`, h("span.dim", {}, count(f.lines.length, "line")),
        f.lines.length > 1 && h("button.btn.small", { onclick: (event) => confirm(`Accept ${count(f.lines.length, "line")} of ${f.series} ${f.label} as they are?`) && fine(f, f.lines)(event) }, "All fine")),
        h("ul.flagged", {}, f.lines.map((l) => line(f, l))))),
      !files.length && (kind.value || !data.count) && empty("check", kind.value ? "None of these" : "Nothing to check", "Lines that don't fit, differ from the glossary or were left out, and files that failed, show up here."),
    ].filter(Boolean));
  }

  async function load() {
    data = await api("/api/attention");
    showChecks(data);
    const now = JSON.stringify(data);
    if (now !== snapshot) { snapshot = now; draw(); }
  }
  await load();
  screen("To check", [kind], body);
  return every(15, load);
}

// --------------------------------------------------------------- glossary

/* name is a series, or null for the glossary that every series also follows. */
async function glossaryScreen(name) {
  const shared = name === null, url = shared ? `/api/glossary/shared?language=${langs.default}` : `/api/glossary?series=${q(name)}`;
  let top = null;
  if (!shared) {
    const library = await api("/api/library"), series = library.find((s) => s.name === name);
    if (!series) throw new Error("This series is not in the library any more.");
    top = banner(name, "glossary");
    top.update(series);
  }
  let data = await api(url), filter = "";
  const language = languageName(data.language), forms = langs.languages[data.language].forms;
  const terms = h("tbody"), pairs = h("tbody"), total = h("h2");
  const change = async (body, message) => { data = await api(url, "PATCH", body); draw(); toast(message); };
  const inherited = () => { // read only: what this series also follows
    const { terms: all, address: pairs, notes: advice } = data.shared, mine = new Set(Object.keys(data.terms).map((t) => t.toLowerCase()));
    if (!Object.keys(all).length && !Object.keys(pairs).length && !advice.length) return null;
    return h("details.shared", {}, h("summary", {}, `Also followed: ${count(Object.keys(all).length, "term")}, ${count(advice.length, "style note")} from the glossary of all series`),
      h("p.hint", {}, "A term or pair of the same name here replaces it. Edit them in ", h("a", { href: "/settings/glossary" }, "the glossary of all series"), "."),
      advice.map((n) => h("p.note", {}, n)),
      h("table.files", {}, h("tbody", {}, Object.entries(all).map(([en, fr]) => h("tr", { class: mine.has(en.toLowerCase()) ? "replaced" : "" }, h("td", {}, en), h("td", {}, fr))))),
      Object.keys(pairs).length > 0 && h("table.files", {}, h("tbody", {}, Object.entries(pairs).map(([pair, form]) => h("tr", {}, h("td", {}, pair.replace(" -> ", " to ")), h("td", {}, form))))));
  };

  function draw() {
    total.textContent = count(Object.keys(data.terms).length, "term");
    const match = (text) => text.toLowerCase().includes(filter);
    terms.replaceChildren(...Object.entries(data.terms).filter(([en, fr]) => match(en) || match(fr)).map(([en, fr]) => {
      const field = h("input", { "aria-label": `${language} for ${en}`, lang: data.language, onchange: attempt(async () => {
        if (field.value.trim()) await change({ terms: { [en]: field.value } }, "Saved"); else field.value = fr;
      }) });
      field.value = fr;
      return h("tr", {}, h("td", {}, en), h("td", {}, field), h("td.acts", {}, h("div", {}, iconButton("close", `Delete ${en}`, { onclick: attempt(() => change({ terms: { [en]: null } }, `Deleted ${en}`)) }))));
    }));
    pairs.replaceChildren(...Object.entries(data.address).map(([pair, form]) => {
      const field = h("select", { "aria-label": pair, onchange: attempt(() => change({ address: { [pair]: field.value } }, "Saved")) }, forms.map((f) => h("option", { value: f, selected: f === form }, f)));
      return h("tr", {}, h("td", {}, pair.replace(" -> ", " to ")), h("td", {}, field), h("td.acts", {}, h("div", {}, iconButton("close", `Delete ${pair}`, { onclick: attempt(() => change({ address: { [pair]: null } }, "Deleted")) }))));
    }));
  }

  const en = h("input", { placeholder: "English", "aria-label": "New English term" }), fr = h("input", { placeholder: language, "aria-label": `New ${language} term` });
  const from = h("input", { placeholder: "Who speaks", "aria-label": "Who speaks" }), to = h("input", { placeholder: "To whom", "aria-label": "To whom" });
  const form = h("select", { "aria-label": forms.join(" or ") }, forms.map((f) => h("option", {}, f)));
  const notes = h("textarea", { rows: 6, "aria-label": "Style notes" });
  notes.value = data.notes.join("\n\n");
  const search = h("input", { type: "search", placeholder: "Find a term", "aria-label": "Find a term", oninput: () => { filter = search.value.toLowerCase(); draw(); } });

  screen(shared ? "Settings" : "", [shared ? h("span.gap") : backToLibrary(), ...(shared ? [] : [h("span.gap")]), search], shared ? settingsTabs("glossary") : top.node, h("div.narrow", {},
    h("p.hint", {}, shared ? `This glossary is followed by every series translated into ${language}, together with the glossary of each series. Names and terms that belong to one series go in its own glossary. Changing it doesn't touch files that are already translated: correct those in Review.`
      : `This glossary is for ${name} in ${language}. Every new translation follows it, and adds the names and terms it meets. Changing it doesn't touch files that are already translated: correct those in Review.`),
    !shared && inherited(),
    h("div.book", {},
      h("section", {}, h("h2", {}, "Style notes"), h("p.hint", {}, "Instructions for the translator, separated by an empty line."),
        notes, h("div.tools", {}, h("button.btn", { onclick: attempt(() => change({ notes: notes.value.split(/\n\s*\n/) }, "Notes saved")) }, "Save notes"))),
      h("section", {}, total,
        h("form.tools", { onsubmit: (e) => { e.preventDefault(); attempt(async () => {
          if (!en.value.trim() || !fr.value.trim()) throw new Error(`Fill in the English and the ${language}.`);
          await change({ terms: { [en.value]: fr.value } }, `Added ${en.value}`); en.value = fr.value = ""; en.focus();
        })(); } }, en, fr, h("button.btn", {}, "Add term")),
        h("table.files", {}, h("thead", {}, h("tr", {}, h("th", {}, "English"), h("th", {}, language), h("th.acts", {}))), terms)),
      h("section", {}, h("h2", {}, `${forms.join(" or ").replace(/^./, (c) => c.toUpperCase())}`),
        h("form.tools", { onsubmit: (e) => { e.preventDefault(); attempt(async () => {
          if (!from.value.trim() || !to.value.trim()) throw new Error("Fill in who speaks and to whom.");
          await change({ address: { [`${from.value.trim()} -> ${to.value.trim()}`]: form.value } }, "Added"); from.value = to.value = "";
        })(); } }, from, to, form, h("button.btn", {}, "Add pair")),
        h("table.files", {}, h("thead", {}, h("tr", {}, h("th", {}, "Who to whom"), h("th", {}, "Form"), h("th.acts", {}))), pairs)))));
  dirty = () => notes.value !== data.notes.join("\n\n");
  draw();
}

// ----------------------------------------------------------------- review

async function reviewScreen(path, number, asked) {
  let data = await api(`/api/review?path=${q(path)}`), edits = {}, on = null;
  const at = Math.min(Math.max(1, number), data.pages.length) - 1, page = data.pages[at];
  const image = (side) => `/api/page?path=${q(path)}&name=${q(page.name)}&side=${side}&v=${data.version}`;
  const go = (n) => { navigate(reviewLink(path, n)); };
  dirty = () => Object.keys(edits).length > 0;

  const sheets = { original: h("div.sheet.original"), translated: h("div.sheet") }, list = h("div.lines");
  const save = h("button.btn.primary", { disabled: true, onclick: attempt(async () => {
    sheets.translated.classList.add("busy");
    save.textContent = "Redrawing the page";
    try {
      data = await api("/api/review", "PUT", { path, page: page.name, lines: edits });
      page.lines = data.pages[at].lines;
      edits = {};
      draw();
      toast("Page redrawn");
      api("/api/attention").then(showChecks, () => {});
    } finally { sheets.translated.classList.remove("busy"); save.textContent = "Save and redraw page"; setTimeout(() => (save.disabled = !dirty())); }
  }) }, "Save and redraw page");
  const readAgain = h("button.btn", { onclick: attempt(async () => {
    if (dirty()) throw new Error("Save your changes first.");
    if (!confirm("Read this page again? Text found where it was keeps its translation and your corrections. The rest is translated again, which uses your Claude plan. The page is redrawn when it is done.")) return;
    showCount(await api("/api/review/read-again", "POST", { path, page: page.name }));
    toast("Added to the queue");
  }) }, icon("redo"), "Read page again");

  function choose(id, from) {
    on = id;
    for (const node of view.querySelectorAll("[data-line]")) node.classList.toggle("on", node.dataset.line === id);
    if (from !== "list") {
      const row = list.querySelector(`.line[data-line="${CSS.escape(id)}"]`);
      row.scrollIntoView({ block: "nearest" });
      const text = row.querySelector("textarea");
      text.focus({ preventScroll: true });
      text.dataset.untouched = ""; // the arrows still turn the pages, until you click or type in it
    }
  }

  /* Any line can be asked again, with a note; open already where it differs from the glossary. The answer only fills the field. */
  function again(line, field, changed) {
    const note = h("input", { "aria-label": "Note for Claude", placeholder: "Note for Claude (optional)", maxlength: "500", onkeydown: (event) => { if (event.key === "Enter") button.click(); } });
    const result = h("p.hint", { role: "status" }, "Uses your Claude plan.");
    const button = h("button.btn.small", { onclick: attempt(async () => {
      button.textContent = "Asking";
      try {
        const answer = await api("/api/review/retranslate", "POST", { path, line: line.id, note: note.value });
        field().value = answer.text;
        delete field().dataset.untouched;
        field().closest(".line").querySelector("[id^=skip-]").checked = false;
        changed();
        result.textContent = `${answer.warning ? `${answer.warning}. ` : ""}New translation filled in above. Save to use it.`;
      } finally { button.textContent = "Ask Claude"; }
    }) }, "Ask Claude");
    return h("details.retry", { open: line.glossary }, h("summary", {}, "Translate again"), h("div.under", {}, note, button), result);
  }

  function draw() {
    for (const [side, sheet] of Object.entries(sheets)) {
      const img = h("img", { src: image(side), alt: `${side === "original" ? "Original" : languageName(data.language)} page ${at + 1}` });
      img.addEventListener("load", () => sheet.append(...page.lines.map((line) => {
        const [x1, y1, x2, y2] = line.box, spot = h("button.spot", { "data-line": line.id, "aria-label": line.en, onclick: () => choose(line.id) });
        Object.assign(spot.style, { left: `${x1 / img.naturalWidth * 100}%`, top: `${y1 / img.naturalHeight * 100}%`, width: `${(x2 - x1) / img.naturalWidth * 100}%`, height: `${(y2 - y1) / img.naturalHeight * 100}%` });
        spot.classList.toggle("on", line.id === on);
        return spot;
      })));
      sheet.replaceChildren(img);
    }
    list.replaceChildren(...page.lines.map((line) => {
      const text = h("textarea", { id: `text-${line.id}`, rows: 1, lang: data.language }), keep = h("input", { type: "checkbox", id: `skip-${line.id}` });
      const small = h("input", { type: "checkbox", id: `small-${line.id}` });
      const turn = h("select", { id: `turn-${line.id}` }, [[0, "Horizontal"], [90, "Vertical, reads upwards"], [-90, "Vertical, reads downwards"], [1, "Letters one under the other"]].map(([value, name]) => h("option", { value: String(value) }, name)));
      const align = h("select", { id: `align-${line.id}` }, [["", "As in the original"], ["center", "Centred"], ["left", "Left"], ["justify", "Justified"]].map(([value, name]) => h("option", { value }, name)));
      text.value = line.text; keep.checked = line.skip; small.checked = line.small; turn.value = String(line.turn); align.value = line.align;
      const row = h("div.line", { "data-line": line.id, onfocusin: () => on !== line.id && choose(line.id, "list") },
        h("label", { for: text.id }, line.en), text,
        h("div.under", {}, keep, h("label", { for: keep.id }, "Leave in English")),
        h("div.under", {}, small, h("label", { for: small.id }, "Smaller lettering")),
        h("div.under", {}, h("label", { for: turn.id }, "Text direction"), turn),
        h("div.under", {}, h("label", { for: align.id }, "Alignment"), align),
        line.warning && h("p.warning", {}, line.warning, h("button.btn.small", { onclick: attempt(async () => {
          await linesAreFine(path, [line.id]);
          line.warning = null;
          row.querySelector(".warning").remove();
          text.focus();
          showChecks(await api("/api/attention"));
        }) }, "It's fine")),
        again(line, () => text, () => changed()));
      const changed = () => {
        row.classList.toggle("skip", keep.checked);
        if (text.value.trim() === line.text && keep.checked === line.skip && small.checked === line.small && Number(turn.value) === line.turn && align.value === line.align) delete edits[line.id];
        else edits[line.id] = { text: text.value, skip: keep.checked, small: small.checked, turn: Number(turn.value), align: align.value };
        save.disabled = !dirty();
      };
      for (const kind of ["pointerdown", "input", "blur"]) text.addEventListener(kind, () => delete text.dataset.untouched);
      text.addEventListener("input", () => { if (line.skip && text.value.trim()) keep.checked = false; changed(); });
      keep.addEventListener("change", changed);
      small.addEventListener("change", changed);
      turn.addEventListener("change", changed);
      align.addEventListener("change", changed);
      row.classList.toggle("skip", line.skip);
      row.classList.toggle("on", line.id === on);
      return row;
    }), ...(page.lines.length ? [] : [h("p.line", {}, "No English text was found on this page.")]), h("div.save", {}, page.lines.length > 0 && save, readAgain));
  }

  /* A lens follows the mouse over a page and shows the same spot, magnified, on both pages. */
  const zoom = h("button.btn", { "aria-pressed": String(localStorage.getItem("zoom") !== "off"), title: "Magnify under the mouse",
    onclick: () => { const now = zoom.getAttribute("aria-pressed") !== "true"; zoom.setAttribute("aria-pressed", String(now)); localStorage.setItem("zoom", now ? "on" : "off"); hideLenses(); } }, icon("zoom"), "Zoom");
  const lenses = { original: h("div.lens", { hidden: true }), translated: h("div.lens", { hidden: true }) };
  const hideLenses = () => Object.values(lenses).forEach((lens) => { lens.hidden = true; });
  function magnify(event, from) {
    if (zoom.getAttribute("aria-pressed") !== "true" || event.pointerType !== "mouse") return hideLenses();
    const base = sheets[from].getBoundingClientRect(), x = (event.clientX - base.left) / base.width, y = (event.clientY - base.top) / base.height;
    for (const [side, lens] of Object.entries(lenses)) {
      const box = sheets[side].getBoundingClientRect(), img = sheets[side].querySelector("img");
      lens.hidden = !img?.naturalWidth || !box.width;
      if (lens.hidden) continue;
      const scale = Math.min(2.2, Math.max(1.4, 0.7 * img.naturalWidth / box.width)), width = 220, height = 320;
      Object.assign(lens.style, { left: `${box.left + x * box.width - width / 2}px`, top: `${box.top + y * box.height - height / 2}px`, width: `${width}px`, height: `${height}px`,
        backgroundImage: `url("${img.currentSrc}")`, backgroundSize: `${box.width * scale}px ${box.height * scale}px`,
        backgroundPosition: `${width / 2 - x * box.width * scale}px ${height / 2 - y * box.height * scale}px` });
    }
  }
  for (const side of Object.keys(sheets)) { sheets[side].addEventListener("pointermove", (event) => magnify(event, side)); sheets[side].addEventListener("pointerleave", hideLenses); }

  const jump = h("select", { "aria-label": "Page", onchange: () => go(Number(jump.value)) }, data.pages.map((p, i) => h("option", { value: String(i + 1), selected: i === at }, `Page ${i + 1} of ${data.pages.length}`)));
  screen(`${data.series} ${data.label}`, [
    h("a.btn", { href: seriesLink(data.series) }, icon("back"), "Series"), h("a.btn", { href: `${seriesLink(data.series)}/glossary` }, icon("glossary"), "Glossary"),
    h("a.btn", { href: `/api/download?path=${q(path)}` }, icon("download"), "Download"), zoom,
    h("div.pager", {}, iconButton("back", "Previous page", { disabled: at === 0, onclick: () => go(at) }), jump, iconButton("next", "Next page", { disabled: at === data.pages.length - 1, onclick: () => go(at + 2) }))],
    h("div.desk", {}, sheets.original, sheets.translated, list, lenses.original, lenses.translated));
  draw();
  if (page.lines.some((line) => line.id === asked)) choose(asked);
}

// --------------------------------------------------------------- settings

/* A window to walk through the folders the app can see. Resolves to a path, or null. */
function chooseFolder(title, start) {
  return new Promise((resolve) => {
    let here = start;
    const path = h("p.where"), list = h("div.folders"), use = h("button.btn.primary", { onclick: () => finish(here) }, "Use this folder");
    const box = h("dialog", { "aria-label": title, oncancel: (e) => { e.preventDefault(); finish(null); } },
      h("h2", {}, title), path, list, h("div.ends", {}, h("button.btn", { onclick: () => finish(null) }, "Cancel"), use));
    const finish = (value) => { box.close(); box.remove(); resolve(value); };
    const row = (name, label, to) => h("button.folder", { onclick: attempt(() => go(to)) }, icon(name), label);
    async function go(to) {
      const found = await api(`/api/folders?path=${q(to)}`);
      here = found.path;
      path.textContent = here;
      list.replaceChildren(...[found.parent && row("back", "Up one folder", found.parent),
        ...found.folders.map((name) => row("folder", name, `${here === "/" ? "" : here}/${name}`)),
        !found.folders.length && h("p.dim", {}, "No folders in here.")].filter(Boolean));
      list.scrollTop = 0;
    }
    view.append(box);
    box.showModal();
    go(start).catch((error) => { toast(error.message, true); finish(null); });
  });
}

/* Its own form: switching database tests the connection and may copy everything. */
function automaticForm(saved, library) {
  const input = (key, props) => h("input", { id: `auto-${key}`, required: true, oninput: () => update(), ...props });
  const on = h("select", { id: "auto-enabled", onchange: () => update() }, h("option", { value: "" }, "Off"), h("option", { value: "on" }, "Every day"));
  const from = input("from", { type: "time" }), until = input("until", { type: "time" }), files = input("files", { type: "number", min: "1", max: "1000" });
  const series = h("select", { id: "auto-series", onchange: () => update() }, h("option", { value: "chosen" }, "Only the series you turn on"), h("option", { value: "all" }, "All series except those you turn off"));
  const todo = h("p.hint"), save = h("button.btn.primary", { type: "submit" }, "Save schedule");
  const values = () => ({ enabled: on.value === "on", from: from.value, until: until.value, files: Number(files.value), series: series.value });
  const changed = () => Object.entries(values()).some(([key, value]) => value !== saved.automatic[key]);
  const row = (field, label, hint) => h("div.setting", {}, h("label", { for: field.id }, label), h("div.tools", {}, field), hint && h("p.hint", {}, hint));
  const details = h("div", {}, h("div.pair", {}, row(from, "Start at"), row(until, "Start no new file after")),
    row(files, "Files a day, at most", "Every file uses your Claude plan. Files already in the right language are linked, and don't count."),
    row(series, "Series", "You turn a series on or off on its page."), todo);
  function update() {
    details.hidden = on.value !== "on";
    for (const field of [from, until, files]) field.disabled = details.hidden;
    const mine = library.filter((s) => s.own_automatic ?? series.value === "all"), left = mine.reduce((sum, s) => sum + s.files.filter((f) => !f.translated).length, 0);
    todo.textContent = mine.length ? `With these settings: ${mine.length} series, ${count(left, "file")} not translated yet.` : "No series is turned on yet, so nothing will be translated.";
    save.disabled = !changed();
  }
  function fill() {
    const { enabled, ...rest } = saved.automatic;
    on.value = enabled ? "on" : "";
    from.value = rest.from; until.value = rest.until; files.value = rest.files; series.value = rest.series;
    update();
  }
  const card = h("form.narrow.schedule", { onsubmit: (event) => { event.preventDefault(); attempt(async () => {
    saved = await api("/api/automatic", "PUT", on.value === "on" ? values() : { ...saved.automatic, enabled: false });
    fill(); toast(saved.automatic.enabled ? "Schedule saved" : "The schedule is off");
  })(); } }, h("section.card", {}, h("h2", {}, "Automatic translation"), row(on, "Translate what is missing"), details, save));
  fill();
  return { card, changed };
}

function databaseForm(saved) {
  const kind = h("select", { id: "db-kind", onchange: () => update() }, h("option", { value: "sqlite" }, "SQLite"), h("option", { value: "postgres" }, "PostgreSQL"));
  const now = h("p.hint"), save = h("button.btn.primary", { type: "submit" }, "Save database"), inputs = {};
  const field = (key, label, props = {}) => {
    inputs[key] = h("input", { id: `db-${key}`, type: "text", spellcheck: "false", autocomplete: "off", oninput: () => update(), ...props });
    return h("div.setting", {}, h("label", { for: `db-${key}` }, label), h("div.tools", {}, inputs[key]));
  };
  const server = h("div.pair", {}, field("host", "Host", { placeholder: "postgres.example.com" }), field("port", "Port", { inputmode: "numeric" }),
    field("database", "Database name"), field("user", "User"), field("password", "Password", { type: "password", autocomplete: "new-password" }));
  const password = h("p.hint");
  const help = h("p.hint", {}, "Create the empty database and its user on the server first. The app makes its tables, and copies what SQLite holds the first time.");
  const values = () => Object.fromEntries(Object.entries(inputs).map(([key, input]) => [key, key === "password" ? input.value : input.value.trim()]));
  const start = () => ({ host: "", port: 5432, database: "scantradarr", user: "scantradarr", ...saved.postgres });
  const changed = () => kind.value !== (saved.postgres ? "postgres" : "sqlite")
    || (kind.value === "postgres" && (inputs.password.value !== "" || ["host", "port", "database", "user"].some((key) => values()[key] !== String(start()[key]))));
  function update() {
    const postgres = kind.value === "postgres";
    server.hidden = password.hidden = help.hidden = !postgres;
    save.disabled = !changed();
  }
  function fill() {
    kind.value = saved.postgres ? "postgres" : "sqlite";
    for (const key of ["host", "port", "database", "user"]) inputs[key].value = start()[key];
    inputs.password.value = "";
    inputs.password.disabled = saved.password_from_environment;
    inputs.password.placeholder = saved.password_from_environment ? "Set by the environment" : saved.postgres?.has_password ? "Saved. Leave empty to keep it." : "";
    password.textContent = saved.password_from_environment
      ? "The password comes from the environment variable SCANTRADARR_POSTGRES_PASSWORD, so it can't be changed here."
      : "The password is kept in config.yaml. If the environment variable SCANTRADARR_POSTGRES_PASSWORD is set, it is used instead.";
    now.textContent = `In use: ${saved.database}`;
    update();
  }
  const card = h("form.narrow.database", { onsubmit: (event) => { event.preventDefault(); attempt(async () => {
    const postgres = kind.value === "postgres" ? { ...values(), port: Number(inputs.port.value), password: inputs.password.value || null } : null;
    if (postgres && !(postgres.host && postgres.database && postgres.user)) throw new Error("Fill in the host, the database and the user.");
    if (postgres && !(Number.isInteger(postgres.port) && postgres.port > 0 && postgres.port < 65536)) throw new Error("The port is a number between 1 and 65535.");
    if (!postgres && !confirm("Go back to SQLite? Nothing is copied back: you will see the queue, glossaries and translations as they were in the SQLite file.")) return;
    save.disabled = true;
    try { saved = await api("/api/database", "PUT", { postgres }); } finally { update(); }
    fill();
    toast(saved.copied ? "Database saved, and everything copied into it" : "Database saved");
  })(); } }, h("section.card", {}, h("h2", {}, "Database"), h("div.setting", {}, h("label", { for: "db-kind" }, "Keep the queue, glossaries and translations in"), h("div.tools", {}, kind), now),
    server, password, help, save));
  fill();
  return { card, changed };
}

const settingsPages = [["", "General"], ["schedule", "Schedule"], ["glossary", "Glossary"], ["database", "Database"]];

/* The settings are in four subpages, each with its own save button. */
function settingsTabs(page) {
  return h("div.head", {}, h("div.tabs", {}, settingsPages.map(([key, name]) => h("a", { href: key ? `/settings/${key}` : "/settings", "aria-current": key === page && "page" }, name))));
}

async function settingsScreen(page) {
  if (!settingsPages.some(([key]) => key === page)) throw new Error("This settings page does not exist.");
  if (page === "glossary") return glossaryScreen(null);
  let [saved, found] = await Promise.all([api("/api/settings"), api("/api/library")]);
  const database = page === "database" && databaseForm(saved), automatic = page === "schedule" && automaticForm(saved, found);
  if (database || automatic) {
    screen("Settings", [], settingsTabs(page), h("div.narrow", {}, (database || automatic).card));
    dirty = () => (database || automatic).changed();
    return;
  }
  const field = (id, label, hint, picked = (path) => path) => {
    const input = h("input", { id, type: "text", spellcheck: "false", autocomplete: "off", oninput: () => update() }), note = h("p.warning");
    input.value = saved[id];
    const browse = h("button.btn", { type: "button", onclick: attempt(async () => {
      const path = await chooseFolder(label, input.value);
      if (path !== null) { input.value = picked(path, input.value); update(); }
      browse.focus();
    }) }, icon("folder"), "Browse");
    return { input, note, row: h("div.setting", {}, h("label", { for: id }, label), h("div.tools", {}, input, browse), h("p.hint", {}, hint), note) };
  };
  const library = field("library", "Library folder", "Where your manga are, with one folder per series. The app never changes these files.");
  const out = field("out", "Translated folder", "Where the translated files go, with the same file names as in the library. The app adds the language code, then one folder per series, and creates the folders that are missing.",
    (path, before) => `${path === "/" ? "" : path}/${before.trim().replace(/\/+$/, "").split("/").pop() || "mangas_translated"}`);
  const example = h("p.hint");
  const models = h("input", { id: "models", type: "text", inputmode: "url", spellcheck: "false", autocomplete: "off", oninput: () => update() });
  models.value = saved.models;
  const parallel = h("select", { id: "parallel", onchange: () => update() }, Array.from({ length: saved.parallel_max }, (_, n) => h("option", { value: n + 1, selected: n + 1 === saved.parallel }, String(n + 1))));
  const warning = h("div.notice", {}, h("p")), save = h("button.btn.primary", { type: "submit" }, "Save settings"), language = h("select", { id: "default-language", onchange: () => update() });
  // every language there is: the supported ones first, then those that are not supported yet
  const known = [...Object.entries(langs.languages).map(([code, l]) => [code, l.name, true]), ...Object.entries(langs.planned).map(([code, name]) => [code, name, false])];
  const boxes = known.map(([code, name, works]) => {
    const box = h("input", { type: "checkbox", id: `lang-${code}`, value: code, checked: saved.languages.includes(code), onchange: () => update() });
    return { code, box, row: h("label", { for: box.id }, box, name, !works && h("span.pill.gray", {}, "Not supported yet")), works };
  });
  const checked = () => boxes.filter((b) => b.box.checked).map((b) => b.code);
  const same = (a, b) => a.length === b.length && a.every((v) => b.includes(v));
  const changed = () => library.input.value !== saved.library || out.input.value !== saved.out || language.value !== saved.language || models.value !== saved.models || Number(parallel.value) !== saved.parallel || !same(checked(), saved.languages);
  function update() {
    const kept = language.value || saved.language, works = boxes.filter((b) => b.works && b.box.checked);
    for (const b of works) b.box.disabled = works.length === 1; // at least one that is supported
    language.replaceChildren(...languageOptions(works.some((b) => b.code === kept) ? kept : works[0].code, works.map((b) => b.code)));
    save.disabled = !changed();
    library.note.textContent = saved.library_missing && library.input.value === saved.library ? "This folder doesn't exist at the moment." : "";
    out.note.textContent = saved.out_missing && out.input.value === saved.out ? "This folder doesn't exist at the moment." : "";
    example.textContent = `Naruto in ${languageName(language.value)} goes to ${out.input.value.trim().replace(/\/+$/, "")}_${language.value}/Naruto`;
    warning.hidden = !saved.warning || changed();
    warning.firstChild.textContent = saved.warning ?? "";
  }
  screen("Settings", [], settingsTabs(page), h("form.narrow", { onsubmit: (event) => { event.preventDefault(); attempt(async () => {
    saved = await api("/api/settings", "PUT", { library: library.input.value, out: out.input.value, language: language.value, models: models.value, languages: checked(), parallel: Number(parallel.value) });
    langs = await api("/api/languages");
    library.input.value = saved.library; out.input.value = saved.out; models.value = saved.models;
    update(); toast("Settings saved");
  })(); } }, warning, h("section.card", {}, h("h2", {}, "Folders"), library.row, out.row,
    example,
    h("p.hint", {}, "If you change the translated folder, files already in the old one stay there: move them yourself if you want to keep them in the list.")),
    h("section.card", {}, h("h2", {}, "Languages"), h("div.setting", {}, h("p.label", {}, "Languages you want"),
      h("div.language-list", {}, boxes.map((b) => b.row)),
      h("p.hint", {}, `${supported()} The others are kept for later: nothing is translated into them.`)),
      h("div.setting", {}, h("label", { for: "default-language" }, "Translate into"), h("div.tools", {}, language),
        h("p.hint", {}, "The language of every series, unless one has its own, chosen on its page."))),
    h("section.card", {}, h("h2", {}, "Models"), h("div.setting", {}, h("label", { for: "models" }, "Models address"), h("div.tools", {}, models),
      h("p.hint", {}, "The models that find, read and erase the text are downloaded from here the first time they are needed, about 320 MB in all. No account is needed. The app refuses any file that isn't the one it expects."))),
    h("section.card", {}, h("h2", {}, "Queue"), h("div.setting", {}, h("label", { for: "parallel" }, "Files at the same time"), h("div.tools", {}, parallel),
      h("p.hint", {}, "How many files are translated together. Each one uses your Claude plan and the graphics memory, so more files at once reach the plan limit sooner. Start with 1."))),
    h("p.hint", {}, `These settings are also in ${saved.config}. After editing that file by hand, restart the app.`), save));
  dirty = changed;
  update();
}

// ----------------------------------------------------------------- router

// The Activity group in the sidebar. On a phone it opens as a small menu above the bar.
const menu = document.getElementById("activity"), menuLinks = document.getElementById("activity-links"), phone = matchMedia("(max-width: 48rem)");
function openMenu(open) {
  menu.setAttribute("aria-expanded", String(open));
  menuLinks.hidden = !open;
}
menu.addEventListener("click", () => openMenu(menuLinks.hidden));
menuLinks.addEventListener("click", () => phone.matches && openMenu(false));
document.addEventListener("click", (event) => phone.matches && !event.target.closest(".group-nav") && openMenu(false));
// Left and right arrows turn the pages in Review, like its two buttons. In a text you clicked or typed in, they move the cursor.
document.addEventListener("keydown", (event) => {
  const name = { ArrowLeft: "Previous page", ArrowRight: "Next page" }[event.key];
  if (!name || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  if (event.target.closest("textarea:not([data-untouched]), select:not(.pager *), input:not([type=checkbox]), dialog")) return;
  const button = document.querySelector(`.pager [aria-label="${name}"]`);
  if (button) { event.preventDefault(); button.click(); }
});
document.addEventListener("keydown", (event) => { if (event.key === "Escape" && phone.matches && !menuLinks.hidden) { openMenu(false); menu.focus(); } });

function navigate(to) {
  if (to !== location.pathname) history.pushState(null, "", to);
  route();
  countBoth();
}
let current = location.pathname;
async function route(again = false) {
  if (again !== true && location.pathname === current && view.childElementCount) return;
  if (dirty() && !confirm("Leave without saving your changes?")) { history.replaceState(null, "", current); return; }
  current = location.pathname;
  dirty = () => false;
  if (outdated) return location.reload();
  leave?.(); leave = null;
  const [tab = "", ...rest] = location.pathname.slice(1).split("/").map(decodeURIComponent);
  const here = tab === "activity" ? (rest[0] === "history" ? "history" : "queue") : ["", "review", "series"].includes(tab) ? "library" : tab;
  menu.classList.toggle("here", tab === "activity");
  if (phone.matches) openMenu(false); else if (tab === "activity") openMenu(true);
  for (const link of document.querySelectorAll("nav a"))
    if (link.dataset.tab === here) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  const asked = current;
  try {
    const stop = await (tab === "activity" ? activityScreen(rest[0]) : tab === "series" ? (rest[1] === "glossary" ? glossaryScreen(rest[0]) : seriesScreen(rest[0])) : tab === "check" ? checkScreen() : tab === "settings" ? settingsScreen(rest[0] ?? "") : tab === "review" ? reviewScreen(rest[0], Number(rest[1]) || 1, rest[2]) : libraryScreen());
    if (asked === current) leave = stop; else stop?.();
    document.title = `${view.querySelector("h1").textContent || rest[0] || "Scantradarr"} - Scantradarr`;
  } catch (error) {
    screen("", [], empty("library", error.message, h("a", { href: "/" }, "Back to the library")));
  }
}

addEventListener("popstate", route);
document.addEventListener("click", (event) => {
  const link = event.target.closest("a[href^='/']");
  if (!link || event.defaultPrevented || event.button || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || link.target || link.hasAttribute("download") || /^\/(api|logout|login)\b/.test(link.getAttribute("href"))) return;
  event.preventDefault();
  navigate(link.getAttribute("href"));
});
addEventListener("beforeunload", (event) => { if (dirty()) event.preventDefault(); });
const me = await api("/api/me");
langs = await api("/api/languages");
if (me.login) document.getElementById("me").append(me.name, h("button.btn", { onclick: attempt(async () => { await api("/logout", "POST"); location.href = "/signed-out"; }) }, "Sign out"));
document.getElementById("version").textContent = `Version ${me.version}`;
for (const name of ["library", "check", "settings"]) document.querySelector(`nav [data-tab=${name}]`).prepend(icon(name));
menu.prepend(icon("activity"));
menu.append(icon("next"));
if (location.hash.startsWith("#/")) history.replaceState(null, "", location.hash.slice(1)), (current = "");
// The two badges of the sidebar, whatever screen is open: after each page change, when the window comes back, and every few seconds.
const countQueue = () => api("/api/queue").then(showCount);
const countChecks = () => api("/api/attention").then(showChecks);
const countBoth = () => Promise.allSettled([countQueue(), countChecks()]);
countBoth();
every(5, countQueue);
every(10, countChecks);
document.addEventListener("visibilitychange", () => { if (!document.hidden) countBoth(); });
addEventListener("popstate", countBoth);
route();
