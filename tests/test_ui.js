const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const html = fs.readFileSync(
  path.join(__dirname, "../assets/web/index.html"),
  "utf8",
);

assert.match(html, /浏览器工作台已经停用/);
assert.match(html, /Foolship 桌面应用/);
assert.match(html, /Codex/);
assert.ok(!/<form\b/i.test(html), "retired Hub page has no credential form");
assert.ok(!/password/i.test(html), "retired Hub page asks for no password");
assert.ok(
  !/<script\b/i.test(html),
  "retired Hub page executes no browser application code",
);

const account = fs.readFileSync(
  path.join(__dirname, "../assets/web/app/account-settings.js"),
  "utf8",
);
assert.match(account, /在另一台电脑上安装/);
assert.match(account, /ai-setup-prompt/);
assert.match(account, /复制给那台机器的 AI/);
for (const platform of ["linux", "windows", "macos"])
  assert.match(account, new RegExp(`\\[\\s*"${platform}"\\s*,`));
assert.match(account, /startsWith\("https:\/\/"\)/);

async function checkInterfaceLanguage() {
  const navLabel = {
    textContent: "设置",
    dataset: { en: "Settings", enTitle: "Settings", enLabel: "Settings" },
    attributes: { title: "设置", "aria-label": "设置" },
    getAttribute(name) {
      return this.attributes[name];
    },
    setAttribute(name, value) {
      this.attributes[name] = value;
    },
  };
  const document = {
    documentElement: {},
    querySelectorAll: () => [navLabel],
  };
  const navigator = { language: "zh-HK" };
  const context = vm.createContext({
    document,
    navigator,
    api: async (action, { preference }) => {
      assert.equal(action, "set-interface-language");
      return { preference, system_language: "zh-HK" };
    },
  });
  for (const script of ["i18n", "desktop-messages"]) {
    vm.runInContext(
      fs.readFileSync(
        path.join(__dirname, `../assets/web/app/${script}.js`),
        "utf8",
      ),
      context,
    );
  }
  context.applyInterfaceLanguage({
    preference: "system",
    system_language: "en-GB",
  });
  assert.equal(document.documentElement.lang, "en");
  assert.equal(navLabel.textContent, "Settings");
  assert.equal(navLabel.attributes["aria-label"], "Settings");
  assert.equal(context.t("首页", "Home"), "Home");
  assert.equal(context.localizeDesktopText("请先登录"), "Sign in first.");
  assert.equal(context.localizeDesktopText("原始日志"), "原始日志");
  await context.setInterfaceLanguage("zh-CN");
  assert.equal(context.interfaceLanguagePreference(), "zh-CN");
  assert.equal(document.documentElement.lang, "zh-CN");
  assert.equal(navLabel.textContent, "设置");
  assert.equal(navLabel.attributes.title, "设置");
  await context.setInterfaceLanguage("en");
  assert.equal(context.interfaceLocale(), "en");
  await context.setInterfaceLanguage("system");
  assert.equal(context.interfaceLocale(), "zh-CN");
  navigator.language = "en";
  context.applyInterfaceLanguage({ preference: "system" });
  assert.equal(context.interfaceLocale(), "en");
}

const project = fs.readFileSync(
  path.join(__dirname, "../assets/web/app/project.js"),
  "utf8",
);
const projectPanels = fs.readFileSync(
  path.join(__dirname, "../assets/web/app/project-panels.js"),
  "utf8",
);
const runtime = fs.readFileSync(
  path.join(__dirname, "../assets/web/app/runtime.js"),
  "utf8",
);
const dashboard = fs.readFileSync(
  path.join(__dirname, "../assets/web/app/dashboard.js"),
  "utf8",
);
assert.doesNotMatch(
  dashboard + project,
  /"employee-(?:create|configure|dispatch)"/,
);

function element(tag, style, text = "") {
  return {
    tag,
    tagName: tag.toUpperCase(),
    style,
    text,
    dataset: {},
    children: [],
    get textContent() {
      return this.text;
    },
    set textContent(value) {
      this.text = value;
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    removeChild(node) {
      this.children = this.children.filter((child) => child !== node);
    },
    replaceChildren(...nodes) {
      this.children = nodes;
    },
    setAttribute(name, value) {
      this[name] = value;
    },
    querySelectorAll(selector) {
      assert.equal(selector, "[data-project-live]");
      return this.children.flatMap((child) => [
        ...(Object.hasOwn(child, "data-project-live") ? [child] : []),
        ...(child.querySelectorAll?.(selector) || []),
      ]);
    },
  };
}

async function checkProjectAgentForms() {
  const server = "https://team.example";
  const view = {
    project: { id: "project-a" },
    server,
    workspaces: [],
    members: [],
  };
  const state = {
    project: "project-a",
    server,
    view,
    dash: {
      user: { id: "operator" },
      devices: [
        { node: "worker-a", name: "设备 A", server, last_seen: 1 },
        { node: "not-paired", name: "未接入", server },
        {
          node: "other-service",
          name: "其他服务",
          server: "https://else.example",
          last_seen: 1,
        },
      ],
    },
  };
  let actionBar;
  let modalBody;
  let fields;
  let modalTitle;
  let english = false;
  let workspaceCommand;
  const calls = [];
  let failWorkOnce = false;
  let permissionResult;
  const notifications = [];
  const copied = [];
  const jumped = [];
  const context = vm.createContext({
    S: state,
    t: (chinese, englishValue) => (english ? englishValue : chinese),
    interfaceLocale: () => "zh-CN",
    FoolshipDesktop: { render: {}, components: {}, events: {} },
    el: element,
    button: (label, click) => ({ label, click }),
    field: (parent, label, value = "", options) => {
      const input = { value, options };
      fields.set(label, input);
      parent.append(input);
      return input;
    },
    modal: (title, render) => {
      modalTitle = title;
      actionBar = element("footer");
      modalBody = element("main");
      fields = new Map();
      render(modalBody, actionBar);
    },
    closeModal() {},
    copyText: async (value) => copied.push(value),
    requestAnimationFrame: (fn) => fn(),
    document: {
      getElementById: (id) => ({
        scrollIntoView: () => jumped.push(id),
        focus() {},
      }),
    },
    note() {},
    notify: (...args) => notifications.push(args),
    deviceName: () => "设备 A",
    serviceName: (name) => name,
    refresh: async () => {},
    api: async (action, payload = {}) => {
      calls.push([action, JSON.parse(JSON.stringify(payload))]);
      if (action === "project-work" && failWorkOnce) {
        failWorkOnce = false;
        throw new Error("temporary failure");
      }
      if (action === "workspace-configure")
        return { pending: true, command: workspaceCommand };
      if (action === "workspace-command")
        return { id: payload.command_id, state: "applied" };
      if (action === "workspace-picker") return { path: "D:\\work" };
      if (action === "dashboard") return state.dash;
      if (action === "permission-decide") return permissionResult;
      if (action === "new-project") return { id: "project-new" };
      if (action === "project")
        return { ...view, workspaces: [{ node: "worker-a", status: "ready" }] };
      return {};
    },
  });
  vm.runInContext(projectPanels, context);
  vm.runInContext(project, context);
  function findIn(node, label) {
    if (node.label === label) return node;
    for (const child of node.children || []) {
      const found = findIn(child, label);
      if (found) return found;
    }
  }
  const findButton = (label) =>
    actionBar.children.find((item) => item.label === label);
  await context.openProjectAgentForm();
  const machine = fields.get("执行机器");
  assert.deepEqual(
    Array.from(machine.options, ([node]) => node),
    ["", "worker-a"],
  );
  machine.value = "worker-a";
  machine.onchange();
  fields.get("Agent 名称").value = "项目审阅员";
  fields.get("模型 ID").value = "deepseek-flash";
  const proxyMode = fields.get("模型请求代理");
  const proxyPort = fields.get("代理端口");
  assert.equal(proxyPort.disabled, true);
  assert.match(proxyPort.placeholder, /默认设置/);
  proxyMode.value = "custom";
  proxyMode.onchange();
  assert.equal(proxyPort.disabled, false);
  proxyPort.value = "7897";
  proxyMode.value = "direct";
  proxyMode.onchange();
  assert.equal(proxyPort.disabled, true);
  assert.equal(proxyPort.value, "");
  assert.match(proxyPort.placeholder, /直连/);
  proxyMode.value = "custom";
  proxyMode.onchange();
  assert.equal(proxyPort.value, "7897");
  proxyMode.value = "machine";
  proxyMode.onchange();
  const create = findButton("创建 Agent");
  assert.equal(create.disabled, true);
  await assert.rejects(create.click(), /工作目录/);
  assert.deepEqual(calls, []);
  await findIn(modalBody, "使用默认目录").click();
  assert.deepEqual(calls[0], [
    "workspace-configure",
    { project: "project-a", node: "worker-a", server },
  ]);
  assert.equal(create.disabled, true);
  await findIn(modalBody, "检查配置状态").click();
  assert.deepEqual(calls[1], ["project", { id: "project-a" }]);
  assert.equal(create.disabled, false);
  await findButton("创建 Agent").click();
  assert.deepEqual(calls[2], [
    "project-agent-create",
    {
      project: "project-a",
      node: "worker-a",
      name: "项目审阅员",
      model: "deepseek-flash",
      effort: "medium",
      enabled: true,
      stages: ["discuss", "review"],
      timeout: 600,
      strict_worktree: false,
      attachment_policy: "ask",
      network: { mode: "machine" },
    },
  ]);

  view.capabilities = ["agent_workspace_v1"];
  await context.openProjectAgentForm();
  const device = fields.get("执行机器");
  device.value = "worker-a";
  device.onchange();
  fields.get("Agent 名称").value = "独立 Agent";
  fields.get("模型 ID").value = "deepseek-flash";
  const folderMode = fields.get("工作目录");
  const newAgent = findButton("创建 Agent");
  assert.equal(newAgent.disabled, false);
  await newAgent.click();
  assert.equal(calls.pop()[1].workspace_mode, "dedicated");
  folderMode.value = "custom";
  folderMode.onchange();
  await assert.rejects(newAgent.click(), /绝对路径/);
  fields.get("执行机器上的绝对路径").value = "/srv/project-a";
  await newAgent.click();
  const custom = calls.pop()[1];
  assert.equal(custom.workspace_mode, "custom");
  assert.equal(custom.workspace_path, "/srv/project-a");
  folderMode.value = "shared";
  folderMode.onchange();
  assert.equal(newAgent.disabled, true);

  const agent = {
    id: "agent-a",
    name: "项目审阅员",
    node: "worker-a",
    project_agent_settings: {
      model: "project-model",
      stages: ["review"],
      timeout: 450,
    },
  };
  await context.openProjectAgentForm(agent);
  assert.equal(fields.has("执行机器"), false);
  assert.equal(fields.get("模型 ID").value, "project-model");
  fields.get("接收项目任务").value = "false";
  await findButton("保存设置").click();
  assert.equal(calls[3][0], "project-agent-configure");
  assert.equal(calls[3][1].agent_id, "agent-a");
  assert.equal(calls[3][1].enabled, false);
  assert.deepEqual(calls[3][1].stages, ["review"]);

  context.confirmPermissionRequest(
    "project-a",
    agent,
    { id: "grant-one", reason: "核对工作区外日志" },
    true,
  );
  assert.equal(calls.length, 4);
  await findButton("确认批准").click();
  assert.deepEqual(calls[4], [
    "permission-decide",
    { project: "project-a", request_id: "grant-one", approve: true },
  ]);

  context.editMcpApprovalPolicy("project-a", ["attachment"]);
  assert.deepEqual(
    modalBody.children.map((row) => row.children[0].checked),
    [false, true, false],
  );
  modalBody.children[0].children[0].checked = true;
  modalBody.children[1].children[0].checked = false;
  await findButton("保存审批权限").click();
  assert.deepEqual(calls[5], [
    "mcp-approval-policy",
    { project: "project-a", kinds: ["permission"] },
  ]);

  const oneOperation = {
    id: "native-approval-one",
    state: "pending",
    expires_at: Date.now() / 1000 + 60,
    operation: {
      kind: "command",
      command: 'Write-Output "<example>"',
      cwd: "D:\\work\\project-a",
      reason: "Verify a restricted command",
    },
  };
  context.confirmPermissionRequest("project-a", agent, oneOperation, true);
  assert.equal(modalTitle, "批准此操作");
  const details = modalBody.children.find((node) => node.tag === "dl");
  assert.ok(
    details.children.some(
      (node) => node.text === oneOperation.operation.command,
    ),
  );
  assert.ok(
    details.children.some((node) => node.text === oneOperation.operation.cwd),
  );
  await findButton("确认批准").click();
  assert.deepEqual(calls.at(-1), [
    "permission-decide",
    { project: "project-a", request_id: "native-approval-one", approve: true },
  ]);
  english = true;
  context.confirmPermissionRequest("project-a", agent, oneOperation, false);
  assert.equal(modalTitle, "Deny this operation");
  await findButton("Confirm denial").click();
  assert.equal(calls.at(-1)[1].approve, false);
  permissionResult = { state: "expired" };
  context.confirmPermissionRequest("project-a", agent, oneOperation, true);
  await findButton("Confirm approval").click();
  assert.deepEqual(notifications.at(-1), ["Request expired", true]);
  permissionResult = { state: "cancelled" };
  context.confirmPermissionRequest("project-a", agent, oneOperation, true);
  await findButton("Confirm approval").click();
  assert.deepEqual(notifications.at(-1), ["Request cancelled", true]);
  const scopedDetails = context.projectPermissionDetails({
    kind: "file",
    changes: ["D:\\work\\old.txt", "D:\\work\\new.txt"],
    network: { protocol: "https", host: "example.test" },
  });
  assert.deepEqual(
    scopedDetails.children.map((node) => node.text),
    [
      "Files",
      "D:\\work\\old.txt\nD:\\work\\new.txt",
      "Network destination",
      "https · example.test",
    ],
  );
  english = false;
  const previousModalTitle = modalTitle;
  context.confirmPermissionRequest(
    "project-a",
    agent,
    { ...oneOperation, state: "cancelled" },
    true,
  );
  assert.equal(modalTitle, previousModalTitle);

  const admin = { id: "agent-admin", name: "管理员小蓝" };
  const traceView = {
    project: { id: "project-a", admin_agent_id: admin.id },
    capabilities: ["addressed_wake_v1"],
    members: [admin, agent],
    conversations: [{ id: "group:project-a", title: "项目大群" }],
    messages: [{ id: 42, conversation_id: "group:project-a" }],
    tasks: [{ id: "task-parent", title: "上游任务" }],
  };
  const options = (v) =>
    JSON.parse(JSON.stringify(context.groupMentionOptions(v)));
  assert.deepEqual(options(traceView), [
    ["", "普通聊天"],
    [admin.id, "交给管理员 · @管理员小蓝"],
    [agent.id, "@项目审阅员"],
  ]);
  assert.deepEqual(options({ ...traceView, capabilities: [] })[0], [
    "",
    "默认由管理员回复",
  ]);

  state.chatSelection = new Map([["project-a", "group:project-a"]]);
  const traced = {
    id: "task-traced",
    agent_id: agent.id,
    trace: {
      source_message_id: 42,
      parent_task_id: "task-parent",
      agent_name: agent.name,
      node: "worker-a",
      node_name: "设备 A",
      delivery_conversation_id: "group:project-a",
    },
  };
  context.openProjectTaskTrace(traceView, traced);
  assert.equal(fields.get("任务编号").value, "task-traced");
  assert.equal(fields.get("任务编号").readOnly, true);
  assert.ok(
    modalBody.children.some((item) => item.text === "负责人 · 项目审阅员"),
  );
  assert.ok(
    modalBody.children.some((item) => item.text === "执行设备 · 设备 A"),
  );
  assert.ok(findIn(modalBody, "交付会话 · 项目大群"));
  await findIn(modalBody, "查看来源消息").click();
  assert.deepEqual(jumped, ["project-message-42"]);
  await findButton("复制任务编号").click();
  assert.deepEqual(copied, ["task-traced"]);

  context.openProjectTaskTrace(traceView, {
    ...traced,
    trace: {
      ...traced.trace,
      source_message_id: null,
      delivery_conversation_id: "private-unavailable",
    },
  });
  assert.equal(findIn(modalBody, "查看来源消息"), undefined);
  assert.ok(!JSON.stringify(modalBody).includes("private-unavailable"));
  findIn(modalBody, "查看上游任务").click();
  assert.equal(fields.get("任务编号").value, "task-parent");

  context.refreshProjectWork = async () => {};
  const workView = {
    ...traceView,
    members: [admin, agent],
  };
  const card = context.projectWorkCard(
    workView,
    "work",
    {
      id: "work-card-a",
      title: "发布候选版本",
      status: "delivered",
      revision: 3,
      agent: admin.id,
      instructions: "生成候选版本",
      acceptance: "测试全部通过",
      deliverable: "可安装包",
      deliveries: [
        { message_id: 103, summary: "构建 103 已完成" },
        { message_id: 104, summary: "构建 104 已完成" },
      ],
    },
    { event: "delivered", message: { id: 103 } },
  );
  assert.equal(card["data-work-id"], "work-card-a");
  assert.match(JSON.stringify(card), /项目工作/);
  assert.match(JSON.stringify(card), /项目工作 · 已交付/);
  assert.match(JSON.stringify(card), /发布候选版本/);
  assert.match(JSON.stringify(card), /状态 · 已交付/);
  assert.match(JSON.stringify(card), /版本 · v3/);
  assert.match(JSON.stringify(card), /负责人 · 管理员小蓝/);
  assert.match(JSON.stringify(card), /任务目标/);
  assert.match(JSON.stringify(card), /验收标准/);
  assert.match(JSON.stringify(card), /预期交付/);
  assert.match(JSON.stringify(card), /本次交付/);
  assert.match(JSON.stringify(card), /构建 103 已完成/);
  assert.doesNotMatch(JSON.stringify(card), /构建 104 已完成/);
  assert.ok(findIn(card, "查看详情"));

  const waiting = context.projectWorkCard(
    workView,
    "work",
    { id: "work-card-a", title: "发布候选版本", status: "waiting" },
    { event: "waiting", message: { body: "请确认发布分支" } },
  );
  assert.match(JSON.stringify(waiting), /等待答复/);
  assert.match(JSON.stringify(waiting), /请确认发布分支/);

  const activeTask = {
    id: "active-task",
    title: "运行发布检查",
    state: "running",
    agent_id: agent.id,
    wait_reason: "machine_approval",
  };
  const activeWork = {
    id: "active-work",
    title: "发布候选版本",
    status: "running",
    agent: agent.id,
    executions: [{ task_id: activeTask.id, state: "running" }],
  };
  const activeView = { ...workView, tasks: [activeTask] };
  const workCard = () =>
    context.projectWorkCard(activeView, "work", activeWork);
  const runEntry = () => context.projectRunEntry(activeView, activeTask);
  assert.match(JSON.stringify(workCard()), /状态 · 等待执行机器所有者审批/);
  assert.match(JSON.stringify(runEntry()), /等待执行机器所有者审批/);
  assert.doesNotMatch(JSON.stringify(runEntry()), /执行中/);
  context.openProjectTaskTrace(activeView, activeTask);
  assert.ok(
    modalBody.children.some(
      (item) => item.text === "状态 · 等待执行机器所有者审批",
    ),
  );
  context.openProjectWorkDetail(activeView, activeWork);
  assert.match(JSON.stringify(modalBody), /执行记录 · 等待执行机器所有者审批/);

  english = true;
  activeTask.wait_reason = "workspace_busy";
  assert.match(
    JSON.stringify(workCard()),
    /Waiting for the workspace to be available/,
  );
  assert.match(
    JSON.stringify(runEntry()),
    /Waiting for the workspace to be available/,
  );
  agent.online = false;
  assert.match(
    JSON.stringify(runEntry()),
    /Waiting for the device to come online/,
  );
  assert.doesNotMatch(
    JSON.stringify(runEntry()),
    /Running|Waiting for the workspace/,
  );
  activeTask.cancel_requested = true;
  assert.match(
    JSON.stringify(runEntry()),
    /Waiting for the receiver to cancel/,
  );
  activeTask.state = "failed";
  assert.match(JSON.stringify(runEntry()), /Failed/);
  assert.doesNotMatch(JSON.stringify(runEntry()), /Waiting/);
  delete agent.online;
  english = false;

  const staleCard = workCard();
  const staleRun = runEntry();
  const originalView = state.view;
  state.view = {
    ...activeView,
    tasks: [{ ...activeTask, title: "最新运行", state: "completed" }],
    work: {
      items: [{ ...activeWork, title: "最新交付", status: "delivered" }],
    },
  };
  findIn(staleCard, "查看详情").click();
  assert.equal(modalTitle, "最新交付");
  assert.match(JSON.stringify(modalBody), /状态 · 已交付/);
  findIn(staleRun, "运行详情").click();
  assert.equal(modalTitle, "最新运行");
  assert.match(JSON.stringify(modalBody), /状态 · 已完成/);
  context.openProjectRuns(activeView);
  assert.match(JSON.stringify(modalBody), /最新运行/);
  assert.match(JSON.stringify(modalBody), /已完成/);
  state.view = originalView;

  const draftCard = context.projectWorkCard(workView, "draft", {
    id: "draft-card-a",
    title: "发布草稿",
    status: "draft",
    revision: 2,
    agent: agent.id,
    instructions: "先核对变更",
  });
  assert.match(JSON.stringify(draftCard), /工作草稿/);
  assert.match(JSON.stringify(draftCard), /状态 · 草稿/);
  assert.ok(findIn(draftCard, "审阅并确认"));
  state.view = {
    ...workView,
    work: {
      drafts: [
        {
          id: "draft-card-a",
          title: "已确认的任务",
          status: "confirmed",
          can_edit: false,
        },
      ],
    },
  };
  findIn(draftCard, "审阅并确认").click();
  assert.equal(fields.get("标题").value, "已确认的任务");
  assert.equal(fields.get("标题").disabled, true);
  assert.equal(findButton("确认此版本"), undefined);
  state.view = originalView;

  context.openProjectWorkForm(workView, {
    conversation_id: "group:project-a",
    source_message_id: 42,
    task: { instructions: "检查这条消息" },
  });
  fields.get("标题").value = "核对发布清单";
  fields.get("负责人").value = admin.id;
  fields.get("验收标准").value = "清单完整";
  await findButton("创建").click();
  assert.equal(calls.at(-1)[0], "project-work");
  assert.equal(calls.at(-1)[1].action, "create");
  assert.equal(calls.at(-1)[1].agent, admin.id);
  assert.equal(calls.at(-1)[1].conversation_id, "group:project-a");
  assert.equal(calls.at(-1)[1].source_message_id, 42);
  assert.ok(calls.at(-1)[1].client_request_id);

  const draft = {
    id: "draft-a",
    revision: 7,
    title: "核对发布清单",
    instructions: "检查清单",
    agent: admin.id,
    stage: "implement",
    visibility: "group",
  };
  context.openProjectWorkForm(workView, { draft });
  fields.get("标题").value = "已修改但未保存";
  await assert.rejects(findButton("确认此版本").click(), /先保存新版本/);
  assert.notEqual(calls.at(-1)[1].action, "confirm");
  await findButton("保存新版本").click();
  assert.equal(calls.at(-1)[1].action, "revise");
  assert.equal(calls.at(-1)[1].draft_id, "draft-a");
  assert.equal(calls.at(-1)[1].revision, 7);

  context.openProjectWorkForm(workView, { draft });
  const confirm = findButton("确认此版本");
  failWorkOnce = true;
  await assert.rejects(confirm.click(), /temporary failure/);
  const retryId = calls.at(-1)[1].client_request_id;
  await confirm.click();
  assert.equal(calls.at(-1)[1].action, "confirm");
  assert.equal(calls.at(-1)[1].client_request_id, retryId);
  assert.deepEqual(
    { draft_id: calls.at(-1)[1].draft_id, revision: calls.at(-1)[1].revision },
    { draft_id: "draft-a", revision: 7 },
  );

  context.openProjectWorkDetail(workView, {
    id: "work-a",
    title: "发布工作",
    status: "delivered",
    revision: 4,
    agent: admin.id,
    instructions: "完成发布",
    deliverable: "发布包",
    acceptance: "检查通过",
    deliveries: [{ body: "已完成" }],
    inputs: [],
    executions: [],
  });
  findButton("修改范围").click();
  assert.equal(fields.get("负责人"), undefined);
  assert.equal(fields.get("阶段"), undefined);
  fields.get("交付物").value = "发布包和校验记录";
  await findButton("保存范围").click();
  assert.equal(calls.at(-1)[1].action, "update-scope");
  assert.equal(calls.at(-1)[1].work_id, "work-a");
  assert.equal(calls.at(-1)[1].revision, 4);
  assert.equal(calls.at(-1)[1].deliverable, "发布包和校验记录");
  assert.equal(calls.at(-1)[1].project, "project-a");

  context.openProjectWorkDetail(workView, {
    id: "work-a",
    title: "发布工作",
    status: "delivered",
    revision: 4,
    agent: admin.id,
    deliveries: [],
    inputs: [],
    executions: [],
  });
  await findButton("验收").click();
  assert.equal(calls.at(-1)[1].action, "accept");
  assert.equal(calls.at(-1)[1].work_id, "work-a");

  context.openProjectWorkForm(workView);
  fields.get("标题").value = "无消息来源的项目工作";
  fields.get("工作说明").value = "直接创建";
  fields.get("负责人").value = admin.id;
  await findButton("创建").click();
  assert.equal("source_message_id" in calls.at(-1)[1], false);
  assert.equal("conversation_id" in calls.at(-1)[1], false);

  view.capabilities = ["agent_workspace_v1", "project_workspace_v1"];
  view.workspaces = [{ node: "worker-a", status: "ready" }];
  await context.openProjectAgentForm();
  assert.equal(fields.get("工作目录").value, "shared");
  fields.get("执行机器").value = "worker-a";
  fields.get("执行机器").onchange();
  fields.get("Agent 名称").value = "默认目录 Agent";
  fields.get("模型 ID").value = "deepseek-flash";
  await findButton("创建 Agent").click();
  assert.equal(calls.at(-1)[0], "project-agent-create");
  assert.equal("workspace_mode" in calls.at(-1)[1], false);

  await context.openProjectAgentForm({
    ...agent,
    agent_workspace_mode: "custom",
  });
  assert.equal(fields.get("工作目录").value, "custom");
  await findButton("保存设置").click();
  assert.equal("workspace_mode" in calls.at(-1)[1], false);
  fields.get("工作目录").value = "shared";
  fields.get("工作目录").onchange();
  await findButton("保存设置").click();
  assert.equal(calls.at(-1)[1].workspace_mode, "shared");
  assert.equal("workspace_path" in calls.at(-1)[1], false);
  fields.get("工作目录").value = "custom";
  fields.get("工作目录").onchange();
  fields.get("执行机器上的绝对路径").value = "/srv/agent";
  await findButton("保存设置").click();
  assert.equal(calls.at(-1)[1].workspace_mode, "custom");
  assert.equal(calls.at(-1)[1].workspace_path, "/srv/agent");

  workspaceCommand = { id: "workspace-one", state: "queued" };
  context.openProjectWorkspaceSettings(view);
  assert.equal(modalTitle, "项目工作目录");
  fields.get("执行机器上的绝对路径").value = "/srv/team";
  await findButton("保存目录").click();
  assert.deepEqual(calls.at(-1), [
    "workspace-configure",
    {
      project: "project-a",
      node: "worker-a",
      server,
      workspace_path: "/srv/team",
    },
  ]);
  assert.equal(findButton("保存目录").hidden, true);
  await findIn(modalBody, "检查配置状态").click();
  assert.deepEqual(calls.at(-1), [
    "workspace-command",
    { command_id: "workspace-one", server },
  ]);
  assert.equal(findButton("保存目录").hidden, false);

  vm.runInContext(dashboard, context);
  context.openProject = async (id) => assert.equal(id, "project-new");
  state.dash.services = [
    { server, hosted_by_me: true, workspace_capable: true },
  ];
  state.dash.local_node = "local-worker";
  english = true;
  context.newProject();
  assert.equal(modalTitle, "New project");
  fields.get("Project name").value = "Source code";
  fields.get("Project name").oninput();
  assert.equal(findButton("Create and open").disabled, true);
  const picker = findIn(modalBody, "Choose folder");
  assert.equal(picker.hidden, false);
  await picker.click();
  assert.equal(fields.get("Absolute path on the device").value, "D:\\work");
  assert.equal(findButton("Create and open").disabled, false);
  fields.get("Collaboration service").value = server;
  fields.get("Collaboration service").onchange();
  assert.equal(fields.get("Device").value, "worker-a");
  assert.equal(fields.get("Absolute path on the device").value, "");
  assert.equal(findIn(modalBody, "Choose folder").hidden, true);
  await assert.rejects(findButton("Create and open").click(), /absolute path/);
  fields.get("Absolute path on the device").value = "/srv/new-project";
  fields.get("Absolute path on the device").oninput();
  await findButton("Create and open").click();
  assert.deepEqual(calls.at(-2), [
    "new-project",
    {
      name: "Source code",
      server,
      node: "worker-a",
      workspace_path: "/srv/new-project",
    },
  ]);
}

async function checkProjectLiveStatus() {
  const agent = { id: "agent", owner_id: "operator", name: "Agent" },
    task = { id: "task", agent_id: agent.id, state: "running" },
    work = {
      id: "work",
      status: "running",
      agent_id: agent.id,
      executions: [{ task_id: task.id }],
    },
    message = {
      id: 1,
      permission_request: {
        id: "approval",
        state: "pending",
        agent_id: agent.id,
        operation: { kind: "command", command: "Get-Location" },
      },
    },
    view = {
      project: { id: "project" },
      capabilities: ["conversation_privacy_v2"],
      members: [agent],
      tasks: [task],
      work: { items: [work] },
      messages: [message],
    },
    draft = { body: "保留正在输入的内容" },
    state = {
      page: "project",
      project: view.project.id,
      dash: { user: { id: agent.owner_id } },
      view: JSON.parse(JSON.stringify(view)),
      drafts: new Map([["project:group", draft]]),
    },
    nodes = new Map(),
    byId = (id) => {
      if (!nodes.has(id)) nodes.set(id, element("div"));
      return nodes.get(id);
    },
    composer = Object.assign(element("textarea"), {
      value: draft.body,
      selectionStart: 2,
      selectionEnd: 5,
    }),
    document = { activeElement: composer, addEventListener() {} };
  let modalOpen = false;
  let rebuilds = 0;
  let english = false;
  byId("content").dataset.projectId = view.project.id;
  byId("modalWrap").classList = { contains: () => !modalOpen };
  const context = vm.createContext({
    S: state,
    $: byId,
    document,
    t: (chinese, englishValue) => (english ? englishValue : chinese),
    FoolshipDesktop: { render: {}, components: {}, events: {} },
    window: { addEventListener() {} },
    el: element,
    button: (label, click) => ({ label, click }),
    api: async (action) => {
      if (action === "project") return JSON.parse(JSON.stringify(view));
      assert.equal(action, "dashboard");
      return state.dash;
    },
    setInterval() {},
    applyInterfaceLanguage() {},
    requestAppClose() {},
    renderAccount() {},
    closeModal() {},
    handleModalKeyboard() {},
    updateProfile() {},
    notify: (error) => assert.fail(error),
    quitDialog: null,
    polling: false,
  });
  for (const script of [projectPanels, project, runtime])
    vm.runInContext(script, context);
  context.renderProject = () => rebuilds++;
  const card = context.projectWorkCard(view, "work", work, { compact: true });
  const run = context.projectRunEntry(view, task, true);
  const permission = context.projectPermissionCard(
    view.project.id,
    message,
    agent,
    false,
  );
  const status = card.querySelectorAll("[data-project-live]")[0];
  const runStatus = run.querySelectorAll("[data-project-live]")[0];
  const decisions = permission.children.at(-1);
  const currentButton = decisions.children[0];
  const inspector = element("aside");
  inspector.scrollTop = 83;
  inspector.append(card, run);
  byId("content").append(inspector, permission, composer);

  task.wait_reason = "machine_approval";
  await context.refresh();
  assert.equal(status.textContent, "状态 · 等待执行机器所有者审批");
  assert.match(runStatus.textContent, /等待执行机器所有者审批/);
  assert.equal(decisions.children[0], currentButton);
  assert.equal(rebuilds, 0);
  assert.equal(state.dirty, true);

  task.wait_reason = "approval_delivery";
  message.permission_request.state = "approved";
  english = true;
  await context.refresh(true);
  assert.equal(
    status.textContent,
    "Status · Waiting for receiver confirmation",
  );
  assert.equal(
    permission.children[0].textContent,
    "Approved · Waiting for receiver confirmation",
  );
  assert.equal(permission.children.includes(decisions), false);
  assert.equal(document.activeElement, composer);
  assert.equal(composer.value, draft.body);
  assert.deepEqual([composer.selectionStart, composer.selectionEnd], [2, 5]);
  assert.equal(state.drafts.get("project:group"), draft);
  assert.equal(inspector.scrollTop, 83);

  modalOpen = true;
  const modalField = element("input");
  byId("modalBody").append(modalField);
  const modalStatus = context.projectWorkStatusElement(
    view,
    work,
    false,
    "div",
    "setting-row",
  );
  byId("modalBody").append(modalStatus);
  document.activeElement = modalField;
  task.state = "completed";
  work.status = "delivered";
  for (const [requestState, label] of [
    ["delivered", "Approval delivered to the executor"],
    ["unconfirmed", "Approved · Delivery unconfirmed"],
    ["denied", "Request denied"],
    ["cancelled", "Request cancelled"],
    ["expired", "Request expired"],
  ]) {
    message.permission_request.state = requestState;
    await context.refresh();
    assert.equal(permission.children[0].textContent, label);
  }
  assert.equal(status.textContent, "Status · Delivered");
  assert.equal(modalStatus.textContent, "Status · Delivered");
  assert.equal(document.activeElement, modalField);
  assert.equal(rebuilds, 0);
  modalOpen = false;
  document.activeElement = element("body");
  await context.refresh();
  assert.equal(rebuilds, 1);
  assert.equal(state.dirty, false);
}

Promise.all([
  checkInterfaceLanguage(),
  checkProjectAgentForms(),
  checkProjectLiveStatus(),
]).then(
  () =>
    console.log("UI language, project Agent, and live status checks passed"),
  (error) => {
    console.error(error);
    process.exitCode = 1;
  },
);
