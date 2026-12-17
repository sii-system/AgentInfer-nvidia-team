(() => {
  const chooser = document.getElementById("chat-pair");
  const history = document.getElementById("chat-history");
  const labels = { queued: "待投递", pending: "等待 Codex 接收", delivered: "已进入会话" };
  const clock = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium" });
  let selected = "";
  let version = "";
  let choices = "";

  function node(tag, text, classes) {
    const element = document.createElement(tag);
    element.textContent = text;
    if (classes) element.className = classes;
    return element;
  }

  function render(messages) {
    const nearEnd = history.scrollHeight - history.scrollTop - history.clientHeight < 45;
    const entries = messages.map((message) => {
      const item = node("article", "", "chat-entry");
      const header = node("header", "");
      header.append(node("strong", `${message.from} → ${message.to}`),
        node("time", clock.format(message.sent_at * 1000), "secondary"),
        node("span", labels[message.status] || message.status, "secondary"));
      item.append(header, node("p", message.text));
      return item;
    });
    history.replaceChildren(...(entries.length ? entries : [node("p", "暂无私聊消息", "secondary")]));
    if (nearEnd) history.scrollTop = history.scrollHeight;
  }

  chooser.addEventListener("change", () => {
    selected = chooser.value;
    version = "";
    history.replaceChildren(node("p", "读取聊天记录…", "secondary"));
  });

  async function refresh() {
    const requested = selected;
    const [first = "", second = ""] = requested.split(",");
    const query = new URLSearchParams({ first, second, version });
    try {
      const response = await fetch(`/api/messages?${query}`, {
        cache: "no-store", headers: { "x-control-pane": "1" },
      });
      if (!response.ok) throw new Error("读取聊天记录失败");
      const data = await response.json();
      if (requested !== selected) return;
      selected = data.selected[0] ? data.selected.join(",") : "";
      const options = JSON.stringify(data.conversations);
      if (choices !== options) {
        choices = options;
        chooser.replaceChildren(...data.conversations.map(([a, b]) => {
          const option = node("option", `${a} ↔ ${b}`);
          option.value = `${a},${b}`;
          return option;
        }));
        chooser.hidden = !data.conversations.length;
      }
      chooser.value = selected;
      version = data.version;
      if (data.messages) render(data.messages);
    } catch {
      if (!version) history.replaceChildren(node("p", "聊天记录暂不可用", "secondary"));
    } finally {
      setTimeout(refresh, 500);
    }
  }

  refresh();
})();
