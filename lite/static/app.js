"use strict";

const byId = (name) => document.getElementById(name);
let csrf = "";
async function request(path, data) {
  let response;
  try {
    response = await fetch(path, data === undefined ? {} : {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf},
      body: JSON.stringify(data),
    });
  } catch {
    throw new Error("连接失败，请检查 SSH 隧道后重试。");
  }
  if (response.status === 401 && path !== "/api/login") {
    location.reload();
    throw new Error("登录已过期，请重新登录。");
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "请求失败，请重试。");
  return result;
}

async function submit(button, errorBox, action) {
  button.disabled = true;
  errorBox.textContent = "";
  try {
    await action();
  } catch (error) {
    errorBox.hidden = false;
    errorBox.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function login() {
  const form = byId("login-form");
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submit(form.querySelector("button"), byId("login-error"), async () => {
      await request("/api/login", Object.fromEntries(new FormData(form)));
      location.reload();
    });
  });
}

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

function setup() {
  const week = ["一", "二", "三", "四", "五", "六", "日"];
  const states = {ok: "已检查", running: "正在检查", queued: "已排队", retry: "等待重试", error: "检查失败", idle: "待检查"};
  const dialog = byId("task-dialog");
  const form = byId("task-form");
  const settingsForm = byId("settings-form");
  const saveSettings = settingsForm.querySelector('[type="submit"]');
  const checkCookie = byId("check-cookie");
  const cookieResult = byId("cookie-check-result");
  const confirmation = byId("delete-dialog");
  const notice = byId("notice");
  let settingsDirty = false;
  let generation = 0;
  let tasksRendered = null;
  let deleteId;
  let hasCookie = false;
  let checkingCookie = false;
  let cookieRevision = 0;

  function updateCheckButton() {
    checkCookie.disabled = !hasCookie || checkingCookie || Boolean(settingsForm.elements.cookie.value);
  }

  function announce(message) {
    notice.textContent = message;
    notice.hidden = !message;
  }
  function tab() {
    const settings = location.hash === "#settings";
    byId("settings").hidden = !settings;
    byId("subscriptions").hidden = settings;
    byId(settings ? "nav-settings" : "nav-subscriptions").setAttribute("aria-current", "page");
    byId(settings ? "nav-subscriptions" : "nav-settings").removeAttribute("aria-current");
  }
  function editor(task) {
    form.reset();
    byId("task-error").textContent = "";
    byId("task-title").textContent = task ? "编辑订阅" : "添加订阅";
    byId("delete-task").hidden = !task;
    for (const key of ["id", "name", "share_url", "dest_path", "enddate"]) {
      form.elements[key].value = task?.[key] || "";
    }
    form.elements.start_episode.value = task?.start_episode ?? 0;
    form.elements.enabled.checked = task?.enabled ?? true;
    for (const box of byId("days").querySelectorAll("input")) {
      box.checked = !task || task.weekdays.includes(Number(box.value));
    }
    dialog.showModal();
    form.elements.name.focus();
  }
  function taskRow(task) {
    const row = element("article", "task");
    const info = element("div", "task-info");
    const title = element("h2", "task-name", task.name);
    const days = task.weekdays.length === 7 ? "每天" : "周" + task.weekdays.map(d => week[d - 1]).join("、");
    const episodes = task.start_episode ? "第 " + task.start_episode + " 集起" : "全部集数";
    const meta = element("div", "task-meta");
    meta.append(element("span", "", days), element("span", "", episodes));
    if (task.enddate) meta.append(element("span", "", "至 " + task.enddate));
    info.append(title, meta, element("p", "directory", task.dest_path));
    if (task.issue) info.append(element("p", "issue", task.issue));

    const recent = element("div", "recent");
    const run = task.last_run || {};
    const state = Object.prototype.hasOwnProperty.call(states, run.state) ? run.state : "idle";
    const stateText = !task.enabled && state === "idle" ? "已暂停" : states[state];
    recent.append(element("span", "state " + state, stateText));
    if (!task.enabled && state !== "idle") recent.append(element("span", "paused", "自动检查已暂停"));
    if (run.at) recent.append(element("span", "run-time", run.at));
    if (run.summary) recent.append(element("p", "run-summary", run.summary));

    const actions = element("div", "row-actions");
    const edit = element("button", "secondary", "编辑");
    edit.type = "button";
    edit.setAttribute("aria-label", "编辑「" + task.name + "」");
    edit.addEventListener("click", () => editor(task));
    const runLabel = state === "error" || state === "retry" ? "立即重试" : "立即检查";
    const check = element("button", "secondary", runLabel);
    check.type = "button";
    check.disabled = state === "running" || state === "queued";
    check.setAttribute("aria-label", runLabel + "「" + task.name + "」");
    check.addEventListener("click", () => submit(check, notice, async () => {
      await request("/api/run", {id: task.id});
      announce("「" + task.name + "」已加入检查队列。");
      await refresh();
    }));
    actions.append(edit, check);
    row.append(info, recent, actions);
    return row;
  }
  function render(data) {
    const s = data.settings;
    const list = byId("task-list");
    if (tasksRendered !== JSON.stringify(data.tasks)) {
      tasksRendered = JSON.stringify(data.tasks);
      list.replaceChildren(...data.tasks.map(taskRow));
      if (!data.tasks.length) {
        list.append(element("p", "empty", "还没有订阅。添加第一部番剧，设置分享链接和转存目录。"));
      }
    }
    byId("schedule-summary").textContent = [
      data.tasks.length + " 个订阅",
      s.window_start + "–" + s.window_end + "（" + s.timezone + "）",
      "每 " + s.interval_minutes + " 分钟检查",
      data.status.running ? "正在检查" : "",
    ].filter(Boolean).join("　");
    const alerts = data.status.alerts || [];
    byId("issues").hidden = !alerts.length;
    byId("alert-list").replaceChildren(...alerts.map(alert => {
      const item = element("li");
      item.append(element("time", "", alert.at), element("span", "", alert.message));
      return item;
    }));
    const runs = data.status.runs || [];
    byId("history").hidden = !runs.length;
    byId("history-list").replaceChildren(...runs.map(run => {
      const item = element("li");
      item.append(element("time", "", run.at), element("strong", "", run.name), element("span", "", run.summary));
      return item;
    }));
    if (!settingsDirty) {
      for (const key of ["window_start", "window_end", "interval_minutes"]) {
        settingsForm.elements[key].value = s[key];
      }
    }
    byId("timezone").textContent = "所有订阅共用此时段。时区为 " + s.timezone + "。";
    byId("cookie-status").textContent = s.cookie_set ? "已配置。留空可继续使用当前 Cookie。" : "尚未配置。请填写夸克网盘的 Cookie。";
    hasCookie = s.cookie_set;
    updateCheckButton();
  }
  async function refresh() {
    const current = ++generation;
    try {
      const data = await request("/api/state");
      if (current !== generation) return;
      csrf = data.csrf;
      render(data);
      byId("add-task").disabled = false;
      saveSettings.disabled = false;
    } catch (error) {
      if (current === generation) announce(error.message);
    }
  }
  window.addEventListener("hashchange", tab);
  tab();
  for (let i = 0; i < week.length; i++) {
    const label = element("label", "day");
    const box = element("input");
    box.type = "checkbox";
    box.name = "weekdays";
    box.value = String(i + 1);
    label.append(box, document.createTextNode("周" + week[i]));
    byId("days").append(label);
  }
  byId("add-task").disabled = true;
  byId("add-task").addEventListener("click", () => editor(null));
  for (const close of dialog.querySelectorAll("[data-close]")) close.addEventListener("click", () => dialog.close());
  form.addEventListener("submit", event => {
    event.preventDefault();
    const values = new FormData(form);
    const task = Object.fromEntries(values);
    task.weekdays = values.getAll("weekdays").map(Number);
    if (!task.weekdays.length) {
      byId("task-error").textContent = "请至少选择一个检查日期。";
      return;
    }
    if (!task.id) delete task.id;
    task.enabled = form.elements.enabled.checked;
    task.start_episode = Number(task.start_episode);
    submit(form.querySelector('[type="submit"]'), byId("task-error"), async () => {
      await request("/api/task", task);
      dialog.close();
      announce("订阅已保存。");
      await refresh();
    });
  });
  byId("delete-task").addEventListener("click", () => {
    deleteId = form.elements.id.value;
    byId("delete-description").textContent = "将停止检查「" + form.elements.name.value + "」。已转存的文件会保留在网盘中。";
    byId("delete-error").textContent = "";
    confirmation.showModal();
    byId("cancel-delete").focus();
  });
  byId("cancel-delete").addEventListener("click", () => confirmation.close());
  byId("confirm-delete").addEventListener("click", () => submit(byId("confirm-delete"), byId("delete-error"), async () => {
    await request("/api/delete", {id: deleteId});
    confirmation.close();
    dialog.close();
    announce("订阅已删除。");
    await refresh();
  }));
  saveSettings.disabled = true;
  checkCookie.addEventListener("click", async () => {
    const revision = cookieRevision;
    checkingCookie = true;
    updateCheckButton();
    cookieResult.textContent = "正在向夸克验证登录状态…";
    try {
      const {status} = await request("/api/check-cookie", {});
      const messages = {
        valid: "Cookie 有效，已成功访问你的网盘。",
        invalid: "Cookie 已失效，请重新登录夸克并更新 Cookie。",
        missing: "尚未保存 Cookie。",
        unknown: "暂时无法确认登录状态，请稍后再试。",
      };
      if (revision === cookieRevision) cookieResult.textContent = messages[status] || messages.unknown;
    } catch (error) {
      if (revision === cookieRevision) cookieResult.textContent = error.message;
    } finally {
      checkingCookie = false;
      updateCheckButton();
    }
  });
  settingsForm.elements.cookie.addEventListener("input", () => {
    cookieRevision++;
    cookieResult.textContent = settingsForm.elements.cookie.value ? "保存新 Cookie 后即可检查。" : "";
    updateCheckButton();
  });
  settingsForm.addEventListener("input", () => { settingsDirty = true; });
  settingsForm.addEventListener("submit", event => {
    event.preventDefault();
    submit(saveSettings, byId("settings-error"), async () => {
      const settings = Object.fromEntries(new FormData(settingsForm));
      settings.interval_minutes = Number(settings.interval_minutes);
      if (!settings.cookie) delete settings.cookie;
      await request("/api/settings", settings);
      if (settings.cookie) {
        cookieRevision++;
        cookieResult.textContent = "";
      }
      settingsForm.elements.cookie.value = "";
      settingsDirty = false;
      announce("设置已保存。");
      await refresh();
    });
  });
  byId("logout").addEventListener("click", () => submit(byId("logout"), notice, async () => {
    await request("/api/logout", {});
    location.replace("/");
  }));
  refresh();
  window.setInterval(() => {
    if (!document.hidden && !dialog.open && !settingsDirty) refresh();
  }, 15000);
}

if (byId("login-form")) login();
else setup();
