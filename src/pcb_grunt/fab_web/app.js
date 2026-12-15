"use strict";
const $ = (id) => document.getElementById(id);
const MIL = 0.0254;
const icon = (name) => `<svg class="icon" aria-hidden="true"><use href="icons.svg#${name}"/></svg>`;
document
  .querySelectorAll("[data-icon]")
  .forEach((el) => el.insertAdjacentHTML("afterbegin", icon(el.dataset.icon)));
const choices = {
  count: [2, 4, 6, 8, 10, 12],
  thickness: [0.8, 1, 1.2, 1.6, 2, 2.4],
  outer: [1, 2],
  inner: [0.5, 1, 2],
};
const modes = [
  ["默认", "常规通孔", "settings-2"],
  ["极限", "保留常规钻孔", "gauge"],
  ["小孔", "高密度 BGA", "circle-dot"],
  ["自定义", "自由设置尺寸", "pencil-ruler"],
];
const labels = {
  width: "扇出线宽",
  gap: "最小铜间距",
  normal: "常规线宽",
  drill: "钻孔直径",
  pad: "孔盘外径",
  holes: "孔边到孔边",
  copper: "孔边到异网铜",
  vip_drill: "盘中孔钻孔",
  vip_pad: "盘中孔外径",
};
const quick = [
  {
    id: "viaOptions",
    label: "常用钻孔 / 孔盘",
    keys: ["drill", "pad"],
    values: [
      [0.3048, 0.4572],
      [0.3048, 0.508],
      [0.3048, 0.4064],
      [0.3, 0.45],
      [0.3, 0.4],
      [0.25, 0.4],
      [0.2, 0.35],
      [0.15, 0.25],
    ],
  },
  {
    id: "lineOptions",
    label: "常用线宽 / 线距",
    keys: ["width", "gap"],
    values: [0.09, 0.1016, 0.127, 0.1524, 0.2032].map((n) => [n, n]),
  },
];
const base = { count: 6, thickness: 1.6, outer: 1, inner: 0.5, code: "JLC06161H-3313A", vip: false };
let db,
  p,
  mode = 0,
  unit = "mil",
  view = "via",
  spec = null,
  timer,
  busy = false,
  running = false,
  revision = 0;
let manualName = "",
  active = null;
const fmt = (v, places = 4) => (Number.isFinite(v) ? String(+v.toFixed(places)) : "—");
const dim = (mm, places = 4) => fmt(mm / (unit === "mil" ? MIL : 1), places);
const value = (mm) => `${dim(mm)} ${unit}`;
const selected = () => db.stacks.find((s) => s.code === p.code);
function notify(text) {
  $("toast").textContent = text;
  $("toast").hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => ($("toast").hidden = true), 3800);
}
async function api(route, body) {
  const res = await fetch(
    "/api/" + route,
    body
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      : {},
  );
  const data = await res.json();
  if (!res.ok) throw Error(data.error || "本地服务不可用");
  return data;
}
function minimumWidth() {
  return p.outer === 2 ? (p.count === 2 ? 0.16 : 0.15) : p.count === 2 ? 0.1 : 0.09;
}
function defaults(i) {
  const thick = p.outer === 2;
  const width = i === 0 ? (thick ? 0.2032 : 0.1016) : minimumWidth();
  const [drill, pad, holes, copper] = [
    [0.3048, 0.4572, 0.3048, 0.2032],
    [0.3, 0.4, 0.2, 0.17],
    [0.2, 0.35, 0.2, 0.17],
  ][i];
  return {
    width,
    gap: width,
    normal: thick ? 0.2032 : 0.127,
    drill,
    pad,
    holes,
    copper,
    vip_drill: i === 2 ? 0.15 : drill,
    vip_pad: i === 2 ? 0.25 : pad,
  };
}
function setMode(i) {
  mode = i;
  if (i !== 3) Object.assign(p, defaults(i));
  manualName = "";
  $("source").hidden = true;
  render();
}
function setBoard(key, n) {
  if (key === "outer") $("source").hidden = true;
  p[key] = n;
  if (p.count === 2) p.inner = 0.5;
  const compatible = matching();
  if (!compatible.some((s) => s.code === p.code)) p.code = compatible[0]?.code || "CUSTOM";
  if (mode !== 3) Object.assign(p, defaults(mode));
  manualName = "";
  render();
}
function matching() {
  return db.stacks.filter(
    (s) => s.count === p.count && s.thickness === p.thickness && p.outer === 1 && p.inner === 0.5,
  );
}
function load(preset) {
  p = { ...preset };
  manualName = p.name || "";
  mode = [0, 1, 2].find((i) => Object.entries(defaults(i)).every(([k, v]) => v === p[k])) ?? 3;
  $("source").hidden = true;
  render();
}
function makeButtons() {
  for (const [key, values] of Object.entries(choices)) {
    for (const n of values) {
      const b = document.createElement("button");
      b.textContent = key === "count" ? `${n} 层` : key === "thickness" ? n.toFixed(1) : `${n} oz`;
      b.dataset.value = n;
      b.onclick = () => setBoard(key, n);
      $(key).append(b);
    }
  }
  modes.forEach(([title, note, symbol], i) => {
    const b = document.createElement("button");
    b.innerHTML = `<b>${icon(symbol)}${title}</b><small>${note}</small><span></span>`;
    b.onclick = () => setMode(i);
    $("modes").append(b);
  });
  for (const [k, title] of Object.entries(labels)) {
    const group = document.createElement("div");
    group.innerHTML = `<label for="${k}">${title}</label><div class="num"><input id="${k}" type="number" step="any" min="0.001" required inputmode="decimal"><small></small></div>`;
    $(k.startsWith("vip_") ? "vipFields" : "geometry").append(group);
    $(k).oninput = () => {
      const n = $(k).valueAsNumber;
      p[k] = Number.isFinite(n) ? +(n * (unit === "mil" ? MIL : 1)).toFixed(10) : null;
      mode = 3;
      manualName = "";
      $("source").hidden = true;
      sync();
    };
  }
  for (const { id, label, keys, values } of quick) {
    const el = document.createElement("div");
    el.innerHTML = `<label for="${id}">${label}</label><select id="${id}"></select>`;
    $("geometry").append(el);
    $(id).onchange = () => {
      if (!$(id).value) return;
      [p[keys[0]], p[keys[1]]] = values[Number($(id).value)];
      if (id === "lineOptions" && p.normal < p.width) p.normal = p.width;
      setMode(3);
    };
  }
}
function render(changed = true) {
  for (const key of Object.keys(choices)) {
    for (const b of $(key).children) {
      b.disabled = key === "inner" && p.count === 2;
      b.setAttribute("aria-pressed", !b.disabled && Number(b.dataset.value) === p[key]);
    }
  }
  $("stack").replaceChildren(
    ...matching().map((s) => new Option(s.code, s.code)),
    new Option("自定义 · 无介质数据", "CUSTOM"),
  );
  $("stack").value = p.code;
  $("vip").checked = p.vip;
  $("vipFields").hidden = !p.vip;
  for (const k of Object.keys(labels)) {
    $(k).value = p[k] == null ? "" : dim(p[k], 6);
    $(k).nextElementSibling.textContent = unit;
  }
  for (const { id, values } of quick) {
    $(id).replaceChildren(
      new Option("自定义", ""),
      ...values.map(([a, b], i) => new Option(`${dim(a, 3)} / ${dim(b, 3)} ${unit}`, String(i))),
    );
    $(id).options[0].disabled = true;
  }
  document.querySelectorAll("[data-unit]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.unit === unit));
  sync(changed);
}
function checks() {
  const rows = [];
  const add = (level, text) => rows.push({ level, text });
  if (Object.keys(labels).some((k) => !Number.isFinite(p[k]) || p[k] < 0.001 || p[k] > 10)) {
    add("bad", "请填写有效的正数尺寸");
    return rows;
  }
  const floor = minimumWidth();
  if (0.07 * p.outer + (p.count - 2) * (p.inner === 0.5 ? 0.0152 : 0.035 * p.inner) >= p.thickness)
    add("bad", "铜厚总和已达到板厚");
  if (p.normal < p.width) add("bad", "常规线宽小于扇出线宽");
  if (Math.min(p.gap, p.width) < floor) add("bad", `当前外层铜厚要求线宽、线距至少 ${value(floor)}`);
  else add("ok", `线宽 / 间距   ${dim(p.width)} / ${value(p.gap)}`);
  const via = (label, drill, pad, vip) => {
    const ring = (pad - drill) / 2;
    if (ring <= 0) add("bad", `${label}外径必须大于钻孔直径`);
    else if (ring < 0.05 - 1e-9) add("warn", `${label}单边焊环 ${value(ring)}，低于 ${value(0.05)}`);
    else if (ring < 0.075 - 1e-9) add("warn", `${label}焊环偏窄，需确认工艺余量`);
    else add("ok", `${label}单边焊环   ${value(ring)}`);
    if (drill < 0.15 || (vip && drill > 0.55)) add("bad", `${label}钻孔不在当前机械孔范围内`);
    else if (drill < 0.3) add("warn", `${label}钻孔小于 ${value(0.3)}，可能加价`);
  };
  via("通孔", p.drill, p.pad, false);
  if (p.vip) {
    via("盘中孔", p.vip_drill, p.vip_pad, true);
    add("warn", "已允许同网盘中孔，需确认塞孔及盖帽");
  }
  if (p.holes < 0.2) add("bad", `孔边到孔边至少 ${value(0.2)}`);
  else add("ok", `孔边净距   ${value(p.holes)}（含同网）`);
  if (p.copper < 0.17) add("warn", "孔边到异网铜小于项目参考值 " + value(0.17));
  if (!selected()) add("warn", "自定义叠层，介质参数与阻抗待核对");
  return rows;
}
function validate() {
  const rows = checks();
  const errors = rows.filter((r) => r.level === "bad").length;
  const warnings = rows.filter((r) => r.level === "warn").length;
  $("summary").textContent = errors ? `${errors} 项冲突` : warnings ? `${warnings} 项提醒` : "尺寸正常";
  $("summary").className = errors ? "bad" : warnings ? "warn" : "ok";
  $("checks").replaceChildren(
    ...rows.map(({ level, text }) => {
      const li = document.createElement("li");
      li.innerHTML = `<span class="${level}">${icon({ ok: "circle-check", warn: "triangle-alert", bad: "circle-x" }[level])}</span>`;
      li.append(text);
      return li;
    }),
  );
  $("apply").disabled = $("save").disabled = busy || errors > 0;
  $("run").disabled = running || errors > 0;
}
function sync(changed = true) {
  if (changed) {
    revision++;
    $("result").replaceChildren();
  }
  p.name = manualName || `${p.count} 层 · ${modes[mode][0]}${p.vip ? " · 盘中孔" : ""}`;
  [...$("modes").children].forEach((b, i) => {
    b.setAttribute("aria-pressed", i === mode);
    const shape = i === 3 ? p : defaults(i);
    b.querySelector("span").textContent =
      i === 3 && mode !== 3 ? "沿用当前尺寸" : `孔 ${dim(shape.drill, 2)} / ${dim(shape.pad, 2)} ${unit}`;
  });
  for (const { id, keys, values } of quick) {
    const i = values.findIndex(([a, b]) => Math.abs(a - p[keys[0]]) < 1e-9 && Math.abs(b - p[keys[1]]) < 1e-9);
    $(id).value = i === -1 ? "" : String(i);
  }
  $("active").textContent = active ? `已应用：${active.name}` : "尚未应用工艺方案";
  $("edited").hidden = !active || Object.keys(p).every((k) => p[k] === active[k]);
  validate();
  draw();
}
function setView(next) {
  view = next;
  document.querySelectorAll("[data-view]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.view === view));
  draw();
}
function draw() {
  if (!p) return;
  const canvas = $("drawing"),
    c = canvas.getContext("2d");
  const w = canvas.clientWidth,
    h = canvas.clientHeight,
    ratio = window.devicePixelRatio || 1;
  canvas.width = w * ratio;
  canvas.height = h * ratio;
  c.scale(ratio, ratio);
  const pale = "#d4e1e6",
    dimmed = "#879faa",
    mint = "#76e2ca",
    gold = "#ffbb62",
    dark = "#15232c";
  function line(x, y, X, Y, col, weight = 1) {
    c.strokeStyle = col;
    c.lineWidth = weight;
    c.beginPath();
    c.moveTo(x, y);
    c.lineTo(X, Y);
    c.stroke();
  }
  function text(s, x, y, col = pale, align = "center", font = 12) {
    c.fillStyle = col;
    c.font = `${font}px Consolas, "Microsoft YaHei UI", monospace`;
    c.textAlign = align;
    c.textBaseline = "middle";
    c.fillText(s, x, y);
  }
  for (let x = 0; x < w; x += 18) line(x + 0.5, 0, x + 0.5, h, "#21313b");
  for (let y = 0; y < h; y += 18) line(0, y + 0.5, w, y + 0.5, "#21313b");
  function measure(x1, x2, y, edge, label, color) {
    for (const x of [x1, x2]) {
      line(x, edge, x, y + (y < edge ? -5 : 5), color, 0.8);
      line(x - 3, y + 3, x + 3, y - 3, color);
    }
    line(x1, y, x2, y, color);
    text(label, (x1 + x2) / 2, y + (y < edge ? -14 : 15), color, "center", 13);
  }
  function numbers(parts) {
    $("numbers").replaceChildren(
      ...parts.map(([name, n, u = unit]) => {
        const block = document.createElement("div");
        block.innerHTML = `<small>${name}</small><b>${n}<small>${u}</small></b>`;
        return block;
      }),
    );
  }
  if (view === "layers") {
    const s = selected();
    text(s?.code || "自定义叠层", 15, 20, mint, "left", 13);
    text("mm", w - 15, 20, dimmed, "right");
    const data = s?.dielectrics;
    const heights = Array.from({ length: p.count - 1 }, (_, i) => (data ? Math.sqrt(data[i][1]) : 1));
    const step = (h - 68 - 12 * heights.length) / heights.reduce((a, b) => a + b);
    let y = 44;
    for (let i = 0; i < p.count; i++) {
      const oz = i === 0 || i === p.count - 1 ? p.outer : p.inner;
      text("L" + (i + 1), 15, y, pale, "left", 11);
      line(47, y, w - 70, y, gold, oz === 2 ? 6 : oz === 1 ? 4 : 3);
      text(oz + " oz", w - 15, y, pale, "right", 11);
      if (i === p.count - 1) break;
      const height = 12 + step * heights[i];
      c.fillStyle = i % 2 ? "#24464a" : "#243946";
      c.fillRect(47, y + 3, w - 117, height - 6);
      if (data) text(data[i][0] + "   " + fmt(data[i][1]) + " mm", (w - 23) / 2, y + height / 2, mint);
      y += height;
    }
    numbers([
      ["铜层", p.count, "层"],
      ["板厚", p.thickness, "mm"],
      ["外层铜厚", p.outer, "oz"],
    ]);
    return;
  }
  const ring = (p.pad - p.drill) / 2;
  numbers([
    ["钻孔直径", dim(p.drill, 3)],
    ["孔盘外径", dim(p.pad, 3)],
    ["单边焊环", dim(ring, 3)],
  ]);
  if (!(p.pad > p.drill && p.drill > 0 && p.width > 0 && p.gap > 0)) {
    text("请检查尺寸", w / 2, h / 2, pale);
    return;
  }
  const scale = Math.min(125 / p.pad, (w - 32) / (p.pad + 2 * p.gap + 2 * p.width));
  const r = (p.pad * scale) / 2,
    d = (p.drill * scale) / 2,
    track = p.width * scale;
  const x = w / 2,
    y = h / 2,
    t = r + p.gap * scale + track / 2;
  for (const sign of [-1, 1]) {
    const X = x + sign * t;
    c.strokeStyle = "#2e998b";
    c.lineWidth = track;
    c.lineJoin = "round";
    c.beginPath();
    c.moveTo(X + sign * 54, -5);
    c.lineTo(X, y - 58);
    c.lineTo(X, y + 58);
    c.lineTo(X + sign * 54, h + 5);
    c.stroke();
    line(X, y - 56, X, y + 56, "#68b8ab", 0.7);
  }
  function disc(radius, color) {
    c.beginPath();
    c.arc(x, y, radius, 0, Math.PI * 2);
    c.fillStyle = color;
    c.fill();
  }
  disc(r, gold);
  disc(d, dark);
  c.setLineDash([5, 4]);
  line(x - r - 9, y, x + r + 9, y, dimmed);
  line(x, y - r - 8, x, y + r + 8, dimmed);
  c.setLineDash([]);
  line(x - 6, y, x + 6, y, pale);
  line(x, y - 6, x, y + 6, pale);
  measure(x - r, x + r, 37, y - r * 0.57, "Ø " + value(p.pad), gold);
  measure(x - d, x + d, h - 37, y + d * 0.4, "Ø " + value(p.drill), pale);
}
function updateLibrary(data) {
  db = data;
  active = db.saved.find((r) => r.id === db.active)?.process || null;
  $("workspace").replaceChildren();
  $("workspace").innerHTML = icon("folder-code");
  $("workspace").append(db.workspace);
  if (data.problems.length) notify("有方案文件异常，请检查 output/fab-profiles");
}
async function store(apply, name = p.name) {
  const old = revision;
  busy = true;
  validate();
  try {
    const data = await api(apply ? "apply" : "save", { process: { ...p, name } });
    updateLibrary(data);
    if (old === revision) {
      p.name = manualName = name;
      $("edited").hidden = !active || Object.keys(p).every((k) => p[k] === active[k]);
    }
    $("active").textContent = active ? `已应用：${active.name}` : "尚未应用工艺方案";
    notify(apply ? "已应用到当前项目的通用 BGA 求解器" : "已保存到「我的方案」");
  } catch (e) {
    notify(e.message);
  } finally {
    busy = false;
    validate();
  }
}
function showLibrary() {
  $("versions").replaceChildren();
  if (!db.saved.length) $("versions").textContent = "还没有保存的方案";
  for (const { id, process } of db.saved) {
    const b = document.createElement("button");
    const heading = document.createElement("b"),
      sub = document.createElement("small");
    heading.textContent = (db.active === id ? "当前 · " : "") + process.name;
    sub.textContent = `${process.count} 层 · ${process.thickness} mm · ${process.code} · ${process.vip ? "允许盘中孔" : "普通孔"}\n线宽 / 距 ${dim(process.width)} / ${value(process.gap)} · 孔径 / 盘 ${dim(process.drill)} / ${value(process.pad)}`;
    b.append(heading, sub);
    b.onclick = () => {
      load(process);
      $("saved").close();
    };
    $("versions").append(b);
  }
  $("saved").showModal();
}
async function run() {
  const old = revision;
  running = true;
  validate();
  $("result").textContent = "正在试算…";
  try {
    const m = await api("trial", { process: p, spec });
    if (old !== revision) return;
    const ok = ["FEASIBLE", "OPTIMAL"].includes(m.solver_status);
    const head = document.createElement("b");
    head.className = ok ? "ok" : "warn";
    head.textContent =
      (ok ? "局部有解" : m.solver_status === "INFEASIBLE" ? "当前约束无解" : "暂未求得结果") +
      " · " +
      m.solver_status;
    $("result").replaceChildren(head);
    $("result").append(
      `顶层直出 ${m.l1_direct_escapes} · 普通孔 ${m.vias_placed - m.via_in_pad_count} · 盘中孔 ${m.via_in_pad_count}`,
    );
    if (m.no_site_balls.length)
      $("result").append(document.createElement("br"), "没有候选孔位：" + m.no_site_balls.join("、"));
  } catch (e) {
    if (old === revision) $("result").textContent = e.message;
  } finally {
    running = false;
    validate();
  }
}
function setSpec(data, name) {
  spec = data;
  $("filename").textContent = name;
  $("example").hidden = !data;
  revision++;
  $("result").replaceChildren();
}
function bindFile(button, file, callback) {
  $(button).onclick = () => $(file).click();
  $(file).onchange = async (e) => {
    const f = e.target.files[0];
    e.target.value = "";
    if (!f) return;
    try {
      if (f.size > 3000000) throw Error("文件超过 3 MB");
      await callback(JSON.parse(await f.text()), f.name);
    } catch (err) {
      notify(err instanceof SyntaxError ? "文件不是有效的 JSON" : err.message);
    }
  };
}
async function start() {
  updateLibrary(await api("library"));
  makeButtons();
  if (active) load(active);
  else {
    p = { ...base };
    setMode(0);
  }
  document.querySelectorAll("[data-unit]").forEach(
    (b) =>
      (b.onclick = () => {
        unit = b.dataset.unit;
        render(false);
      }),
  );
  document.querySelectorAll("[data-view]").forEach((b) => (b.onclick = () => setView(b.dataset.view)));
  document.querySelectorAll("[data-close]").forEach((b) => (b.onclick = () => b.closest("dialog").close()));
  $("stack").onchange = () => {
    p.code = $("stack").value;
    manualName = "";
    sync();
    setView("layers");
  };
  $("details").onclick = () => {
    setView("layers");
    if (innerWidth <= 970) $("drawing").scrollIntoView({ block: "center" });
  };
  $("vip").onchange = () => {
    p.vip = $("vip").checked;
    manualName = "";
    if (!p.vip && !(p.vip_pad > p.vip_drill && p.vip_drill > 0)) {
      p.vip_pad = p.pad;
      p.vip_drill = p.drill;
    }
    render();
  };
  $("library").onclick = showLibrary;
  $("save").onclick = () => {
    $("name").value = p.name;
    $("naming").showModal();
    $("name").select();
  };
  $("naming").querySelector("form").onsubmit = (e) => {
    e.preventDefault();
    if (!$("name").value.trim()) return;
    $("naming").close();
    store(false, $("name").value.trim());
  };
  $("apply").onclick = () => store(true);
  $("reset").onclick = () => {
    p = { ...base };
    setMode(0);
    setView("via");
  };
  $("run").onclick = run;
  $("example").onclick = () => setSpec(null, "RK3576 · ETH0 示例");
  bindFile("load", "ballFile", (data, name) => {
    if (!Array.isArray(data?.balls)) throw Error("请选择 balls.json 球表");
    setSpec(data, name);
  });
  bindFile("native", "nativeFile", async (rules) => {
    const dims = await api("native", { rules, outer: p.outer });
    Object.assign(p, dims, { vip: false, vip_drill: dims.drill, vip_pad: dims.pad });
    setMode(3);
    $("source").textContent =
      `已读取外层 ${p.outer} oz 线宽、异网铜距最大值、默认孔和孔距。未导入叠层、网络类或盘中孔许可。`;
    $("source").hidden = false;
  });
  new ResizeObserver(draw).observe($("drawing"));
}
start().catch((e) => notify("加载失败：" + e.message));
