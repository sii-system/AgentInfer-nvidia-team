const $ = (id) => document.getElementById(id);
const phaseNames = {
  running: "实验中", idle: "空闲", stalled: "Stalled", unconfigured: "未配置队列", unknown: "未观测", offline: "连接异常",
};
const jobNames = {
  queued: "排队中", running: "运行中", succeeded: "通过", failed: "失败", timed_out: "超时",
  cancelled: "已取消", interrupted: "已中断", completed: "已完成", stopped: "已停止",
};
const clock = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
const precise = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const stamp = new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
const reasons = {
  worker_down: "Worker 已退出，等待 leader 恢复",
  runner_config_missing: "执行端尚未配置，GPU 指标仍在采集",
  collector_start: "控制面板开始采集",
  runner_unavailable: "执行端采集失败",
};
const opened = new Set();
const cards = new Map();
const selectedSessions = new Map();
let hours = 1;
let latest;
let targetAgent;
let timer;
let requestSequence = 0;
let toastTimer;

function el(tag, classes, value) {
  const node = document.createElement(tag);
  if (classes) node.className = classes;
  if (value !== undefined && value !== null) node.textContent = value;
  return node;
}

function badge(state, name) {
  const node = el("span", "pill", name);
  node.dataset.state = state;
  return node;
}

function action(label, handler, primary = false) {
  const button = el("button", primary ? "action launch" : "action", label);
  button.type = "button";
  button.addEventListener("click", handler);
  return button;
}

function when(seconds, formatter = clock) {
  return seconds ? formatter.format(new Date(seconds * 1000)) : "—";
}

function runDuration(run) {
  if (!run || !Number.isFinite(run.started) || !Number.isFinite(run.finished)) return null;
  const seconds = run.duration_s ?? (run.finished - run.started);
  if (!Number.isFinite(seconds) || seconds < 0) return null;
  let value;
  if (seconds < 60) {
    value = `${seconds.toFixed(seconds < 1 ? 2 : 1)} 秒`;
  } else {
    const whole = Math.round(seconds);
    const hours = Math.floor(whole / 3600);
    const minutes = Math.floor(whole / 60) % 60;
    value = `${hours ? `${hours} 小时 ` : ""}${minutes} 分 ${whole % 60} 秒`;
  }
  return `耗时${run.status === "interrupted" ? "约" : ""} ${value}`;
}

function gib(mib) {
  return typeof mib === "number" ? (mib / 1024).toFixed(1) : "—";
}

function usageBar(used, total, cached, label) {
  const track = el("div", "memory-track");
  track.setAttribute("role", "img");
  track.setAttribute("aria-label", label);
  if (!(total > 0) || typeof used !== "number") return track;
  const occupied = Math.max(0, Math.min(used, total));
  const weight = Math.max(0, Math.min(cached ?? 0, occupied));
  for (const [kind, amount] of [["cache-fill", weight], ["used-fill", occupied - weight]]) {
    if (amount <= 0) continue;
    const fill = el("i", kind);
    fill.style.width = `${100 * amount / total}%`;
    track.append(fill);
  }
  return track;
}

function cacheLine(label, model, size) {
  const row = el("div", "cache-line");
  const name = [label, model || "模型未识别"].filter(Boolean).join(" · ");
  row.append(el("i", "cache-dot"), el("span", "cache-name", name), el("span", "cache-size", `${gib(size)} GiB`));
  row.title = `${name} · ${gib(size)} GiB`;
  return row;
}

function cacheUnavailable(label, error) {
  const node = el("p", "cache-unavailable", `${label} 暂不可读`);
  node.title = error;
  return node;
}

function renderHost(snapshot) {
  const { cpu, memory } = snapshot;
  const hostCache = snapshot.weight_caches?.host;
  const scope = (sample) => sample ? (sample.scope === "container" ? "容器" : "主机") : "等待采样";
  const tile = (title, sample) => {
    const node = el("article", "host-card");
    const heading = el("div", "gpu-title");
    heading.append(el("strong", "", title), el("span", "", scope(sample)));
    node.append(heading);
    return node;
  };
  const cpuCard = tile("CPU", cpu);
  const utilization = cpu?.utilization_pct;
  const cpuLabel = typeof utilization === "number" ? `${utilization.toFixed(1)}%` : "—";
  cpuCard.append(el("strong", "host-value", cpuLabel), usageBar(utilization, 100, 0, `CPU 使用率 ${cpuLabel}`));
  cpuCard.append(el("div", "gpu-values", cpu
    ? `${cpu.capacity_cores ?? "—"} 个逻辑核${typeof utilization === "number" ? "" : " · 等待下一次采样"}`
    : "等待 CPU 采样"));

  const memoryCard = tile("RAM 内存", memory);
  const memoryLabel = `${gib(memory?.used_mib)} / ${gib(memory?.total_mib)} GiB`;
  const cacheLabel = hostCache?.memory_mib ? `，Host Weight Cache ${gib(hostCache.memory_mib)} GiB` : "";
  memoryCard.append(el("strong", "host-value", memoryLabel),
    usageBar(memory?.used_mib, memory?.total_mib, hostCache?.memory_mib, `内存已用 ${memoryLabel}${cacheLabel}`));
  if (hostCache?.error) memoryCard.append(cacheUnavailable("Host Weight Cache", hostCache.error));
  else if (hostCache) memoryCard.append(cacheLine("Host Weight Cache", hostCache.model, hostCache.memory_mib));
  if (memory?.scope === "container") memoryCard.append(el("div", "gpu-values", "用量含文件缓存"));
  $("host-grid").replaceChildren(cpuCard, memoryCard);
}

function showToast(message) {
  const box = $("toast");
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, 4500);
}

async function mutate(path, body) {
  const response = await fetch(path, {
    method: "POST", headers: { "X-Control-Pane": "1", "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
  if (!response.ok) {
    const problem = await response.json();
    throw new Error(typeof problem.detail === "string" ? problem.detail : `请求失败 (${response.status})`);
  }
  return response.json();
}

function renderTrack(target, segments, snapshot, agent = false) {
  const { window_start: start, now: end } = snapshot;
  const span = end - start;
  const track = el("div", "track");
  for (const segment of segments) {
    const left = 100 * (Math.max(start, segment.start) - start) / span;
    const width = 100 * (Math.min(end, segment.end) - Math.max(start, segment.start)) / span;
    if (width <= 0) continue;
    const text = agent ? jobNames[segment.status] || segment.status : phaseNames[segment.phase];
    const label = segment.agent && !agent ? `${text} · ${segment.agent}` : text;
    const range = `${when(segment.start, precise)} – ${when(segment.end, precise)}`;
    const run = segment.run_id && snapshot.experiments.find((item) => item.run_id === segment.run_id);
    const info = [label, range, segment.run_id && `run ${segment.run_id.slice(0, 8)}`, runDuration(run),
      reasons[segment.reason] || segment.reason].filter(Boolean).join(" · ");
    const node = el("button", "segment");
    node.type = "button";
    node.dataset.state = segment.phase;
    node.style.setProperty("--left", `${left}%`);
    node.style.setProperty("--width", `${width}%`);
    node.title = info;
    node.setAttribute("aria-label", info);
    if (width > 13 && !agent) node.append(el("span", "", label));
    node.addEventListener("click", () => {
      if (!agent) $("timeline-detail").textContent = info;
      else showToast(info);
    });
    track.append(node);
  }
  if (!agent) {
    const now = el("div", "timeline-now");
    now.dataset.state = snapshot.phase;
    track.append(now);
  }
  const ticks = el("div", "ticks");
  for (let tick = 0; tick <= 4; tick += 1) ticks.append(el("time", "", when(start + span * tick / 4)));
  target.replaceChildren(track, ticks);
}

function renderTeam(snapshot) {
  const phase = $("team-phase");
  phase.dataset.state = snapshot.phase;
  phase.textContent = phaseNames[snapshot.phase];
  const run = snapshot.active_run;
  const owner = run && `${run.agent} · ${run.run_id.slice(0, 8)} · ${when(run.started, precise)} 启动`;
  $("team-detail").textContent = owner || reasons[snapshot.phase_reason] || snapshot.connection_error || snapshot.phase_reason
    || (snapshot.phase === "idle" ? "当前没有实验占用团队 GPU" : "");
  renderTrack($("team-timeline"), snapshot.segments, snapshot);
  const connection = $("connection");
  connection.dataset.state = snapshot.connection_error ? "offline" : snapshot.sampled_at ? "online" : "unknown";
  connection.querySelector("span").textContent = snapshot.connection_error ? `${snapshot.resource_name} · 连接异常`
    : snapshot.sampled_at ? `${snapshot.resource_name} · 已连接` : `连接 ${snapshot.resource_name}`;
}

function renderGpu(snapshot) {
  const devices = snapshot.gpus;
  const grid = $("gpu-grid");
  const cache = snapshot.weight_caches?.device;
  const summary = $("device-cache-summary");
  summary.replaceChildren();
  if (cache?.error) summary.append(cacheUnavailable("Device Weight Cache", cache.error));
  else if (cache) summary.append(cacheLine("Device Weight Cache", cache.model, cache.memory_mib));
  $("sample-time").textContent = snapshot.sampled_at
    ? `${snapshot.connection_error ? "上次采样" : "采样"} ${when(snapshot.sampled_at, precise)} · ${snapshot.poll_seconds} 秒刷新` : "";
  if (!devices.length) {
    $("resource-summary").textContent = snapshot.expected_gpus == null
      ? snapshot.resource_name : `${snapshot.resource_name} · 预计 ${snapshot.expected_gpus} 张 GPU`;
    grid.replaceChildren(el("div", "empty", snapshot.gpu_error || snapshot.connection_error || "暂无 GPU 采样"));
    return;
  }
  const total = devices.reduce((sum, gpu) => sum + (gpu.memory_total_mib ?? 0), 0);
  const used = devices.reduce((sum, gpu) => sum + (gpu.memory_used_mib ?? 0), 0);
  const active = devices.filter((gpu) => gpu.utilization_pct > 0).length;
  $("resource-summary").textContent = `${devices.length} × ${devices[0].name} · ${gib(used)} / ${gib(total)} GiB · ${active} 张计算活跃`;
  const assigned = new Set(snapshot.assigned_gpu_uuids.map((id) => id.replace(/^GPU-/, "")));
  grid.replaceChildren(...devices.map((gpu) => {
    const tile = el("article", "gpu-card");
    const uuid = gpu.uuid.replace(/^GPU-/, "");
    const owner = snapshot.active_run && assigned.has(uuid) ? snapshot.active_run.agent : null;
    if (owner) tile.dataset.state = "running";
    tile.title = gpu.uuid;
    const title = el("div", "gpu-title");
    title.append(el("strong", "", `GPU ${gpu.index}`), el("span", "", owner || gpu.name.replace("NVIDIA ", "")));
    const cached = cache?.shards?.[uuid];
    const memoryLabel = `${gib(gpu.memory_used_mib)} / ${gib(gpu.memory_total_mib)} GiB`;
    const cacheLabel = cached ? `，Device Weight Cache ${gib(cached)} GiB` : "";
    const metrics = el("div", "gpu-values");
    metrics.append(el("span", "", `计算 ${gpu.utilization_pct ?? "—"}%`), el("span", "", `${gpu.temperature_c ?? "—"}°C`),
      el("span", "", `${Math.round(gpu.power_w) || "—"} W`));
    tile.append(title, el("span", "memory", memoryLabel),
      usageBar(gpu.memory_used_mib, gpu.memory_total_mib, cached, `GPU ${gpu.index} 显存已用 ${memoryLabel}${cacheLabel}`));
    if (cached > 0) tile.append(cacheLine(null, cache.model, cached));
    tile.append(metrics);
    return tile;
  }));
}

function renderQueue(snapshot) {
  const queue = snapshot.queue;
  $("queue-count").textContent = queue.jobs.filter((job) => job.status === "queued").length;
  if (!queue.jobs.length) {
    const idle = queue.state === "READY" ? "暂无运行或等待中的实验" : reasons[queue.reason] || queue.reason || "等待队列状态";
    $("queue-content").replaceChildren(el("p", "empty", idle));
    return;
  }
  const list = el("div", "queue-list");
  queue.jobs.forEach((job) => {
    const row = el("div", "queue-row");
    const name = el("div");
    name.append(el("strong", "", job.agent), el("div", "mono", job.run_id.slice(0, 8)));
    const operations = el("div", "actions");
    operations.append(badge(job.status, jobNames[job.status]));
    if (job.status === "queued" && !snapshot.connection_error) operations.append(action("取消", async (event) => {
      event.currentTarget.disabled = true;
      try {
        await mutate(`/api/queue/${job.run_id}/cancel`);
        showToast(`已取消 ${job.run_id.slice(0, 8)}`);
        await refresh();
      } catch (error) {
        showToast(error.message);
      }
    }));
    row.append(name, operations);
    list.append(row);
  });
  $("queue-content").replaceChildren(list);
}

function beginTask(agent) {
  targetAgent = agent;
  $("dialog-title").textContent = `启动 ${agent}`;
  $("task-text").value = "";
  $("form-error").textContent = "";
  $("task-dialog").showModal();
  $("task-text").focus();
}

function compilationList(title, entries, session = false, chosen = null, select = null) {
  const block = el("div");
  block.append(el("h3", "", title));
  if (!entries.length) {
    block.append(el("p", "secondary", session ? "暂无本地 Codex 会话" : "暂无实验"));
    return block;
  }
  const list = el("ul", "run-list");
  if (!session) {
    list.tabIndex = 0;
    list.setAttribute("aria-label", title);
  }
  for (const item of session ? entries.slice(0, 6) : entries) {
    const row = el("li");
    const head = el("div", "run-line");
    const state = session ? item.state : item.status;
    const name = session ? item.task : `${item.script || "实验"} · ${item.run_id.slice(0, 8)}`;
    const summary = name.length > 120 ? `${name.slice(0, 120)}…` : name;
    if (session) {
      const choice = el("button", "session-choice", summary);
      choice.type = "button";
      choice.setAttribute("aria-pressed", String(chosen === item.id));
      choice.addEventListener("click", () => select(item.id));
      head.append(choice);
    } else head.append(el("strong", "", summary));
    head.append(badge(state, jobNames[state] || state));
    row.append(head);
    if (item.started || item.finished) {
      const timing = el("div", "run-timing");
      timing.append(el("time", "mono", `${when(item.started, stamp)} – ${when(item.finished, stamp)}`));
      const duration = !session && runDuration(item);
      if (duration) timing.append(el("strong", "run-duration", duration));
      row.append(timing);
    }
    const detail = session ? item.activity : item.detail;
    if (detail) row.append(el("span", "secondary", detail));
    list.append(row);
  }
  block.append(list);
  return block;
}

function makeAgentCard(id) {
  const card = el("article", "agent");
  const header = el("div", "agent-top");
  const toggle = el("button", "agent-toggle");
  toggle.type = "button";
  const controls = el("div", "actions");
  const body = el("div", "agent-body");
  const timeline = el("div", "timeline");
  const lists = el("div", "iterations");
  const remoteRuns = el("div", "remote-runs");
  const sessions = el("div", "agent-sessions");
  const view = new SessionView();
  const note = el("pre", "agent-note");
  lists.append(remoteRuns, view.node, sessions);
  body.append(timeline, lists, note);
  toggle.addEventListener("click", () => {
    if (opened.has(id)) opened.delete(id);
    else opened.add(id);
    updateAgent(cards.get(id), latest.agents.find((agent) => agent.id === id), latest);
  });
  header.append(toggle, controls);
  card.append(header, body);
  return { card, toggle, controls, body, timeline, remoteRuns, sessions, view, note };
}

function harnessName(profile) {
  return profile?.label || (profile?.harness ? profile.harness.toUpperCase() : "Codex");
}

function harnessLabel(profile) {
  const name = harnessName(profile);
  if (!profile?.available) return `${name} profile 未就绪`;
  const effort = profile.effort && profile.effort !== "default" ? ` · ${profile.effort.toUpperCase()}` : "";
  const prefix = profile.harness && profile.harness !== "codex" ? `${name} · ` : "";
  return `${prefix}${profile.model}${effort}`;
}

function updateAgent(nodes, agent, snapshot) {
  const { toggle, controls, body, timeline, remoteRuns, sessions, view, note } = nodes;
  const expanded = opened.has(agent.id);
  toggle.setAttribute("aria-expanded", String(expanded));
  toggle.replaceChildren(el("strong", "", agent.id));
  if (agent.leader) toggle.append(el("span", "leader", "Leader"));
  const profile = agent.harness || agent.codex;
  const hName = harnessName(profile);
  if (profile) toggle.append(el("span", "agent-meta", harnessLabel(profile)));
  const running = agent.experiments.filter((job) => job.status === "running").length;
  const queued = agent.experiments.filter((job) => job.status === "queued").length;
  const finished = agent.experiments.length - running - queued;
  controls.replaceChildren(el("span", "agent-meta", `${finished} 条历史 · ${queued} 排队`),
    badge(agent.active || running ? "running" : "idle", running ? "GPU 实验中" : agent.active ? `${hName} 运行中` : "空闲"));
  if (agent.configured) {
    if (agent.active) controls.append(action("停止", async (event) => {
      event.currentTarget.disabled = true;
      try {
        await mutate(`/api/agents/${encodeURIComponent(agent.id)}/stop`);
        await refresh();
      } catch (error) { showToast(error.message); }
    }));
    else {
      const start = action(`启动 ${hName}`, () => beginTask(agent.id), true);
      start.disabled = !profile?.available || !agent.workspace_ready;
      start.title = !agent.workspace_ready ? "缺少 Vanilla 工作目录" : "";
      controls.append(start);
    }
  }
  body.hidden = !expanded;
  if (!expanded) return;
  const runs = agent.experiments.filter((run) => run.started).map((run) => ({
    start: run.started, end: run.finished || snapshot.now, phase: "running", run_id: run.run_id, status: run.status,
  }));
  renderTrack(timeline, runs, snapshot, true);
  const experimentKey = JSON.stringify(agent.experiments);
  if (nodes.experimentKey !== experimentKey) {
    const scrollTop = remoteRuns.querySelector(".run-list")?.scrollTop ?? 0;
    remoteRuns.replaceChildren(compilationList("实验", agent.experiments));
    const list = remoteRuns.querySelector(".run-list");
    if (list) list.scrollTop = scrollTop;
    nodes.experimentKey = experimentKey;
  }
  const selected = agent.sessions.find((s) => s.id === selectedSessions.get(agent.id))
    || agent.sessions.find((s) => s.state === "running") || agent.sessions[0];
  sessions.replaceChildren(compilationList(`${hName} 迭代`, agent.sessions, true, selected?.id, (id) => {
    selectedSessions.set(agent.id, id);
    updateAgent(nodes, agent, snapshot);
  }));
  view.select(selected);
  note.hidden = !agent.note;
  note.textContent = agent.note || "";
}

function renderAgents(snapshot) {
  const container = $("agents");
  const harness = snapshot.harness || snapshot.codex;
  $("agent-summary").textContent = `${snapshot.agents.length} 个 agent · ${snapshot.agents.filter((agent) => agent.active).length} 个会话在运行`;
  const model = $("model-label");
  model.textContent = harness.available ? harness.profiles.map(harnessLabel).join(" / ") : "Agent harness 未就绪";
  for (const agent of snapshot.agents) {
    if (!cards.has(agent.id)) {
      const card = makeAgentCard(agent.id);
      cards.set(agent.id, card);
      container.append(card.card);
    }
    updateAgent(cards.get(agent.id), agent, snapshot);
  }
  for (const [id, entry] of cards) {
    if (!snapshot.agents.some((agent) => agent.id === id)) {
      entry.card.remove();
      cards.delete(id);
    }
  }
}

async function refresh() {
  clearTimeout(timer);
  const sequence = ++requestSequence;
  try {
    const response = await fetch(`/api/state?hours=${hours}`, { cache: "no-store" });
    if (!response.ok) throw new Error(`本地 API ${response.status}`);
    const snapshot = await response.json();
    if (sequence !== requestSequence) return;
    latest = snapshot;
    renderTeam(snapshot);
    renderHost(snapshot);
    renderGpu(snapshot);
    renderQueue(snapshot);
    renderAgents(snapshot);
  } catch (error) {
    $("connection").dataset.state = "offline";
    $("connection").querySelector("span").textContent = error.message;
  } finally {
    if (sequence === requestSequence) timer = setTimeout(refresh, 2000);
  }
}

document.querySelectorAll("[data-hours]").forEach((button) => button.addEventListener("click", () => {
  hours = Number(button.dataset.hours);
  document.querySelectorAll("[data-hours]").forEach((candidate) => candidate.setAttribute("aria-pressed", String(candidate === button)));
  $("timeline-detail").textContent = "选择时间段查看实验归属";
  refresh();
}));

$("close-dialog").addEventListener("click", () => $("task-dialog").close());
$("task-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = event.currentTarget.querySelector("[type=submit]");
  submit.disabled = true;
  try {
    await mutate(`/api/agents/${encodeURIComponent(targetAgent)}/start`, { task: $("task-text").value });
    opened.add(targetAgent);
    $("task-dialog").close();
    await refresh();
  } catch (error) {
    $("form-error").textContent = error.message;
  } finally {
    submit.disabled = false;
  }
});

refresh();
