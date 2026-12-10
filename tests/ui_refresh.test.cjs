const assert = require("node:assert/strict");
const {test} = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../src/lab_ui/static/app.js"), "utf8");
const html = fs.readFileSync(path.join(__dirname, "../src/lab_ui/static/index.html"), "utf8");
const sectionIds = [...html.matchAll(/<section id="([^"]+)" data-page/g)].map(match => match[1]);
const navigation = html.match(/<nav class="sidebar"[^>]*>([\s\S]*?)<\/nav>/)[1];
const navigationIds = [...navigation.matchAll(/href="#([^"]+)"/g)].map(match => match[1]);
const inventory = [{
  name: "web-01", segment: "web", status: "Running", instance_status: "Running",
  ip: "10.0.0.1", blueprint: "ubuntu-server", distro: "Ubuntu",
  desktop: "No", ready: true, import_phase: "Succeeded", rdp: false
}];
const healthy = {
  outer: {name: "outer", exists: true, state: "running", ip: "192.0.2.1"},
  ssh: true, cluster: [{name: "K3s service", ok: true}, {name: "KubeVirt API/webhook", ok: true}]
};
const success = data => ({ok: true, status: 200, json: async () => data});
const failure = detail => ({
  ok: false, status: 504, text: async () => JSON.stringify({detail})
});

async function dashboard(overrides = new Map(), initialHash = "") {
  const elements = new Map();
  function element(selector) {
    if (!elements.has(selector)) elements.set(selector, {
      id: selector.slice(1), attributes: {},
      hidden: false,
      innerHTML: "", textContent: "", value: "", open: false,
      listeners: {}, children: [],
      addEventListener(type, callback) { this.listeners[type] = callback; },
      replaceChildren() { this.children = []; },
      appendChild(child) { this.children.push(child); },
      get firstElementChild() { return this.children[0]; },
      scrollIntoView() {}, focus() {},
      showModal() { this.open = true; },
      close() { this.open = false; this.listeners.close?.(); },
      getAttribute(name) { return this.attributes[name]; },
      setAttribute(name, value) { this.attributes[name] = value; },
      removeAttribute(name) { delete this.attributes[name]; },
      querySelector() { return this.open ? {} : null; }
    });
    return elements.get(selector);
  }
  const defaults = {
    "/api/vms": inventory,
    "/api/health": healthy,
    "/api/account": {username: "lab"},
    "/api/blueprints": [],
    "/api/definitions": {vms: [], revision: "r1"},
    "/api/host/resources": {name: "outer", state: "running", memory_gib: 32, disk_gib: 150}
  };
  const calls = [];
  const links = navigationIds.map(id => {
    const link = element(`link-${id}`);
    link.setAttribute("href", `#${id}`);
    return link;
  });
  const events = new Map();
  let hash = initialHash;
  const context = vm.createContext({
    document: {
      querySelector: element, createElement: () => ({}),
      querySelectorAll: selector => selector === "[data-page]"
        ? sectionIds.map(id => element(`#${id}`)) : links
    },
    location: {
      get hash() { return hash; },
      set hash(value) { hash = value.startsWith("#") ? value : `#${value}`; }
    },
    addEventListener: (type, callback) => events.set(type, callback),
    URLSearchParams,
    console,
    setInterval() {},
    fetch: async (url, options) => {
      calls.push(url);
      return overrides.has(url) ? overrides.get(url)(options) : success(defaults[url]);
    }
  });
  vm.runInContext(source, context);
  await new Promise(setImmediate);
  return {
    context, element, overrides, calls, links,
    navigate(hash) { context.location.hash = hash; events.get("hashchange")(); }
  };
}

test("sidebar supports section URLs and preserves edits when switching", async () => {
  const {element, calls, links, navigate} = await dashboard(new Map(), "#blueprints");
  assert.deepEqual(navigationIds, [
    "virtual-machines", "microsegmentation", "blueprints", "host-resources", "health-checks"
  ]);
  assert.deepEqual([...sectionIds].sort(), [...navigationIds].sort());
  assert.equal(element("#blueprints").hidden, false);
  assert.equal(element("#virtual-machines").hidden, true);
  element("#blueprint-template").value = "unsaved template";
  const count = calls.length;
  for (const id of sectionIds) {
    navigate(`#${id}`);
    assert.deepEqual(sectionIds.filter(key => !element(`#${key}`).hidden), [id]);
    assert.deepEqual(links.filter(link => link.getAttribute("aria-current") === "page")
      .map(link => link.getAttribute("href")), [`#${id}`]);
  }
  navigate("#blueprints");
  assert.equal(element("#blueprint-template").value, "unsaved template");
  assert.equal(calls.length, count);
  navigate("#unknown-section");
  assert.equal(element("#virtual-machines").hidden, false);
});

test("VM edit button opens its definition in a popup without switching sections", async () => {
  const {context, element} = await dashboard(new Map([
    ["/api/definitions", () => success({
      vms: [{
        name: "web-01", blueprint: "test", segment: "web", ports: [22], run: false,
        size: {vcpus: 2, memory_gib: 2, disk_gib: 10}, rdp: null
      }], revision: "r1"
    })]
  ]));
  assert.match(element("#vms").innerHTML, /aria-label="Edit VM web-01">Edit<\/button>/);
  await element("#vms").listeners.click({
    target: {closest: selector => selector === "button[data-edit-definition]"
      ? {dataset: {editDefinition: "web-01"}} : null}
  });
  assert.equal(context.location.hash, "");
  assert.equal(element("#virtual-machines").hidden, false);
  assert.equal(element("#definition-editor").open, true);
  assert.equal(element("#definition-name").value, "web-01");
  assert.equal(element("#definition-editor-title").textContent, "Edit VM: web-01");
});

const blueprint = {
  name: "ubuntu", os: "ubuntu-24.04", user: "labadmin",
  image_url: "https://example.test/ubuntu.img", image_sha256: "a".repeat(64),
  user_data_template: "#cloud-config\nhostname: {hostname}\n", revision: "bp1"
};
const definition = {
  name: "existing", blueprint: "ubuntu", segment: "web", ports: [22], run: false,
  size: {vcpus: 2, memory_gib: 2, disk_gib: 10}, rdp: null
};
const editorData = () => new Map([
  ["/api/blueprints", () => success([blueprint])],
  ["/api/definitions", () => success({vms: [definition], revision: "r1"})]
]);

test("VM table joins saved and live records and keeps unmatched VMs actionable", async () => {
  const overrides = editorData();
  overrides.set("/api/definitions", () => success({
    vms: [{...definition, name: "web-01", segment: "saved-web"}, definition], revision: "r1"
  }));
  overrides.set("/api/vms", () => success([inventory[0], {...inventory[0], name: "live-only"}]));
  const {context, element} = await dashboard(overrides);
  const rows = () => [...element("#vms").innerHTML.matchAll(/<tr><td>(.*?)<\/td>([\s\S]*?)<\/tr>/g)]
    .map(([, name, cells]) => [name, cells]);
  const initial = rows();
  assert.deepEqual(initial.map(([name]) => name), ["existing", "live-only", "web-01"]);
  const [saved, live, both] = initial.map(([, cells]) => cells);
  assert.match(saved, /Not deployed/);
  assert.match(saved, /data-apply-definition="existing"/);
  assert.doesNotMatch(saved, /onclick=/);
  assert.match(live, /No saved definition/);
  assert.match(live, /onclick="act\('live-only','stop'\)"/);
  assert.doesNotMatch(live, /data-(edit|apply)-definition/);
  assert.match(both, /Saved: saved-web/);
  assert.match(both, /2 vCPU<br>2 GiB RAM<br>10 GiB disk/);
  assert.match(both, /data-edit-definition="web-01"/);
  assert.match(both, /onclick="act\('web-01','stop'\)"/);

  overrides.set("/api/vms", () => failure("cluster offline"));
  await context.load();
  assert.match(rows()[0][1], /Unknown/);
  assert.match(rows()[0][1], /data-apply-definition="existing"/);
  assert.match(element("#vms-refresh-error").textContent, /Showing last successfully loaded data/);
});

test("blueprint table separates Add from Edit and Cancel does not write", async () => {
  const {context, element, calls, overrides} = await dashboard(editorData());
  assert.equal(element("#blueprint-editor").open, false);
  assert.match(element("#blueprint-rows").innerHTML, /data-edit-blueprint="ubuntu"/);
  context.showBlueprint("ubuntu");
  assert.equal(element("#blueprint-editor-title").textContent, "Edit blueprint: ubuntu");
  assert.equal(element("#blueprint-name").readOnly, true);
  assert.equal(element("#blueprint-editor").open, true);
  element("#blueprint-cancel").listeners.click();
  element("#blueprint-new").listeners.click();
  assert.equal(element("#blueprint-editor-title").textContent, "Add blueprint");
  assert.equal(element("#blueprint-name").value, "");
  assert.equal(element("#blueprint-name").readOnly, false);
  const before = calls.length;
  element("#blueprint-cancel").listeners.click();
  assert.equal(element("#blueprint-editor").open, false);
  assert.equal(calls.length, before);
  element("#blueprint-new").listeners.click();
  element("#blueprint-name").value = "new-blueprint";
  element("#blueprint-url").value = blueprint.image_url;
  element("#blueprint-sha").value = blueprint.image_sha256;
  element("#blueprint-os").value = blueprint.os;
  let payload;
  overrides.set("/api/blueprints/new-blueprint", options => {
    assert.equal(options.method, "PUT");
    payload = JSON.parse(options.body);
    return success({...payload, revision: "bp2"});
  });
  await element("#blueprint-form").listeners.submit({preventDefault() {}});
  assert.equal(payload.revision, null);
  assert.equal(element("#blueprint-editor").open, false);
  assert.match(element("#blueprint-rows").innerHTML, /data-edit-blueprint="ubuntu"/);
  assert.match(element("#blueprint-rows").innerHTML, /data-edit-blueprint="new-blueprint"/);
});

test("Add VM starts a blank definition requiring a blueprint and does not apply it", async () => {
  const {context, element, calls, overrides} = await dashboard(editorData());
  assert.equal(element("#definition-editor").open, false);
  assert.match(element("#vms").innerHTML, /data-edit-definition="existing"/);
  context.showDefinition("existing");
  assert.equal(element("#definition-name").readOnly, true);
  element("#definition-cancel").listeners.click();
  element("#definition-new").listeners.click();
  assert.equal(element("#definition-editor-title").textContent, "Add VM from blueprint");
  assert.equal(element("#definition-name").value, "");
  assert.equal(element("#definition-name").readOnly, false);
  assert.equal(element("#definition-blueprint").value, "");
  assert.equal(element("#definition-blueprint").firstElementChild.textContent, "Choose a blueprint...");
  element("#definition-name").value = "new-vm";
  element("#definition-blueprint").value = "ubuntu";
  element("#definition-segment").value = "web";
  let payload;
  overrides.set("/api/definitions/vms/new-vm", options => {
    payload = JSON.parse(options.body);
    return success({vms: [definition, payload], revision: "r2"});
  });
  await element("#definition-form").listeners.submit({preventDefault() {}});
  assert.equal(payload.original_name, null);
  assert.equal(payload.blueprint, "ubuntu");
  assert.equal(payload.revision, "r1");
  assert.equal(element("#definition-editor").open, false);
  assert.match(element("#vms").innerHTML, /data-edit-definition="existing"/);
  assert.match(element("#vms").innerHTML, /data-apply-definition="new-vm"/);
  assert.equal(calls.some(url => url.endsWith("/apply")), false);
});

test("creating a VM is disabled until a blueprint exists", async () => {
  const {element} = await dashboard();
  assert.equal(element("#definition-new").disabled, true);
  assert.match(element("#definition-create-hint").textContent, /Add a blueprint/);
});

test("refreshing tables does not discard another open editor or its revision", async () => {
  const {context, element, overrides} = await dashboard(editorData());
  context.showDefinition("existing");
  element("#definition-memory").value = "8";
  overrides.set("/api/definitions", () => success({vms: [definition], revision: "external-change"}));
  await context.loadConfiguration();
  assert.equal(element("#definition-memory").value, "8");
  let payload;
  overrides.set("/api/definitions/vms/existing", options => {
    payload = JSON.parse(options.body);
    return failure("configuration changed");
  });
  await element("#definition-form").listeners.submit({preventDefault() {}});
  assert.equal(payload.revision, "r1");
  assert.equal(payload.original_name, "existing");
  assert.equal(payload.size.memory_gib, 8);
  assert.equal(element("#definition-editor").open, true);
  assert.match(element("#definition-feedback").textContent, /configuration changed/);
  assert.equal(element("#definition-save").disabled, false);
});

test("a row applies only its saved VM, not the open creation draft", async () => {
  const {context, element, overrides} = await dashboard(editorData());
  element("#definition-new").listeners.click();
  element("#definition-name").value = "unsaved-new-vm";
  context.prompt = () => "apply existing";
  let payload;
  overrides.set("/api/definitions/vms/existing/apply", options => {
    payload = JSON.parse(options.body);
    return success({message: "Saved VM applied"});
  });
  await element("#vms").listeners.click({
    target: {closest: selector => selector === "button[data-apply-definition]"
      ? {dataset: {applyDefinition: "existing"}} : null}
  });
  assert.deepEqual(payload, {revision: "r1", confirmation: "apply existing"});
  assert.equal(element("#definition-name").value, "unsaved-new-vm");
  assert.equal(element("#definition-editor").open, true);
});

test("VM save cannot be dismissed mid-request and keeps errors inside the popup", async () => {
  const {context, element, overrides} = await dashboard(editorData());
  context.showDefinition("existing");
  let finish;
  overrides.set("/api/definitions/vms/existing", () => new Promise(resolve => { finish = resolve; }));
  const saving = element("#definition-form").listeners.submit({preventDefault() {}});
  assert.equal(element("#definition-save").disabled, true);
  element("#definition-cancel").listeners.click();
  assert.equal(element("#definition-editor").open, true);
  let prevented = false;
  element("#definition-editor").listeners.cancel({preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  finish(failure("Please reload before saving"));
  await saving;
  assert.match(element("#definition-feedback").textContent, /Please reload/);
  assert.equal(element("#definition-save").disabled, false);
  element("#definition-close").listeners.click();
  assert.equal(element("#definition-editor").open, false);
});

test("health and account failures do not replace successful VM data", async () => {
  const {context, element, overrides} = await dashboard();
  const original = element("#vms").innerHTML;
  assert.match(original, /web-01/);
  const health = element("#health").innerHTML;
  overrides.set("/api/vms", () => success([{...inventory[0], status: "Stopped"}]));
  overrides.set("/api/health", () => failure("health timed out"));
  overrides.set("/api/account", () => failure("account unavailable"));
  await context.load();
  assert.notEqual(element("#vms").innerHTML, original);
  assert.match(element("#vms").innerHTML, /Stopped/);
  assert.equal(element("#health").innerHTML, health);
  assert.equal(element("#vms-refresh-error").textContent, "");
  assert.match(element("#health-refresh-error").textContent, /health timed out/);
  assert.match(element("#account-refresh-error").textContent, /account unavailable/);
});

test("health sidebar badge summarizes host, SSH and cluster checks without opening the section", async () => {
  const {context, element, overrides} = await dashboard();
  for (const [health, state, detail] of [
    [healthy, "passing", "all reported cluster checks"],
    [{...healthy, cluster: [{name: "KubeVirt API/webhook", ok: false}]}, "failing", "KubeVirt API/webhook"],
    [{...healthy, ssh: false, cluster: []}, "failing", "Host SSH"],
    [{...healthy, outer: {...healthy.outer, state: "shut off"}, cluster: []}, "failing", "Hosting VM"],
    [{...healthy, outer: {...healthy.outer, exists: false}}, "failing", "Hosting VM"],
    [{...healthy, outer: {...healthy.outer, ip: null}}, "failing", "Hosting VM"],
    [{...healthy, cluster: []}, "unknown", "No cluster checks available"]
  ]) {
    overrides.set("/api/health", () => success(health));
    await context.load();
    assert.equal(element("#health-checks").hidden, true);
    assert.equal(element("#health-nav-status").getAttribute("data-state"), state);
    assert.match(element("#health-nav-status").getAttribute("title"), new RegExp(detail));
  }
  assert.match(element("#health").innerHTML, /Cluster checks unavailable/);
});

test("health checks render names and colored results in separate table columns", async () => {
  const {element} = await dashboard(new Map([
    ["/api/health", () => success({...healthy, cluster: [
      {name: "K3s service", ok: true}, {name: "KubeVirt API/webhook", ok: false}
    ]})]
  ]));
  const markup = element("#health").innerHTML;
  assert.match(markup, /<table class="health-table" aria-label="Health check results">/);
  assert.match(markup, /<th scope="col">Check<\/th><th scope="col">Status<\/th>/);
  const rows = [...markup.matchAll(/<tr><td>(.*?)<\/td><td class="(ok|bad)">(OK|FAIL)<\/td><\/tr>/g)]
    .map(match => match.slice(1));
  assert.deepEqual(rows, [
    ["Host SSH", "ok", "OK"],
    ["K3s service", "ok", "OK"],
    ["KubeVirt API/webhook", "bad", "FAIL"]
  ]);
});

test("health sidebar badge reports unavailable or stale data and recovers automatically", async () => {
  const {context, element, overrides} = await dashboard(new Map([
    ["/api/health", () => failure("health timed out")]
  ]));
  assert.equal(element("#health-nav-status").textContent, "Unknown");
  overrides.set("/api/health", () => success(healthy));
  await context.load();
  assert.equal(element("#health-nav-status").textContent, "Passing");
  const previous = element("#health").innerHTML;
  overrides.set("/api/health", () => failure("health timed out"));
  await context.load();
  assert.equal(element("#health-nav-status").textContent, "Stale");
  assert.equal(element("#health-nav-status").getAttribute("data-state"), "stale");
  assert.match(element("#health-nav-status").getAttribute("title"), /health timed out/);
  assert.equal(element("#health").innerHTML, previous);
  overrides.set("/api/health", () => success(healthy));
  await context.load();
  assert.equal(element("#health-nav-status").textContent, "Passing");
  assert.equal(element("#health-refresh-error").textContent, "");
});

test("VM failures preserve last-known data, mark it stale, and recover", async () => {
  const {context, element, overrides} = await dashboard();
  const original = element("#vms").innerHTML;
  overrides.set("/api/vms", () => failure("inventory timed out"));
  await context.load();
  assert.equal(element("#vms").innerHTML, original);
  assert.match(element("#vms-refresh-error").textContent, /inventory timed out/);
  assert.match(element("#vms-refresh-error").textContent, /Showing last successfully loaded data/);
  overrides.set("/api/vms", () => success([]));
  await context.load();
  assert.equal(element("#vms-refresh-error").textContent, "");
  assert.match(element("#vms").innerHTML, /No VMs configured or deployed/);
  assert.doesNotMatch(element("#vms").innerHTML, /web-01/);
});

test("initial failure reports no live inventory without blocking health", async () => {
  const {element} = await dashboard(new Map([
    ["/api/vms", () => failure("Outer VM has no DHCP lease")]
  ]));
  assert.match(element("#vms-refresh-error").textContent, /Outer VM has no DHCP lease/);
  assert.doesNotMatch(element("#vms-refresh-error").textContent, /last successfully loaded/);
  assert.match(element("#health").innerHTML, /running/);
});

test("in-flight refreshes cannot overlap or publish out-of-order results", async () => {
  const {context, calls, overrides} = await dashboard();
  let release;
  overrides.set("/api/health", () => new Promise(resolve => { release = resolve; }));
  const first = context.load();
  await new Promise(setImmediate);
  const count = calls.length;
  await context.load();
  assert.equal(calls.length, count);
  release(success({outer: {name: "outer", state: "running"}, cluster: []}));
  await first;
  overrides.delete("/api/health");
  await context.load();
  assert.equal(calls.length, count + 3);
});
