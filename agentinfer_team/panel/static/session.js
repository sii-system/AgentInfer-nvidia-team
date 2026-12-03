async function fetchSessionPage(id, params) {
  const path = `/api/sessions/${encodeURIComponent(id)}/events?${new URLSearchParams(params)}`;
  let response = await fetch(path, { cache: "no-store" });
  if (response.status === 404 && location.port === "8765") {
    response = await fetch(`http://${location.hostname}:8767${path}`, { cache: "no-store" });
  }
  if (!response.ok) throw new Error(`会话详情暂不可用 (${response.status})`);
  return response.json();
}

function sessionEventNode(event) {
  if (["agent_message", "error", "goal"].includes(event.kind)) {
    const item = el("article", `transcript-message ${event.kind === "error" ? "transcript-error" : ""}`);
    const label = { error: "会话提示", goal: "Goal", agent_message: "Codex" }[event.kind];
    item.append(el("strong", "", label), el("p", "", event.text));
    return item;
  }
  const detail = el("details", "transcript-tool");
  const summary = el("summary");
  const heading = el("div", "transcript-tool-heading");
  heading.append(el("strong", "", event.title));
  if (event.command) heading.append(el("code", "transcript-command-preview", event.command));
  const executing = event.state === "in_progress";
  const failed = event.state === "failed" || (event.exit_code != null && event.exit_code !== 0);
  summary.append(heading, badge(executing ? "running" : failed ? "failed" : "completed",
    executing ? "执行中" : failed ? (event.exit_code == null ? "失败" : `退出 ${event.exit_code}`) : "完成"));
  detail.append(summary);
  if (event.command) detail.append(el("pre", "transcript-code", event.command));
  if (event.output) detail.append(el("pre", "transcript-code transcript-output", event.output));
  else detail.append(el("p", "secondary transcript-no-output", executing ? "等待工具结果" : "无文本输出"));
  return detail;
}

class SessionView {
  constructor() {
    this.node = el("section", "session-pane");
    const toolbar = el("header", "session-pane-head");
    toolbar.append(el("h3", "", "会话详情"));
    this.state = el("span", "secondary session-state");
    toolbar.append(this.state);
    this.task = el("details", "session-prompt");
    this.task.append(el("summary", "", "查看本轮任务"));
    this.prompt = el("p");
    this.task.append(this.prompt);
    this.olderButton = action("查看更早的消息", () => this.load(true));
    this.olderButton.classList.add("session-older");
    this.scroller = el("div", "session-transcript");
    this.scroller.tabIndex = 0;
    this.scroller.setAttribute("aria-label", "Codex 会话消息");
    this.items = el("div", "transcript-items");
    this.notice = el("p", "secondary session-notice");
    this.scroller.append(this.items, this.notice);
    this.node.append(toolbar, this.task, this.olderButton, this.scroller);
    this.clear();
  }

  clear() {
    this.session = null;
    this.events = new Map();
    this.next = null;
    this.older = null;
    this.request = null;
    this.caughtUp = false;
    this.items.replaceChildren();
    this.olderButton.hidden = true;
    this.task.hidden = true;
    this.task.open = false;
    this.state.textContent = "";
    this.notice.textContent = "暂无 Codex 会话";
  }

  select(session) {
    if (!session) {
      if (this.session) this.clear();
      return;
    }
    if (this.session?.id !== session.id) {
      this.clear();
      this.task.hidden = false;
      this.prompt.textContent = session.task;
      this.notice.textContent = "读取会话中…";
    }
    this.session = session;
    this.state.textContent = jobNames[session.state] || session.state;
    if (!this.caughtUp || session.state === "running") this.load(false);
  }

  async load(backward) {
    if (!this.session || this.request || (backward && !this.older)) return;
    const session = this.session;
    const first = this.next === null;
    const request = Symbol();
    this.request = request;
    this.olderButton.disabled = true;
    const params = backward ? { before: this.older } : first ? {} : { after: this.next };
    try {
      const page = await fetchSessionPage(session.id, params);
      if (this.request !== request) return;
      const scroll = this.scroller;
      const follow = first || scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 42;
      const oldHeight = scroll.scrollHeight;
      const fragment = document.createDocumentFragment();
      for (const event of page.events) {
        const known = this.events.get(event.key);
        if (known && known.offset >= event.offset) continue;
        const node = sessionEventNode(event);
        if (known) {
          if (known.node.open) node.open = true;
          known.node.replaceWith(node);
        } else fragment.append(node);
        this.events.set(event.key, { offset: event.offset, node });
      }
      if (backward) {
        this.items.prepend(fragment);
        this.older = page.start;
        scroll.scrollTop += scroll.scrollHeight - oldHeight;
      } else {
        this.items.append(fragment);
        this.next = page.next;
        if (first) this.older = page.start;
        this.caughtUp = session.state !== "running" && !page.more;
        if (follow) scroll.scrollTop = scroll.scrollHeight;
      }
      this.olderButton.hidden = !this.older;
      this.notice.textContent = this.events.size ? "" : session.state === "running" ? "等待工具调用或回复…" : "暂无会话消息";
    } catch (error) {
      if (this.request === request) this.notice.textContent = error.message;
    } finally {
      if (this.request === request) {
        this.request = null;
        this.olderButton.disabled = false;
      }
    }
  }
}
