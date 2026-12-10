async function api(path, method = "GET", body) {
  const options = { method };
  if (body) {
    options.headers = {"Content-Type": "application/x-www-form-urlencoded"};
    options.body = new URLSearchParams(body);
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    let message = await response.text();
    try { message = JSON.parse(message).detail || message; } catch (_) {}
    throw new Error(message || `HTTP ${response.status} while requesting ${path}`);
  }
  return response.json();
}

async function apiJSON(path, method, body) {
  const response = await fetch(path, {
    method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
  });
  if (!response.ok) {
    const text = await response.text();
    let message = text;
    try {
      const detail = JSON.parse(text).detail;
      message = typeof detail === "string" ? detail : JSON.stringify(detail);
    } catch (_) {}
    throw new Error(message);
  }
  return response.json();
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, char =>
    ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[char]);
}

function feedback(message, isError = false) {
  const element = document.querySelector("#feedback");
  element.textContent = message;
  element.className = isError ? "bad" : "ok";
  const notice = document.querySelector("#configuration-feedback");
  notice.textContent = message;
  notice.className = isError ? "bad" : "ok";
  for (const editor of ["blueprint", "definition"]) {
    if (document.querySelector(`#${editor}-editor`).open) {
      const status = document.querySelector(`#${editor}-feedback`);
      status.textContent = message;
      status.className = isError ? "bad" : "ok";
      if (isError) status.scrollIntoView({block: "nearest"});
    }
  }
}

function showSection() {
  const sections = [...document.querySelectorAll("[data-page]")];
  const requested = location.hash.slice(1);
  const selected = sections.some(section => section.id === requested)
    ? requested : "virtual-machines";
  for (const section of sections) section.hidden = section.id !== selected;
  for (const link of document.querySelectorAll(".sidebar a")) {
    if (link.getAttribute("href") === `#${selected}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

addEventListener("hashchange", showSection);
showSection();

let refreshInProgress = false;
const loadedPanels = new Set();
let liveVMs = null;
let liveVMsStale = false;

async function refreshPanel(path, label, statusId, render, onFailure) {
  try {
    render(await api(path));
    loadedPanels.add(path);
    document.querySelector(statusId).textContent = "";
  } catch (error) {
    const detail = error.message || "No error details were returned.";
    const stale = loadedPanels.has(path) ? " Showing last successfully loaded data." : "";
    document.querySelector(statusId).textContent =
      `${label} refresh failed: ${detail}.${stale} Retrying automatically.`;
    if (onFailure) onFailure(detail, loadedPanels.has(path));
  }
}

async function load() {
  if (refreshInProgress) return;
  refreshInProgress = true;
  try {
    await Promise.all([
      refreshPanel("/api/vms", "VM inventory", "#vms-refresh-error", vms => {
        liveVMs = vms;
        liveVMsStale = false;
        renderVMs();
        const segments = [...new Set(vms.map(vm => vm.segment))];
        document.querySelector("#segments").innerHTML = segments.map(name =>
          `<span class="segment">${escapeHtml(name)}</span>`
        ).join("");
      }, () => {
        liveVMsStale = true;
        renderVMs();
      }),
      refreshPanel("/api/health", "Lab health", "#health-refresh-error", renderHealth,
        (detail, stale) => setHealthStatus(stale ? "stale" : "unknown",
          `Health refresh failed: ${detail}. Retrying automatically; open Health Checks for details.`)),
      refreshPanel("/api/account", "Account", "#account-refresh-error", account => {
        document.querySelector("#account-user").textContent = account.username;
      })
    ]);
  } finally {
    refreshInProgress = false;
  }
}

function liveAndSaved(live, saved) {
    if (live != null && saved != null && live !== saved) {
      return `${escapeHtml(live)}<br><small class="muted">Saved: ${escapeHtml(saved)}</small>`;
    }
    return escapeHtml(live ?? saved ?? "-");
}

function renderVMs() {
    const table = document.querySelector("#vms");
    if (table.querySelector(".vm-actions[open]")) return;
    const savedVMs = new Map((editorDefinitions?.vms ?? []).map(vm => [vm.name, vm]));
    const deployedNames = new Set((liveVMs ?? []).map(vm => vm.name));
    const rows = [
      ...(liveVMs ?? []).map(vm => ({vm, saved: savedVMs.get(vm.name), name: vm.name})),
      ...[...savedVMs.values()].filter(saved => !deployedNames.has(saved.name))
        .map(saved => ({vm: null, saved, name: saved.name}))
    ].sort((a, b) => a.name.localeCompare(b.name));
    const missingStatus = !liveVMs || liveVMsStale ? "Unknown" : "Not deployed";
    table.innerHTML = rows.map(({vm, saved, name}) => {
      const running = vm?.instance_status === "Running" || vm?.status === "Running";
      const reachable = running && Boolean(vm.ip);
      const rdpButton = vm?.rdp
        ? `<button onclick="act('${vm.name}','rdp')"
             ${reachable ? "" : "disabled"}>RDP command</button>`
        : "";
      const rdpActions = vm?.rdp ? `
            <h4>RDP / admin</h4>
            <form onsubmit="openRdpChoice(event, '${vm.name}')">
              <label>Desktop size</label>
              <select id="rdp-mode-${vm.name}">
                <option value="fixed">Fixed size</option>
                <option value="resizable">Resizable window</option>
                <option value="smart">Smart sizing</option>
              </select>
              <label>Fixed/smart size</label>
              <input id="rdp-size-${vm.name}" value="1280x800"
                placeholder="1280x800">
              <button type="submit" ${reachable ? "" : "disabled"}>Show RDP command</button>
            </form>
            <button onclick="openVmPassword('${vm.name}','${vm.rdp_user}')"
              ${reachable ? "" : "disabled"}>Set RDP password</button>
            <button onclick="fixRdp('${vm.name}')"
              ${reachable ? "" : "disabled"}>Fix RDP session</button>
            <button onclick="restartRdp('${vm.name}')"
              ${reachable ? "" : "disabled"}>Restart RDP services</button>
            <button onclick="terminateRdp('${vm.name}')"
              ${reachable ? "" : "disabled"}>End desktop sessions</button>
            <button onclick="installXfce('${vm.name}')"
              ${reachable ? "" : "disabled"}>Install XFCE RDP fallback</button>
            <form onsubmit="setDesktop(event, '${vm.name}')">
              <label>Desktop session</label>
              <select id="desktop-${vm.name}">
                <option value="distro-default">Distro default</option>
                <option value="xfce">XFCE</option>
                ${vm.blueprint === "ubuntu-desktop"
                  ? '<option value="gnome">GNOME</option>'
                  : ""}
              </select>
              <button type="submit" ${reachable ? "" : "disabled"}>Set desktop</button>
            </form>
        ` : "";
      const configActions = saved ? `
        <button type="button" data-edit-definition="${escapeHtml(name)}"
          aria-label="Edit VM ${escapeHtml(name)}">Edit</button>
        <button type="button" data-apply-definition="${escapeHtml(name)}"
          aria-label="Apply saved VM ${escapeHtml(name)}">Apply saved VM</button>` :
        `<small class="muted">${editorDefinitions ? "No saved definition" : "Definitions not loaded"}</small>`;
      const liveActions = vm ? `
        <button onclick="act('${vm.name}','start')" ${running ? "disabled" : ""}>Start</button>
        <button onclick="act('${vm.name}','stop')" ${running ? "" : "disabled"}>Stop</button>
        <button onclick="act('${vm.name}','restart')" ${running ? "" : "disabled"}>Restart</button>
        ${rdpButton}
        <details class="vm-actions">
          <summary>Actions</summary>
          <menu>
            <button type="button" onclick="patchVm('${vm.name}')"
              ${reachable ? "" : "disabled"}>Update and patch packages</button>
            ${rdpActions}
          </menu>
        </details>
        <button onclick="ssh('${vm.name}')" ${reachable ? "" : "disabled"}>SSH</button>` : "";
      return `
      <tr><td>${escapeHtml(name)}</td><td>${liveAndSaved(vm?.segment, saved?.segment)}</td>
      <td class="${vm?.ready ? "ok" : "muted"}">${escapeHtml(vm?.status ?? missingStatus)}</td>
      <td>${saved ? (saved.run ? "Running" : "Stopped") : "-"}</td>
      <td>${escapeHtml(vm?.ip || "-")}</td>
      <td>${liveAndSaved(vm?.blueprint, saved?.blueprint)}</td>
      <td>${escapeHtml(vm?.distro ?? "-")}</td>
      <td>${escapeHtml(vm?.desktop ?? "-")}</td>
      <td>${escapeHtml(vm?.rdp_user || saved?.rdp?.user || "-")}</td>
      <td>${escapeHtml(vm?.import_phase ?? "-")}${vm?.import_progress ? " " + escapeHtml(vm.import_progress) : ""}</td>
      <td>${saved ? `${escapeHtml(saved.size.vcpus)} vCPU<br>${escapeHtml(saved.size.memory_gib)} GiB RAM<br>${escapeHtml(saved.size.disk_gib)} GiB disk` : "-"}</td>
      <td>${configActions}${liveActions}</td></tr>`;
    }).join("") || `<tr><td colspan="12">${liveVMs && !liveVMsStale && editorDefinitions
      ? "No VMs configured or deployed." : "No VM data available yet."}</td></tr>`;
}

function setHealthStatus(state, detail) {
    const indicator = document.querySelector("#health-nav-status");
    const label = {passing: "Passing", failing: "Failing", unknown: "Unknown", stale: "Stale"}[state];
    if (indicator.textContent !== label) indicator.textContent = label;
    indicator.setAttribute("data-state", state);
    indicator.setAttribute("title", detail);
}

function renderHealth(health) {
    const outerOK = health.outer.exists === true && health.outer.state === "running" && Boolean(health.outer.ip);
    const failures = [
      ...(!outerOK ? ["Hosting VM"] : []),
      ...(health.ssh !== true ? ["Host SSH"] : []),
      ...health.cluster.filter(check => check.ok !== true).map(check => check.name)
    ];
    document.querySelector("#health").innerHTML =
      `<p class="${outerOK ? "ok" : "bad"}">Outer VM: ${escapeHtml(health.outer.name)} - ${escapeHtml(health.outer.state)} ` +
      `(${escapeHtml(health.outer.ip || "no IP")})</p>` +
      '<table class="health-table" aria-label="Health check results">' +
      '<thead><tr><th scope="col">Check</th><th scope="col">Status</th></tr></thead><tbody>' +
      `<tr><td>Host SSH</td><td class="${health.ssh === true ? "ok" : "bad"}">${health.ssh === true ? "OK" : "FAIL"}</td></tr>` +
      (health.cluster.map(check =>
        `<tr><td>${escapeHtml(check.name)}</td><td class="${check.ok ? "ok" : "bad"}">` +
        `${check.ok ? "OK" : "FAIL"}</td></tr>`
      ).join("") || '<tr><td colspan="2" class="muted">Cluster checks unavailable.</td></tr>') +
      '</tbody></table>';
    if (failures.length) {
      setHealthStatus("failing", `Failing: ${failures.join(", ")}. Open Health Checks for details.`);
    } else if (health.cluster.length === 0) {
      setHealthStatus("unknown", "No cluster checks available. Open Health Checks for details.");
    } else {
      setHealthStatus("passing", "Hosting VM, SSH, and all reported cluster checks are passing.");
    }
}

async function act(name, action) {
  try {
    feedback(`Requesting ${action} for ${name}...`);
    if (action === "rdp") {
      const result = await api(`/api/vms/${name}/rdp`, "POST");
      document.querySelector("#rdp-command").innerHTML =
        `<p>RDP tunnel: ${result.endpoint} (user: ${result.user})</p>` +
        `<code class="command">${result.command}</code>` +
        `<button id="copy-rdp" type="button">Copy RDP command</button>`;
      document.querySelector("#copy-rdp").onclick = () => {
        navigator.clipboard.writeText(result.command);
        feedback("RDP command copied to the clipboard.");
      };
      feedback(`RDP tunnel ready for ${name}.`);
    } else {
      const result = await api(`/api/vms/${name}/${action}`, "POST");
      feedback(`${name}: ${result.action}`);
      await load();
    }

  } catch (error) { feedback(error.message, true); }
}

async function openRdpChoice(event, name) {
  event.preventDefault();
  const mode = document.querySelector(`#rdp-mode-${name}`).value;
  const size = document.querySelector(`#rdp-size-${name}`).value;
  try {
    const result = await api(`/api/vms/${name}/rdp`, "POST", {size_mode: mode, size});
    document.querySelector("#rdp-command").innerHTML =
      `<p>RDP tunnel: ${result.endpoint} (user: ${result.user})</p>` +
      `<code class="command">${result.command}</code>` +
      `<button id="copy-rdp" type="button">Copy RDP command</button>`;
    document.querySelector("#copy-rdp").onclick = () => {
      navigator.clipboard.writeText(result.command);
      feedback("RDP command copied to the clipboard.");
    };
    feedback(`RDP command ready for ${name}.`);
  } catch (error) { feedback(error.message, true); }
}

async function patchVm(name) {
  if (!confirm(`Update packages on ${name}? Services may restart; the VM will not reboot.`)) return;
  try {
    const result = await api(`/api/vms/${name}/patch`, "POST");
    feedback(result.message);
    const timer = setInterval(async () => {
      try {
        const status = await api(`/api/vms/${name}/patch`);
        if (status.state !== "running") {
          clearInterval(timer);
          feedback(status.message, status.state === "failed");
        }
      } catch (error) {
        clearInterval(timer);
        feedback(`Could not check update status: ${error.message}`, true);
      }
    }, 5000);
  } catch (error) { feedback(error.message, true); }
}

async function ssh(name) {
  try {
    const result = await api(`/api/vms/${name}/ssh`);
    navigator.clipboard.writeText(result.command);
    feedback(`SSH command copied: ${result.command}`);
  } catch (error) { feedback(error.message, true); }
}

function openVmPassword(name, username) {
  document.querySelector("#vm-password-name").value = name;
  document.querySelector("#vm-password-user").textContent = username;
  document.querySelector("#vm-password-title").textContent = `Set RDP password for ${name}`;
  document.querySelector("#vm-password").value = "";
  document.querySelector("#vm-password-dialog").showModal();
}

async function fixRdp(name) {
  try {
    feedback(`Applying RDP troubleshooting fix to ${name}...`);
    const result = await api(`/api/vms/${name}/fix-rdp`, "POST");
    feedback(result.message);
  } catch (error) { feedback(error.message, true); }
}

async function restartRdp(name) {
  try {
    feedback(`Restarting RDP services on ${name}...`);
    const result = await api(`/api/vms/${name}/restart-rdp`, "POST");
    feedback(result.message);
  } catch (error) { feedback(error.message, true); }
}

async function terminateRdp(name) {
  try {
    feedback(`Ending desktop sessions on ${name}...`);
    const result = await api(`/api/vms/${name}/terminate-rdp`, "POST");
    feedback(result.message);
  } catch (error) { feedback(error.message, true); }
}

async function installXfce(name) {
  try {
    feedback(`Installing XFCE RDP fallback on ${name}; this may take several minutes...`);
    const result = await api(`/api/vms/${name}/install-xfce`, "POST");
    feedback(result.message);
  } catch (error) { feedback(error.message, true); }
}

async function setDesktop(event, name) {
  event.preventDefault();
  const desktop = document.querySelector(`#desktop-${name}`).value;
  try {
    feedback(`Setting ${desktop} desktop session on ${name}...`);
    const result = await api(`/api/vms/${name}/desktop`, "POST", { desktop });
    feedback(result.message);
  } catch (error) { feedback(error.message, true); }
}

document.querySelector("#fix-all-rdp").addEventListener("click", async () => {
  try {
    feedback("Applying RDP fixes to all running desktops...");
    const result = await api("/api/fixes/rdp", "POST");
    const failures = result.failed.length ? ` Failures: ${result.failed.join("; ")}` : "";
    const targets = result.fixed.join(", ") || "no running desktops";
    feedback(`RDP fixes applied to: ${targets}.${failures}`, result.failed.length > 0);
  } catch (error) { feedback(error.message, true); }
});

document.querySelector("#install-xfce-all").addEventListener("click", async () => {
  try {
    feedback("Installing XFCE RDP fallback on all running desktops...");
    const result = await api("/api/fixes/xfce", "POST");
    const failures = result.failed.length ? ` Failures: ${result.failed.join("; ")}` : "";
    const targets = result.fixed.join(", ") || "no running desktops";
    feedback(`XFCE fallback installed on: ${targets}.${failures}`, result.failed.length > 0);
  } catch (error) { feedback(error.message, true); }
});

document.querySelector("#vm-password-cancel").addEventListener("click", () => {
  document.querySelector("#vm-password-dialog").close();
});

document.querySelector("#vm-password-form").addEventListener("submit", async event => {
  event.preventDefault();
  const name = document.querySelector("#vm-password-name").value;
  const password = document.querySelector("#vm-password").value;
  try {
    const result = await api(`/api/vms/${name}/password`, "POST", { password });
    document.querySelector("#vm-password-dialog").close();
    feedback(`${result.message}. RDP username: ${result.username}`);
  } catch (error) { feedback(error.message, true); }
});

document.querySelector("#password-form").addEventListener("submit", async event => {
  event.preventDefault();
  const password = document.querySelector("#new-password").value;
  try {
    const result = await api("/api/account/password", "POST", { password });
    document.querySelector("#new-password").value = "";
    alert(`${result.message} Please sign in again.`);
    window.location.href = "/login";
  } catch (error) { feedback(error.message, true); }
});

let editorDefinitions = null;
let editorBlueprints = [];
let selectedBlueprint = null;
let selectedDefinition = null;
let definitionRevision = null;
let hostResources = null;

function field(id) { return document.querySelector(`#${id}`); }

function options(select, values) {
  select.replaceChildren();
  for (const value of values) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = value;
    select.appendChild(option);
  }
}

function showBlueprint(name) {
  selectedBlueprint = editorBlueprints.find(item => item.name === name) || null;
  if (name && !selectedBlueprint) throw new Error(`Blueprint ${name} is no longer available; reload the table.`);
  const item = selectedBlueprint || {
    name: "", image_url: "", image_sha256: "", os: "", user: "labadmin",
    user_data_template: "#cloud-config\nhostname: {hostname}\nusers:\n  - name: {user}\n    ssh_authorized_keys:\n      - {ssh_public_key}\n"
  };
  field("blueprint-name").value = item.name;
  field("blueprint-name").readOnly = Boolean(selectedBlueprint);
  field("blueprint-url").value = item.image_url;
  field("blueprint-sha").value = item.image_sha256;
  field("blueprint-os").value = item.os;
  field("blueprint-user").value = item.user;
  field("blueprint-template").value = item.user_data_template;
  field("blueprint-editor-title").textContent = selectedBlueprint
    ? `Edit blueprint: ${item.name}` : "Add blueprint";
  field("blueprint-save").textContent = selectedBlueprint ? "Save changes" : "Create blueprint";
  field("blueprint-feedback").textContent = "";
  if (!field("blueprint-editor").open) field("blueprint-editor").showModal();
  field(selectedBlueprint ? "blueprint-url" : "blueprint-name").focus();
}

function showDefinition(name) {
  if (!editorDefinitions) throw new Error("Load VM definitions before opening the editor.");
  selectedDefinition = editorDefinitions?.vms.find(item => item.name === name) || null;
  if (name && !selectedDefinition) throw new Error(`VM ${name} is no longer available; reload the table.`);
  definitionRevision = editorDefinitions.revision;
  const item = selectedDefinition || {
    name: "", blueprint: "", segment: "",
    size: {vcpus: 2, memory_gib: 2, disk_gib: 10}, ports: [22], run: false, rdp: null
  };
  field("definition-name").value = item.name;
  field("definition-name").readOnly = Boolean(selectedDefinition);
  field("definition-blueprint").value = item.blueprint;
  field("definition-segment").value = item.segment;
  field("definition-vcpus").value = item.size.vcpus;
  field("definition-memory").value = item.size.memory_gib;
  field("definition-disk").value = item.size.disk_gib;
  field("definition-ports").value = item.ports.join(", ");
  field("definition-run").value = String(item.run);
  field("definition-rdp-port").value = item.rdp?.local_port || "";
  field("definition-rdp-user").value = item.rdp?.user || "";
  field("definition-editor-title").textContent = selectedDefinition
    ? `Edit VM: ${item.name}` : "Add VM from blueprint";
  field("definition-save").textContent = selectedDefinition ? "Save changes" : "Create VM definition";
  field("definition-feedback").textContent = "";
  if (!field("definition-editor").open) field("definition-editor").showModal();
  field(selectedDefinition ? "definition-blueprint" : "definition-name").focus();
}

function renderConfigurationTables() {
  field("blueprint-rows").innerHTML = editorBlueprints.map(item => `
    <tr>
      <td>${escapeHtml(item.name)}</td><td>${escapeHtml(item.os)}</td>
      <td>${escapeHtml(item.user)}</td><td><span class="image-url">${escapeHtml(item.image_url)}</span></td>
      <td><button type="button" data-edit-blueprint="${escapeHtml(item.name)}"
        aria-label="Edit blueprint ${escapeHtml(item.name)}">Edit</button></td>
    </tr>`).join("") || '<tr><td colspan="5">No blueprints yet. Use Add blueprint to create one.</td></tr>';
  renderVMs();
  field("blueprint-new").disabled = false;
  field("definition-new").disabled = editorBlueprints.length === 0;
  field("definition-create-hint").textContent = editorBlueprints.length === 0
    ? "Add a blueprint in the Blueprints section before creating a VM." : "";
  const chosenBlueprint = field("definition-blueprint").value;
  options(field("definition-blueprint"), ["", ...editorBlueprints.map(item => item.name)]);
  field("definition-blueprint").firstElementChild.textContent = "Choose a blueprint...";
  field("definition-blueprint").value = chosenBlueprint;
}

async function loadConfiguration() {
  const [blueprints, definitions] = await Promise.all([
    api("/api/blueprints"), api("/api/definitions")
  ]);
  editorBlueprints = blueprints;
  editorDefinitions = definitions;
  renderConfigurationTables();
}

async function editVm(name) {
  try {
    await loadConfiguration();
    showDefinition(name);
  } catch (error) { feedback(error.message, true); }
}

function closeBlueprintEditor() {
  if (!field("blueprint-save").disabled) field("blueprint-editor").close();
}

function closeDefinitionEditor() {
  if (!field("definition-save").disabled) field("definition-editor").close();
}

function setEditorSaving(editor, saving) {
  field(`${editor}-editor`).setAttribute("aria-busy", String(saving));
  for (const action of ["save", "close", "cancel"]) field(`${editor}-${action}`).disabled = saving;
}

for (const editor of ["blueprint", "definition"]) {
  field(`${editor}-editor`).addEventListener("cancel", event => {
    if (field(`${editor}-save`).disabled) event.preventDefault();
  });
}
field("blueprint-editor").addEventListener("close", () => { selectedBlueprint = null; });
field("definition-editor").addEventListener("close", () => {
  selectedDefinition = null;
  definitionRevision = null;
});

field("blueprint-rows").addEventListener("click", event => {
  const button = event.target.closest("button[data-edit-blueprint]");
  if (!button) return;
  try { showBlueprint(button.dataset.editBlueprint); }
  catch (error) { feedback(error.message, true); }
});
field("vms").addEventListener("click", async event => {
  const edit = event.target.closest("button[data-edit-definition]");
  const apply = event.target.closest("button[data-apply-definition]");
  try {
    if (edit) await editVm(edit.dataset.editDefinition);
    if (apply) await applyDefinition(apply.dataset.applyDefinition);
  } catch (error) { feedback(error.message, true); }
});
field("configuration-reload").addEventListener("click", async () => {
  if (field("blueprint-editor").open && !confirm("Discard unsaved blueprint edits and reload?")) return;
  try {
    await loadConfiguration();
    closeBlueprintEditor();
    feedback("Blueprints reloaded.");
  } catch (error) { feedback(error.message, true); }
});
field("blueprint-new").addEventListener("click", () => showBlueprint(null));
field("blueprint-close").addEventListener("click", closeBlueprintEditor);
field("definition-close").addEventListener("click", closeDefinitionEditor);
field("blueprint-cancel").addEventListener("click", closeBlueprintEditor);
field("definition-cancel").addEventListener("click", closeDefinitionEditor);
field("definition-new").addEventListener("click", () => {
  try { showDefinition(null); }
  catch (error) { feedback(error.message, true); }
});
field("definition-reload").addEventListener("click", async () => {
  if (field("definition-editor").open && !confirm("Discard unsaved VM edits and reload?")) return;
  try {
    await loadConfiguration();
    closeDefinitionEditor();
    feedback("VM definitions reloaded.");
  } catch (error) { feedback(error.message, true); }
});

field("blueprint-form").addEventListener("submit", async event => {
  event.preventDefault();
  const data = {
    name: field("blueprint-name").value, image_url: field("blueprint-url").value,
    image_sha256: field("blueprint-sha").value, os: field("blueprint-os").value,
    user: field("blueprint-user").value, user_data_template: field("blueprint-template").value,
    revision: selectedBlueprint?.revision || null
  };
  setEditorSaving("blueprint", true);
  try {
    feedback("Saving blueprint...");
    const saved = await apiJSON(`/api/blueprints/${encodeURIComponent(data.name)}`, "PUT", data);
    editorBlueprints = [...editorBlueprints.filter(item => item.name !== saved.name), saved]
      .sort((left, right) => left.name.localeCompare(right.name));
    renderConfigurationTables();
    field("blueprint-editor").close();
    feedback(`Blueprint ${data.name} saved. Existing guests are unchanged.`);
  } catch (error) { feedback(error.message, true); }
  finally { setEditorSaving("blueprint", false); }
});

field("definition-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!editorDefinitions) return feedback("Load VM definitions before saving.", true);
  const portText = field("definition-ports").value.split(",").map(value => value.trim());
  if (portText.some(value => !/^\d+$/.test(value))) return feedback("Ports must be comma-separated numbers.", true);
  const rdpPort = field("definition-rdp-port").value;
  const data = {
    name: field("definition-name").value, blueprint: field("definition-blueprint").value,
    segment: field("definition-segment").value,
    size: {vcpus: Number(field("definition-vcpus").value),
      memory_gib: Number(field("definition-memory").value),
      disk_gib: Number(field("definition-disk").value)},
    ports: portText.map(Number), run: field("definition-run").value === "true",
    rdp: rdpPort ? {local_port: Number(rdpPort), user: field("definition-rdp-user").value} : null,
    revision: definitionRevision, original_name: selectedDefinition?.name || null
  };
  setEditorSaving("definition", true);
  try {
    feedback("Saving VM definition...");
    editorDefinitions = await apiJSON(`/api/definitions/vms/${encodeURIComponent(data.name)}`, "PUT", data);
    renderConfigurationTables();
    field("definition-editor").close();
    feedback(`VM ${data.name} saved, not applied. Use Apply saved VM on its table row to reconcile it.`);
  } catch (error) { feedback(error.message, true); }
  finally { setEditorSaving("definition", false); }
});

async function applyDefinition(name) {
  if (!editorDefinitions?.vms.some(item => item.name === name)) {
    return feedback("Load the saved VM definition before applying.", true);
  }
  const expected = `apply ${name}`;
  const confirmation = prompt(`This applies the saved definition and resets desired run state. Type "${expected}" to continue:`);
  if (confirmation === null) return;
  try {
    feedback(`Applying ${name}; this may take several minutes...`);
    const result = await apiJSON(`/api/definitions/vms/${encodeURIComponent(name)}/apply`, "POST",
      {revision: editorDefinitions.revision, confirmation});
    feedback(result.message);
    await load();
  } catch (error) { feedback(error.message, true); }
}

async function refreshHost() {
  try {
    const [resources, definitions] = await Promise.all([api("/api/host/resources"), api("/api/definitions")]);
    hostResources = resources;
    if (editorDefinitions && editorDefinitions.revision !== definitions.revision) {
      feedback("Configuration changed; reload VM definitions before saving.", true);
    }
    hostResources.revision = definitions.revision;
    field("host-status").textContent = `${resources.name}: ${resources.state}; memory ${resources.memory_gib} GiB (maximum ${resources.max_memory_gib} GiB), disk ${resources.disk_gib} GiB.`;
    field("host-memory").value = resources.memory_gib;
    field("host-disk").value = resources.disk_gib;
  } catch (error) { feedback(error.message, true); }
}

async function hostAction(action) {
  if (!hostResources) return feedback("Load host resources first.", true);
  const expected = `${action} ${hostResources.name}`;
  const confirmation = prompt(`Type "${expected}" to confirm:`);
  if (confirmation === null) return;
  try {
    feedback(`Host ${action} in progress...`);
    const result = await apiJSON(`/api/host/${action}`, "POST", {confirmation});
    feedback(result.message);
    await refreshHost();
  } catch (error) { feedback(error.message, true); }
}

field("host-refresh").addEventListener("click", refreshHost);
field("host-shutdown").addEventListener("click", () => hostAction("shutdown"));
field("host-start").addEventListener("click", () => hostAction("start"));
field("host-expand").addEventListener("click", () => hostAction("expand-filesystem"));
field("host-resize-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!hostResources) return feedback("Load host resources first.", true);
  const expected = `resize ${hostResources.name}`;
  const confirmation = prompt(`Disk growth cannot be undone. Back up the VM first. Type "${expected}" to continue:`);
  if (confirmation === null) return;
  try {
    feedback("Resizing the stopped host...");
    await apiJSON("/api/host/resize", "POST", {
      memory_gib: Number(field("host-memory").value), disk_gib: Number(field("host-disk").value),
      revision: hostResources.revision, confirmation
    });
    await loadConfiguration();
    await refreshHost();
    feedback("Host resources resized. Start the host, then expand its root filesystem if disk grew.");
  } catch (error) { feedback(error.message, true); }
});

loadConfiguration().catch(error => feedback(error.message, true));
refreshHost();
load();
setInterval(load, 10000);
