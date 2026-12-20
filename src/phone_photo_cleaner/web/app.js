const groupsEl = document.getElementById("groups");
const applyBtn = document.getElementById("apply");
const confirmDialog = document.getElementById("confirm");
const confirmCopy = document.getElementById("confirm-copy");
const noticeEl = document.getElementById("notice");
const progressEl = document.getElementById("progress");
const progressFill = document.getElementById("progress-fill");
const progressCopy = document.getElementById("progress-copy");
const nextBatchBtn = document.getElementById("next-batch");
const startScanBtn = document.getElementById("start-scan");
const batchCopy = document.getElementById("batch-copy");
const batchProgress = document.getElementById("batch-progress");
const batchFill = document.getElementById("batch-fill");
const batchProgressCopy = document.getElementById("batch-progress-copy");
const deviceEl = document.getElementById("device");
const deviceCopy = document.getElementById("device-copy");
const deviceList = document.getElementById("device-list");
let phoneConnected = true;

function mb(bytes) {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function setPhotosVisible(visible) {
  document.body.classList.toggle("no-photos", !visible);
}

function render(plan) {
  if (plan.device) renderDevice(plan.device);
  const showPhotos = plan.show_photos !== false && phoneConnected;
  setPhotosVisible(showPhotos);
  if (!showPhotos) {
    groupsEl.innerHTML = "";
    noticeEl.hidden = true;
    batchProgress.hidden = true;
    progressEl.hidden = true;
    applyBtn.disabled = true;
    nextBatchBtn.disabled = true;
    startScanBtn.disabled = true;
    return;
  }
  document.getElementById("stat-photos").textContent = plan.remaining_count ?? plan.photo_count;
  document.getElementById("stat-groups").textContent = plan.group_count;
  document.getElementById("stat-selected").textContent = plan.selected_count;
  document.getElementById("stat-deleted").textContent = plan.deleted_count ?? 0;
  document.getElementById("bar-copy").textContent = plan.selected_count
    ? `${plan.selected_count} photos selected, ${mb(plan.selected_bytes)}.`
    : "No photos selected for deletion.";
  const batchRunning = Boolean(plan.batch && plan.batch.running);
  applyBtn.disabled = plan.selected_count === 0 || Boolean(plan.progress && plan.progress.running) || batchRunning;
  const analyzed = plan.batch ? plan.batch.analyzed_count : plan.photo_count;
  startScanBtn.hidden = analyzed > 0;
  startScanBtn.disabled = !phoneConnected || batchRunning;
  nextBatchBtn.disabled = batchRunning || !plan.next_batch_available || analyzed === 0;
  const inventory = plan.batch ? plan.batch.inventory_count : plan.photo_count;
  batchCopy.textContent = `Analyzed ${analyzed} of ${inventory} photos.`;
  if (plan.batch) renderBatch(plan.batch);

  if (plan.deleted_count) {
    noticeEl.hidden = false;
    noticeEl.textContent = `Showing the current batch only. ${plan.current_batch_count || 0} photos in this batch.`;
  } else {
    noticeEl.hidden = true;
  }

  if (!plan.groups.length) {
    groupsEl.innerHTML = analyzed === 0
      ? `<p class="empty">Connect a phone and start a scan to review photos.</p>`
      : `<p class="empty">No remaining photos need a decision. Deleted pictures are hidden.</p>`;
    return;
  }

  groupsEl.innerHTML = plan.groups.map((group) => {
    const uncertain = groupNeedsReview(group);
    const shots = group.members.map((member) => {
      const klass = member.selected ? "remove" : member.action === "keep" ? "keep" : member.action;
      const reasons = member.reasons.length ? member.reasons.join(", ") : "kept";
      return `
        <article class="shot ${klass}">
          <img src="${member.thumb}" alt="${member.remote_path}" data-path="${member.remote_path}" data-preview="/preview?path=${encodeURIComponent(member.remote_path)}">
          <div class="meta">
            <span>${member.action}</span>
            <span>score ${member.score}</span>
          </div>
          <p class="reasons">${reasons}${member.current_batch ? "" : " · previous batch"}</p>
          <label class="toggle">
            <input type="checkbox" data-path="${member.remote_path}" ${member.selected ? "checked" : ""}>
            Delete this photo
          </label>
        </article>
      `;
    }).join("");
    return `
      <section class="group ${uncertain ? "uncertain" : ""}">
        <h2>Group ${group.group_id} · ${group.size} photos</h2>
        <div class="shots">${shots}</div>
      </section>
    `;
  }).join("");
}

function groupNeedsReview(group) {
  const kept = group.members.filter((member) => member.action === "keep");
  const dropped = group.members.filter((member) => member.action !== "keep");
  if (kept.some((member) => member.reasons.includes("eyes_closed"))) return true;
  if (!kept.length || !dropped.length) return false;
  const cutoff = Math.min(...kept.map((member) => member.score));
  const bestDrop = Math.max(...dropped.map((member) => member.score));
  const gap = cutoff - bestDrop;
  return gap <= 5 || gap / Math.max(Math.abs(cutoff), 1) <= 0.05;
}

const lightbox = document.getElementById("lightbox");
const lightboxImage = document.getElementById("lightbox-image");
const lightboxCopy = document.getElementById("lightbox-copy");
let lightboxItems = [];
let lightboxIndex = 0;

function openLightbox(path) {
  const group = [...groupsEl.querySelectorAll(".group")].find((section) =>
    section.querySelector(`img[data-path="${CSS.escape(path)}"]`)
  );
  if (!group) return;
  lightboxItems = [...group.querySelectorAll("img[data-path]")].map((img) => ({
    path: img.dataset.path,
    preview: img.dataset.preview,
    copy: img.closest(".shot").querySelector(".meta").textContent.trim(),
  }));
  lightboxIndex = Math.max(0, lightboxItems.findIndex((item) => item.path === path));
  showLightboxItem();
  lightbox.hidden = false;
}

function showLightboxItem() {
  const item = lightboxItems[lightboxIndex];
  if (!item) return;
  lightboxImage.src = item.preview;
  lightboxImage.alt = item.path;
  lightboxCopy.textContent = `${lightboxIndex + 1} / ${lightboxItems.length} · ${item.copy}`;
}

function closeLightbox() {
  lightbox.hidden = true;
  lightboxImage.removeAttribute("src");
}

function moveLightbox(step) {
  if (lightbox.hidden || !lightboxItems.length) return;
  lightboxIndex = (lightboxIndex + step + lightboxItems.length) % lightboxItems.length;
  showLightboxItem();
}

function renderProgress(progress) {
  if (!progress.running && !progress.done) {
    progressEl.hidden = true;
    return;
  }
  progressEl.hidden = false;
  const total = progress.total || 0;
  const done = progress.done || 0;
  const pct = total ? Math.round((done / total) * 100) : 0;
  progressFill.style.width = `${pct}%`;
  progressCopy.textContent = progress.running
    ? `Deleting ${done} / ${total}`
    : `Deleted ${progress.deleted.length} photos`;
}

function renderBatch(batch) {
  if (!batch.running && batch.stage !== "done" && batch.stage !== "error" && batch.stage !== "paused") {
    batchProgress.hidden = true;
    return;
  }
  batchProgress.hidden = false;
  const total = batch.total || 0;
  const done = batch.done || 0;
  const pct = total ? Math.round((done / total) * 100) : 0;
  batchFill.style.width = `${pct}%`;
  if (batch.stage === "error" || batch.stage === "paused") {
    batchProgressCopy.textContent = batch.error || "Batch failed";
    return;
  }
  const labels = {
    starting: "Starting batch",
    preparing: "Preparing batch",
    pulling: "Pulling photos",
    scoring: "Scoring photos",
    grouping: "Grouping similar photos",
    done: "Batch complete",
  };
  if (batch.stage === "grouping") {
    batchProgressCopy.textContent = total
      ? `Grouping similar photos ${done} / ${total}`
      : "Grouping similar photos…";
    return;
  }
  const current = batch.current ? ` · ${batch.current.split("/").pop()}` : "";
  batchProgressCopy.textContent = `${labels[batch.stage] || "Processing"} ${done} / ${total}${current}`;
}

async function loadPlan() {
  const response = await fetch("/api/plan");
  const plan = await response.json();
  render(plan);
  if (plan.batch && plan.batch.running) pollBatch();
}

async function pollBatch() {
  const response = await fetch("/api/batch-progress");
  const payload = await response.json();
  renderBatch(payload);
  if (payload.running) {
    nextBatchBtn.disabled = true;
    applyBtn.disabled = true;
    setTimeout(pollBatch, 400);
    return;
  }
  render(payload.plan);
  if (payload.stage === "done") {
    noticeEl.hidden = false;
    noticeEl.textContent = `New batch ready to review. Older batch groups are hidden.`;
  }
}

async function pollProgress() {
  const response = await fetch("/api/progress");
  const payload = await response.json();
  renderProgress(payload);
  if (payload.running) {
    applyBtn.disabled = true;
    setTimeout(pollProgress, 250);
    return;
  }
  render(payload.plan);
  if (payload.errors && payload.errors.length) {
    noticeEl.hidden = false;
    noticeEl.textContent = `Deleted ${payload.deleted.length} photos. ${payload.errors.length} could not be deleted.`;
  }
}

groupsEl.addEventListener("click", (event) => {
  const image = event.target;
  if (!(image instanceof HTMLImageElement) || !image.dataset.path) return;
  openLightbox(image.dataset.path);
});

document.getElementById("lightbox-close").addEventListener("click", closeLightbox);
document.getElementById("lightbox-prev").addEventListener("click", () => moveLightbox(-1));
document.getElementById("lightbox-next").addEventListener("click", () => moveLightbox(1));
lightbox.addEventListener("click", (event) => {
  if (event.target === lightbox) closeLightbox();
});

document.addEventListener("keydown", (event) => {
  if (lightbox.hidden) return;
  if (event.key === "Escape") closeLightbox();
  if (event.key === "ArrowLeft") moveLightbox(-1);
  if (event.key === "ArrowRight") moveLightbox(1);
});

groupsEl.addEventListener("change", async (event) => {
  const input = event.target;
  if (!(input instanceof HTMLInputElement) || !input.dataset.path) return;
  const response = await fetch("/api/select", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path: input.dataset.path, selected: input.checked }),
  });
  render(await response.json());
});

applyBtn.addEventListener("click", () => {
  confirmCopy.textContent = document.getElementById("bar-copy").textContent;
  confirmDialog.showModal();
});

confirmDialog.addEventListener("close", async () => {
  if (confirmDialog.returnValue !== "ok") return;
  applyBtn.disabled = true;
  progressEl.hidden = false;
  progressFill.style.width = "0%";
  progressCopy.textContent = "Starting deletion…";
  const response = await fetch("/api/apply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ confirm: true }),
  });
  const result = await response.json();
  if (!response.ok) {
    noticeEl.hidden = false;
    noticeEl.textContent = result.error || "Delete failed";
    applyBtn.disabled = false;
    return;
  }
  pollProgress();
});

startScanBtn.addEventListener("click", async () => {
  startScanBtn.disabled = true;
  batchProgress.hidden = false;
  batchProgressCopy.textContent = "Starting scan…";
  const response = await fetch("/api/start", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ size: 1000 }),
  });
  const result = await response.json();
  if (!response.ok) {
    noticeEl.hidden = false;
    noticeEl.textContent = result.error || "Could not start the scan";
    startScanBtn.disabled = false;
    return;
  }
  pollBatch();
});

nextBatchBtn.addEventListener("click", async () => {
  nextBatchBtn.disabled = true;
  batchProgress.hidden = false;
  batchFill.style.width = "0%";
  batchProgressCopy.textContent = "Starting next batch…";
  const response = await fetch("/api/next-batch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ size: 1000 }),
  });
  const result = await response.json();
  if (!response.ok) {
    noticeEl.hidden = false;
    noticeEl.textContent = result.error || "Could not start the next batch";
    nextBatchBtn.disabled = false;
    return;
  }
  pollBatch();
});

function renderDevice(device) {
  phoneConnected = Boolean(device && device.connected);
  deviceEl.classList.toggle("offline", !phoneConnected);
  const devices = (device && device.devices) || [];
  if (phoneConnected) {
    const current = devices.find((item) => item.serial === device.serial) || {};
    const model = current.model || device.serial || "phone";
    deviceCopy.textContent = device.paused
      ? `Connected to ${model}. Resuming ${device.pending || "processing"}…`
      : `Connected to ${model}.`;
    deviceList.innerHTML = "";
    return;
  }
  if (!devices.length) {
    deviceCopy.textContent = "Phone disconnected. Plug it in, then choose the device to continue.";
    deviceList.innerHTML = "";
    return;
  }
  deviceCopy.textContent = device.paused
    ? "Choose the device and connect it to resume processing."
    : "Connect a phone to see its photo review.";
  deviceList.innerHTML = devices.map((item) => {
    const label = `${item.model || item.serial} · ${item.state}`;
    const disabled = item.state !== "device" ? "disabled" : "";
    return `<button type="button" data-serial="${item.serial}" ${disabled}>Connect ${label}</button>`;
  }).join("");
}

async function pollDevice() {
  try {
    const response = await fetch("/api/device");
    const device = await response.json();
    const wasConnected = phoneConnected;
    renderDevice(device);
    if (wasConnected !== Boolean(device.connected)) {
      loadPlan();
    }
  } catch (error) {
    phoneConnected = false;
    deviceEl.classList.add("offline");
    deviceCopy.textContent = "Could not check the phone connection.";
  }
  setTimeout(pollDevice, 1500);
}

deviceList.addEventListener("click", async (event) => {
  const button = event.target;
  if (!(button instanceof HTMLButtonElement) || !button.dataset.serial) return;
  button.disabled = true;
  const response = await fetch("/api/device/connect", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ serial: button.dataset.serial }),
  });
  const device = await response.json();
  if (!response.ok) {
    deviceCopy.textContent = device.error || "Could not connect that device";
    button.disabled = false;
    return;
  }
  renderDevice(device);
  const plan = await fetch("/api/plan").then((item) => item.json());
  render(plan);
  if (plan.batch && plan.batch.running) pollBatch();
  if (plan.progress && plan.progress.running) pollProgress();
});

loadPlan();
pollDevice();
