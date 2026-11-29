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
    throw new Error(message);
  }
  return response.json();
}

function feedback(message, isError = false) {
  const element = document.querySelector("#feedback");
  element.textContent = message;
  element.className = isError ? "bad" : "ok";
}

async function load() {
  try {
    const [vms, health, account] = await Promise.all([
      api("/api/vms"), api("/api/health"), api("/api/account")
    ]);
    document.querySelector("#account-user").textContent = account.username;
    document.querySelector("#vms").innerHTML = vms.map(vm => {
      const running = vm.instance_status === "Running" || vm.status === "Running";
      const reachable = running && Boolean(vm.ip);
      const rdpButton = vm.rdp
        ? `<button onclick="act('${vm.name}','rdp')"
             ${reachable ? "" : "disabled"}>RDP command</button>`
        : "";
      const rdpActions = vm.rdp ? `
        <details>
          <summary>Actions</summary>
          <menu>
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
          </menu>
        </details>` : "";
      return `
      <tr><td>${vm.name}</td><td>${vm.segment}</td>
      <td class="${vm.ready ? "ok" : "muted"}">${vm.status}</td><td>${vm.ip || "-"}</td>
      <td>${vm.blueprint}</td>
      <td>${vm.distro}</td>
      <td>${vm.desktop}</td>
      <td>${vm.rdp_user || "-"}</td>
      <td>${vm.import_phase}${vm.import_progress ? " " + vm.import_progress : ""}</td>
      <td>
        <button onclick="act('${vm.name}','start')" ${running ? "disabled" : ""}>Start</button>
        <button onclick="act('${vm.name}','stop')" ${running ? "" : "disabled"}>Stop</button>
        <button onclick="act('${vm.name}','restart')" ${running ? "" : "disabled"}>Restart</button>
        ${rdpButton}
        ${rdpActions}
        <button onclick="ssh('${vm.name}')" ${reachable ? "" : "disabled"}>SSH</button>
      </td></tr>`;
    }).join("");
    document.querySelector("#health").innerHTML =
      `<p>Outer VM: ${health.outer.name} - ${health.outer.state} ` +
      `(${health.outer.ip || "no IP"})</p>` +
      health.cluster.map(check =>
        `<p class="${check.ok ? "ok" : "bad"}">${check.name}: ` +
        `${check.ok ? "OK" : "FAIL"}</p>`
      ).join("");
    const segments = [...new Set(vms.map(vm => vm.segment))];
    document.querySelector("#segments").innerHTML = segments.map(name =>
      `<span class="segment">${name}</span>`
    ).join("");
  } catch (error) {
    document.querySelector("#vms").innerHTML =
    `<tr><td colspan="10" class="bad">${error}</td></tr>`;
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

    async function openRdpChoice(event, name) {
      event.preventDefault();
      const mode = document.querySelector(`#rdp-mode-${name}`).value;
      const size = document.querySelector(`#rdp-size-${name}`).value;
      try {
        const result = await api(`/api/vms/${name}/rdp`, "POST", {
          size_mode: mode,
          size,
        });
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

load();
setInterval(load, 10000);
