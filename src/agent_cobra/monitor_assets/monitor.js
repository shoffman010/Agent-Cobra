const byId = (id) => document.getElementById(id);
const labels = {
  queued: "Queued",
  running: "Running",
  cancelling: "Cancelling",
  cancelled: "Cancelled",
  timed_out: "Timed out",
  failed: "Failed",
  succeeded: "Review ready",
  model: "Waiting for model",
  format: "Formatting the review",
};
let snapshot;
let selectedId;
let connected = false;
let controlPending = false;

setLayout();
window.addEventListener("hashchange", setLayout);
byId("pop-out").addEventListener("click", () => {
  const popup = window.open("/#compact", "cobra-monitor", "popup,width=760,height=620");
  if (popup) {
    popup.focus();
  } else {
    location.hash = "compact";
  }
});

byId("copy-job-id").addEventListener("click", copyJobId);
byId("stop-reviews").addEventListener("click", () => sendControl("/control/stop", "Reviews paused."));
byId("resume-reviews").addEventListener("click", () => sendControl("/control/resume", "Reviews resumed."));
byId("cancel-review").addEventListener("click", () => {
  const id = byId("full-job-id").textContent;
  if (id) sendControl(`/control/jobs/${id}/cancel`, "Cancellation requested.");
});

renderConnection(false, "Connecting");
poll();

byId("jobs").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-id]");
  if (button && snapshot) {
    selectedId = button.dataset.id;
    render(snapshot);
  }
});

async function copyJobId() {
  const id = byId("full-job-id").textContent;
  if (!id) return;

  let status;
  try {
    await navigator.clipboard.writeText(id);
    status = "Copied";
  } catch {
    status = "Select the ID to copy it manually.";
  }
  if (byId("full-job-id").textContent === id) byId("copy-status").textContent = status;
}

function setLayout() {
  const compact = location.hash === "#compact";
  document.body.classList.toggle("compact", compact);
  byId("pop-out").hidden = compact;
}

async function sendControl(path, success) {
  if (!connected || controlPending || !snapshot?.control_token) return;
  controlPending = true;
  updateControlButtons();
  const feedback = byId("control-feedback");
  feedback.textContent = "";
  try {
    const response = await fetch(path, {
      method: "POST",
      headers: { "X-Cobra-Control": snapshot.control_token },
      signal: AbortSignal.timeout(2500),
    });
    if (response.status === 409) {
      feedback.textContent = "This review has already finished.";
    } else if (!response.ok) {
      feedback.textContent = "Control request rejected. Refresh and try again.";
    } else {
      await refreshSnapshot();
      feedback.textContent = success;
    }
  } catch {
    feedback.textContent = "Could not confirm the change. Check the monitor status.";
  } finally {
    controlPending = false;
    updateControlButtons();
  }
}

function updateControlButtons() {
  const unavailable = !connected || controlPending || !snapshot?.control_token;
  for (const id of ["stop-reviews", "resume-reviews", "cancel-review"]) {
    byId(id).disabled = unavailable;
  }
}

async function refreshSnapshot() {
  const response = await fetch("/state", { cache: "no-store", signal: AbortSignal.timeout(2500) });
  if (!response.ok) throw new Error(response.status);
  snapshot = await response.json();
  render(snapshot);
}

async function poll() {
  try {
    if (controlPending) return;
    await refreshSnapshot();
    renderConnection(true, "Live");
  } catch {
    renderConnection(false, "Reconnecting");
  } finally {
    updateControlButtons();
    setTimeout(poll, 1000);
  }
}

function renderConnection(live, label) {
  const element = byId("connection-label");
  if (connected === live && element.textContent === label) return;
  connected = live;
  element.textContent = label;
  byId("connection").dataset.connected = String(live);
}

function render(data) {
  byId("stop-reviews").hidden = !data.control_token || data.paused;
  byId("resume-reviews").hidden = !data.control_token || !data.paused;
  byId("review-mode").textContent = data.paused ? "New reviews paused" : "";
  byId("worker").textContent = data.worker_busy ? "Busy" : "Idle";
  byId("worker").dataset.busy = String(data.worker_busy);
  byId("waiting").textContent = data.queued;
  byId("recent-count").textContent = data.jobs.length;

  const selected = data.jobs.find((job) => job.id === selectedId)
    ?? data.jobs.find((job) => job.status === "running" || job.status === "cancelling")
    ?? data.jobs[0];
  const focused = document.activeElement?.dataset.id;
  byId("jobs").replaceChildren(...data.jobs.map((job) => jobRow(job, job.id === selected?.id)));
  if (focused) {
    const replacement = Array.from(byId("jobs").querySelectorAll("button"))
      .find((button) => button.dataset.id === focused);
    replacement?.focus({ preventScroll: true });
  }

  byId("waiting-for-job").hidden = data.jobs.length !== 0;
  byId("selection").textContent = selected ? jobLabel(selected) : "No job selected";
  const fullId = byId("full-job-id");
  const id = selected?.id ?? "";
  byId("job-details").hidden = !selected;
  byId("cancel-review").hidden = !data.control_token
    || !["queued", "running"].includes(selected?.status);
  if (fullId.textContent !== id) {
    fullId.textContent = id;
    byId("copy-status").textContent = "";
  }
  byId("elapsed").hidden = !selected;
  byId("elapsed").textContent = selected ? `${formatTime(selected.elapsed)} elapsed` : "";
  const events = selected?.events ?? [];
  byId("waiting-for-events").hidden = events.length !== 0;
  byId("events").replaceChildren(...events.slice().reverse().map(eventRow));
}

function jobRow(job, selected) {
  const row = document.createElement("li");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "job-row";
  button.dataset.id = job.id;
  button.setAttribute("aria-pressed", String(selected));
  const badge = node("span", "badge", labels[job.status] ?? job.status);
  badge.dataset.state = job.status;
  button.append(
    node("span", "job-name", jobLabel(job)),
    badge,
    node("span", "job-id", job.id.slice(0, 8)),
  );
  row.append(button);
  return row;
}

function eventRow(event) {
  const row = document.createElement("li");
  row.dataset.kind = event.kind;
  const dot = node("span", "event-dot");
  dot.setAttribute("aria-hidden", "true");
  const detail = node("span", "event-label", labels[event.kind] ?? event.kind);
  if (event.kind === "round") detail.textContent = `Model round ${event.round}`;
  if (event.kind === "tool") {
    detail.textContent = `Tool · ${event.tool}`;
    detail.append(node("span", "event-note", event.outcome));
  }
  row.append(dot, node("span", "event-time", `+${formatTime(event.at)}`), detail);
  return row;
}

function jobLabel(job) {
  return job.pr ? `PR #${job.pr}` : "Local review";
}

function formatTime(seconds) {
  if (seconds < 60) return `${Number(seconds.toFixed(1))}s`;
  return `${Math.floor(seconds / 60)}m ${Math.floor(seconds % 60)}s`;
}

function node(tag, className, text = "") {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
}
