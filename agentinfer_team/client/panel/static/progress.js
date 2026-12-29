"use strict";
const byId = (id) => document.getElementById(id);
const put = (id, text) => {
  byId(id).textContent = text;
};
const num = (n) => n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const gain = (a, b) => (a >= b ? "+" : "") + ((a / b - 1) * 100).toFixed(2) + "%";
const time = (stamp) => new Date(stamp).toLocaleTimeString("zh-CN", { hour12: false });
const agentName = (name) => (/^[a-z]$/.test(name) ? "agent-" + name : name);
const phaseNames = {
  planning: "Manager 分配任务",
  reviewing: "Manager 审查候选",
  evaluating: "评测中",
  developing: "开发中",
  preparing: "准备中",
  submitting: "提交中",
  evaluated: "评测完成",
  accepted: "主线晋升",
  waiting_for_new_candidates: "等待新方案",
  running: "运行中",
  resuming: "恢复中",
  blocked: "已阻塞",
  stopped: "已停止",
};
const decisions = {
  precision_regression: "精度回退",
  p95_regression: "延迟回退",
  no_clear_gain: "增益不足",
  inputs_changed: "输入不一致",
  rejected: "运行失败",
  retest: "初测达标",
};
let data, lastUpdate;

function row(parent, values) {
  const tr = parent.insertRow();
  for (const value of values) tr.insertCell().textContent = value;
  return tr;
}

function renderRows() {
  const target = byId("history");
  const filter = byId("filter").value;
  target.replaceChildren();
  for (const r of [...data.history].reverse()) {
    const promoted = r.promoted != null;
    if (filter !== "all" && !(filter === "promoted" ? promoted : filter === r.decision)) continue;
    const label = promoted
      ? "主线晋升"
      : r.tag === "confirmation" && r.decision === "retest"
        ? "复验达标"
        : decisions[r.decision] || r.decision;
    const tr = row(target, [
      time(r.time),
      r.round,
      agentName(r.member),
      r.tag === "confirmation" ? "复验" : "初测",
      r.score ? num(r.score) : "—",
      r.score ? gain(r.score, data.baseline.score) : "—",
      r.quality ? r.quality.kl.toFixed(6) : "—",
      "",
      r.run_id.slice(0, 8),
    ]);
    const badge = document.createElement("span");
    badge.className = "pill";
    badge.dataset.state = promoted
      ? "completed"
      : ["precision_regression", "rejected", "inputs_changed"].includes(r.decision)
        ? "failed"
        : r.decision === "retest"
          ? "running"
          : "idle-result";
    badge.textContent = label;
    tr.cells[7].append(badge);
    tr.cells[8].title = r.run_id;
  }
  if (!target.rows.length) row(target, ["暂无相应记录"]).cells[0].colSpan = 9;
}

function draw() {
  if (!data) return;
  const svg = byId("plot"),
    w = svg.clientWidth,
    h = svg.clientHeight;
  if (!w || !h) return;
  const value = (r) =>
    byId("metric").value === "all"
      ? r.score
      : r.perf?.find((p) => String(p.concurrency) === byId("metric").value)?.output_tps;
  const history = data.history,
    baseline = value(data.baseline);
  const points = [baseline, ...history.map(value)].filter(Number.isFinite);
  const min = Math.min(...points),
    max = Math.max(...points),
    pad = Math.max((max - min) * 0.13, baseline * 0.025);
  const bottom = min - pad,
    top = max + pad;
  const x = (i) => 51 + (i * (w - 66)) / Math.max(1, history.length);
  const y = (n) => 16 + ((top - n) * (h - 48)) / (top - bottom);
  svg.replaceChildren();
  function mark(tag, attrs, text) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    if (text != null) node.textContent = text;
    svg.append(node);
    return node;
  }
  function dot(i, n, color, r, title) {
    const point = mark("circle", { cx: x(i), cy: y(n), r, fill: color, stroke: "white", "stroke-width": 1 });
    const caption = document.createElementNS(svg.namespaceURI, "title");
    caption.textContent = title + " · " + num(n) + " token/s";
    point.append(caption);
  }
  for (let i = 0; i <= 4; i++) {
    const n = bottom + ((top - bottom) * i) / 4;
    mark("line", { x1: x(0), x2: w - 14, y1: y(n), y2: y(n), stroke: "#e4e9f1" });
    mark("text", { x: 42, y: y(n) + 4, "text-anchor": "end", fill: "#61708a", "font-size": 11 }, Math.round(n));
  }
  const tickCount = Math.min(Math.max(1, Math.floor((w - 60) / 72)), history.length);
  for (let i = 0; i <= tickCount; i++) {
    const j = tickCount ? Math.round((history.length * i) / tickCount) : 0;
    mark(
      "text",
      {
        x: x(j),
        y: h - 7,
        "text-anchor": j === history.length ? "end" : "middle",
        fill: "#61708a",
        "font-size": 11,
      },
      j ? "评测 " + j : "初版",
    );
  }
  mark("line", {
    x1: x(0),
    x2: w - 14,
    y1: y(baseline),
    y2: y(baseline),
    stroke: "#aaa0d9",
    "stroke-dasharray": "4 4",
  });
  let path = "M" + x(0) + " " + y(baseline);
  const promotions = [[0, baseline, "初版"]];
  history.forEach((r, i) => {
    if (r.promoted != null) {
      const current = value(history[r.promoted]);
      path += " H" + x(i + 1) + " V" + y(current);
      promotions.push([i + 1, current, "第 " + r.round + " 轮主线"]);
    }
  });
  mark("path", {
    d: path + " H" + (w - 14),
    fill: "none",
    stroke: "#6554c9",
    "stroke-width": 3,
    "stroke-linejoin": "round",
  });
  history.forEach((r, i) => {
    if (Number.isFinite(value(r)))
      dot(
        i + 1,
        value(r),
        r.decision === "precision_regression" ? "#d1596b" : "#94a5bf",
        4,
        "第 " + r.round + " 轮 · " + agentName(r.member) + " · " + (r.tag === "confirmation" ? "复验" : "初测"),
      );
  });
  for (const [i, n, title] of promotions) dot(i, n, "#6554c9", 5, title);
}

function render() {
  const { baseline, best, history, phase, alive } = data;
  const offline = alive === false && !["blocked", "stopped"].includes(phase);
  const stop = phase === "stopped" || phase === "blocked" || offline;
  const now = stop ? Date.parse(data.updated) : data.now * 1000,
    start = Date.parse(data.started),
    end = Date.parse(data.ends);
  const percent = Math.max(0, Math.min(100, ((now - start) / (end - start)) * 100));
  const mins = Math.max(0, Math.ceil((end - now) / 60000));
  const current = phaseNames[phase] || phase;
  const job = data.member && data.run_id && ["evaluating", "submitting", "preparing"].includes(phase);
  put("phase", "第 " + data.round + " 轮 · " + (offline ? "控制器离线" : current));
  put("title", baseline.title);
  put("workload", baseline.workload);
  byId("workload").hidden = !baseline.workload;
  byId("phase").dataset.state = stop ? "offline" : "running";
  put("gain", gain(best.score, baseline.score));
  put("base", "初版 " + num(baseline.score));
  put("score", num(best.score));
  put("count", history.length + " 次");
  put("accepted", history.filter((r) => r.promoted != null).length + " 次主线晋升");
  put(
    "remaining",
    stop
      ? offline
        ? "离线"
        : current
      : mins
        ? Math.floor(mins / 60) + " 小时 " + (mins % 60) + " 分"
        : "预算已到期",
  );
  put(
    "ends",
    "截止 " +
      new Date(end).toLocaleString("zh-CN", {
        month: "numeric",
        day: "numeric",
        hour12: false,
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      }),
  );
  put("range", time(start) + " 开始　—　" + time(end) + " 截止");
  put("elapsed", "预算已用 " + percent.toFixed(1) + "%");
  byId("fill").style.width = percent + "%";
  put(
    "activity",
    job
      ? agentName(data.member) +
          "　·　" +
          (data.tag === "confirmation" ? "复验" : "候选") +
          "　·　" +
          data.run_id.slice(0, 8)
      : current,
  );
  put("update", "最近状态变更 " + time(data.updated));
  const warning = offline
    ? "控制器未运行，以下为最后一次保存的结果。"
    : phase === "blocked"
      ? "实验已阻塞，请查看 Manager 日志。"
      : !stop && now - Date.parse(data.updated) > 1200000
        ? "状态已超过 20 分钟未变化，请检查团队面板。"
        : "";
  byId("notice").hidden = !warning;
  put("notice", warning);
  const version = JSON.stringify([data.baseline_id, data.updated, history.length, data.best_run, phase]);
  if (lastUpdate !== version) {
    const metric = byId("metric");
    const previous = metric.value;
    metric.replaceChildren(new Option("几何均值", "all"));
    for (const p of baseline.perf) metric.add(new Option("并发 " + p.concurrency, String(p.concurrency)));
    if ([...metric.options].some((option) => option.value === previous)) metric.value = previous;
    byId("comparison").replaceChildren();
    for (const p of best.perf) {
      const orig = baseline.perf.find((b) => b.concurrency === p.concurrency).output_tps;
      const tr = row(byId("comparison"), [p.concurrency, num(orig), num(p.output_tps), gain(p.output_tps, orig)]);
      if (p.output_tps >= orig) tr.cells[3].className = "gain";
    }
    const q = best.quality;
    byId("quality").hidden = !q;
    if (q) {
      byId("quality").dataset.state = q.passed ? "completed" : "failed";
      put(
        "quality",
        (q.passed ? "主线精度通过" : "主线精度未通过") +
          "　·　常规 Top‑1 " +
          (q.regular_top1 * 100).toFixed(2) +
          "%　·　常规 KL " +
          q.regular_kl.toFixed(6) +
          "　·　高置信 Top‑1 " +
          (q.high_top1 * 100).toFixed(2) +
          "%　·　非有限值 " +
          q.nonfinite,
      );
    }
    renderRows();
    draw();
    lastUpdate = version;
  }
}

async function refresh() {
  try {
    const response = await fetch("/api/progress", {
      cache: "no-store",
      headers: { "X-Control-Pane": "1" },
      signal: AbortSignal.timeout(5000),
    });
    if (!response.ok) throw new Error((await response.json()).detail || "获取进度失败");
    data = await response.json();
    render();
    put("sync", "每 5 秒刷新 · " + time(data.now * 1000));
    byId("live").dataset.state = "online";
  } catch (error) {
    byId("live").dataset.state = "offline";
    put("sync", data ? "刷新失败" : "等待数据");
    if (!data) put("phase", "等待优化快照");
    byId("notice").hidden = false;
    put("notice", error.message + " 5 秒后自动重试。");
  } finally {
    setTimeout(refresh, 5000);
  }
}
byId("metric").onchange = draw;
byId("filter").onchange = () => {
  if (data) renderRows();
};
new ResizeObserver(draw).observe(byId("plot"));
refresh();
