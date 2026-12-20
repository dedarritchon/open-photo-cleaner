import { h, render } from "preact";
import { useEffect, useMemo, useState } from "preact/hooks";
import htm from "htm";

const html = htm.bind(h);

function mb(bytes) {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function groupNeedsReview(group) {
  if (group.members.some((member) => member.action === "review" || member.reasons.includes("score_too_close"))) {
    return true;
  }
  const kept = group.members.filter((member) => member.action === "keep");
  const dropped = group.members.filter((member) => member.action === "delete");
  if (kept.some((member) => member.reasons.includes("eyes_closed"))) return true;
  if (!kept.length || !dropped.length) return false;
  const cutoff = Math.min(...kept.map((member) => member.score));
  const bestDrop = Math.max(...dropped.map((member) => member.score));
  const gap = cutoff - bestDrop;
  return gap <= 5 || gap / Math.max(Math.abs(cutoff), 1) <= 0.05;
}

function reasonLabel(member) {
  const labels = {
    best_in_group: "Best shot in this group",
    kept_for_group_size: "Kept because the group is large",
    lower_quality_copy: "Weaker copy",
    blurry: "Looks blurry",
    eyes_closed: "Eyes look closed",
    blurry_unique: "Only copy, but looks blurry",
    last_remaining_in_group: "Last photo left in this group",
    score_too_close: "Score is too close to the kept photos",
    favorite: "Favorite on the phone",
  };
  const text = member.reasons.map((reason) => labels[reason] || reason).join(" · ");
  return member.current_batch ? text || "Kept" : `${text || "Kept"} · earlier batch`;
}

const STEP_LABELS = {
  preparing: "Prepare photos",
  pulling: "Pull photos",
  scoring: "Score photos",
  grouping: "Group similar photos",
};

function stepPercent(step) {
  if (!step || !step.total) return step && step.status === "done" ? 100 : 0;
  return Math.max(0, Math.min(100, Math.round((step.done / step.total) * 100)));
}

function deviceLabel(device, serial) {
  const current = ((device && device.devices) || []).find((item) => item.serial === serial) || {};
  return current.display_name || current.model || serial || "phone";
}

function App() {
  const [plan, setPlan] = useState(null);
  const [device, setDevice] = useState(null);
  const [notice, setNotice] = useState("");
  const [lightbox, setLightbox] = useState(null);
  const [confirmOpen, setConfirmOpen] = useState(false);

  const phoneConnected = Boolean(device && device.connected);
  const showPhotos = Boolean(plan && plan.show_photos !== false && phoneConnected);
  const batchRunning = Boolean(plan && plan.batch && plan.batch.running);
  const analyzed = plan ? (plan.batch ? plan.batch.analyzed_count : plan.photo_count) : 0;

  async function loadPlan() {
    const response = await fetch("/api/plan");
    const next = await response.json();
    setPlan(next);
    if (next.device) setDevice(next.device);
    if (next.batch && next.batch.running) pollBatch();
    if (next.progress && next.progress.running) pollProgress();
  }

  async function pollBatch() {
    const response = await fetch("/api/batch-progress");
    const payload = await response.json();
    setPlan((current) => ({ ...(current || {}), batch: payload, ...(payload.plan || {}) }));
    if (payload.running) {
      setTimeout(pollBatch, 400);
      return;
    }
    if (payload.plan) setPlan(payload.plan);
    if (payload.stage === "done") setNotice("New batch ready to review. Older groups are hidden.");
  }

  async function pollProgress() {
    const response = await fetch("/api/progress");
    const payload = await response.json();
    setPlan((current) => ({ ...(current || {}), progress: payload, ...(payload.plan || {}) }));
    if (payload.running) {
      setTimeout(pollProgress, 250);
      return;
    }
    if (payload.plan) setPlan(payload.plan);
    if (payload.errors && payload.errors.length) {
      setNotice(`Moved ${payload.deleted.length} photos to Gallery trash. ${payload.errors.length} could not be moved.`);
    }
  }

  async function pollDevice() {
    try {
      const response = await fetch("/api/device");
      const next = await response.json();
      setDevice((current) => {
        if (Boolean(current && current.connected) !== Boolean(next.connected)) loadPlan();
        return next;
      });
    } catch (error) {
      setDevice({ connected: false, devices: [], error: "Could not check the phone connection." });
    }
    setTimeout(pollDevice, 1500);
  }

  useEffect(() => {
    loadPlan();
    pollDevice();
  }, []);

  useEffect(() => {
    function onKey(event) {
      if (!lightbox) return;
      if (event.key === "Escape") setLightbox(null);
      if (event.key === "ArrowLeft") moveLightbox(-1);
      if (event.key === "ArrowRight") moveLightbox(1);
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [lightbox]);

  function openLightbox(group, path) {
    const items = group.members.map((member) => ({
      path: member.remote_path,
      preview: `/preview?path=${encodeURIComponent(member.remote_path)}`,
      copy: `${member.favorite ? "Favorite" : member.selected ? "Move" : "Keep"} · score ${member.score}`,
      favorite: Boolean(member.favorite),
    }));
    setLightbox({
      items,
      index: Math.max(0, items.findIndex((item) => item.path === path)),
    });
  }

  function moveLightbox(step) {
    setLightbox((current) => {
      if (!current) return current;
      return {
        ...current,
        index: (current.index + step + current.items.length) % current.items.length,
      };
    });
  }

  async function togglePhoto(path, selected) {
    const response = await fetch("/api/select", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path, selected }),
    });
    setPlan(await response.json());
  }

  async function connectDevice(serial) {
    const response = await fetch("/api/device/connect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ serial }),
    });
    const next = await response.json();
    if (!response.ok) {
      setNotice(next.error || "Could not connect that device");
      return;
    }
    setDevice(next);
    await loadPlan();
  }

  async function startScan() {
    const response = await fetch("/api/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ size: 1000 }),
    });
    const result = await response.json();
    if (!response.ok) {
      setNotice(result.error || "Could not start the scan");
      return;
    }
    pollBatch();
  }

  async function loadNextBatch() {
    const response = await fetch("/api/next-batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ size: 1000 }),
    });
    const result = await response.json();
    if (!response.ok) {
      setNotice(result.error || "Could not start the next batch");
      return;
    }
    pollBatch();
  }

  async function applyDeletes() {
    setConfirmOpen(false);
    const response = await fetch("/api/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: true }),
    });
    const result = await response.json();
    if (!response.ok) {
      setNotice(result.error || "Could not move the selected photos");
      return;
    }
    pollProgress();
  }

  const deviceCopy = useMemo(() => {
    if (!device) return "Checking phone connection…";
    if (device.error && !device.devices?.length) return device.error;
    if (phoneConnected) {
      const current = (device.devices || []).find((item) => item.serial === device.serial) || {};
      const model = deviceLabel(device, device.serial);
      return device.paused
        ? `Connected to ${model}. Resuming ${device.pending || "processing"}…`
        : `Connected to ${model}.`;
    }
    if (!(device.devices || []).length) {
      return device.paused
        ? "Phone disconnected. Plug it in and connect it to continue from where it left off."
        : "Phone disconnected. Plug it in, then choose the device to continue.";
    }
    return device.paused
      ? "Choose the device and connect it to resume processing."
      : "Connect a phone to see its photo review.";
  }, [device, phoneConnected]);

  const lightboxItem = lightbox ? lightbox.items[lightbox.index] : null;

  return html`
    <div class="app">
      <header class="top">
        <div>
          <p class="brand">Phone photo cleaner</p>
          <h1>Choose what stays on the phone</h1>
          <p class="lede">Compare similar shots, keep the stronger ones, and move the rest to Gallery trash after you confirm.</p>
        </div>
        ${showPhotos && plan ? html`
          <dl class="stats">
            <div><dt>Remaining</dt><dd>${plan.remaining_count ?? plan.photo_count}</dd></div>
            <div><dt>Groups</dt><dd>${plan.group_count}</dd></div>
            <div><dt>Selected</dt><dd>${plan.selected_count}</dd></div>
            <div><dt>Deleted</dt><dd>${plan.deleted_count ?? 0}</dd></div>
          </dl>
        ` : null}
      </header>

      <section class="panel ${phoneConnected ? "" : "offline"}">
        <div>
          <p>${deviceCopy}</p>
          ${!phoneConnected && device && device.devices ? html`
            <div class="device-list">
              ${device.devices.map((item) => html`
                <button
                  type="button"
                  disabled=${item.state !== "device"}
                  onClick=${() => connectDevice(item.serial)}
                >
                  Connect ${item.display_name || item.model || item.serial}
                </button>
              `)}
            </div>
          ` : null}
        </div>
      </section>

      ${showPhotos && plan ? html`
        <section class="panel">
          <div>
            <p>Analyzed ${analyzed} of ${plan.batch ? plan.batch.inventory_count : plan.photo_count} photos.</p>
            ${plan.batch && (plan.batch.running || ["done", "error", "paused"].includes(plan.batch.stage)) ? html`
              <ol class="steps">
                ${Object.entries(STEP_LABELS).map(([key, label]) => {
                  const step = (plan.batch.steps && plan.batch.steps[key]) || { done: 0, total: 0, status: "pending" };
                  const current = plan.batch.current && plan.batch.stage === key ? ` · ${plan.batch.current.split("/").pop()}` : "";
                  return html`
                    <li class="step ${step.status}">
                      <div class="step-head">
                        <span>${label}</span>
                        <span>${step.total ? `${step.done} / ${step.total}` : step.status === "done" ? "Done" : "Waiting"}</span>
                      </div>
                      <div class="track"><span style=${{ width: `${stepPercent(step)}%` }}></span></div>
                      ${current ? html`<p class="step-current">${current.slice(3)}</p>` : null}
                    </li>
                  `;
                })}
              </ol>
              ${plan.batch.stage === "error" || plan.batch.stage === "paused" ? html`<p>${plan.batch.error || "Batch failed"}</p>` : null}
            ` : null}
          </div>
          <div class="actions">
            ${analyzed === 0 ? html`
              <button type="button" disabled=${!phoneConnected || batchRunning} onClick=${startScan}>Start scan</button>
            ` : null}
            <button type="button" class="secondary" disabled=${batchRunning || !plan.next_batch_available || analyzed === 0} onClick=${loadNextBatch}>
              Load next 1000
            </button>
          </div>
        </section>
      ` : null}

      ${notice ? html`<p class="notice">${notice}</p>` : null}

      ${showPhotos && plan ? html`
        <main>
          ${!plan.groups.length ? html`
            <p class="empty">${analyzed === 0
              ? "Connect a phone and start a scan to review photos."
              : "No remaining photos need a decision. Deleted pictures are hidden."}</p>
          ` : plan.groups.map((group) => {
            const uncertain = groupNeedsReview(group);
            return html`
              <section class="group ${uncertain ? "uncertain" : ""}" key=${group.group_id}>
                <div class="group-head">
                  <h2>${group.size} similar photos</h2>
                  ${uncertain ? html`<span class="look-closer">Look closer</span>` : null}
                </div>
                <div class="shots">
                  ${group.members.map((member) => {
                    const klass = member.favorite ? "favorite" : member.selected ? "remove" : member.action === "review" ? "review" : "keep";
                    return html`
                      <article class="shot ${klass}" key=${member.remote_path}>
                        <div class="shot-photo">
                          <img
                            src=${member.thumb}
                            alt=""
                            onClick=${() => openLightbox(group, member.remote_path)}
                          />
                          ${member.favorite ? html`<span class="heart" aria-label="Favorite">♥</span>` : null}
                        </div>
                        <div class="meta">
                          <span class="badge ${klass}">${member.favorite ? "Favorite" : member.selected ? "Move" : member.action === "review" ? "Review" : "Keep"}</span>
                          <span>Score ${member.score}</span>
                        </div>
                        <p class="reasons">${reasonLabel(member)}</p>
                        <label class="toggle">
                          <input
                            type="checkbox"
                            checked=${member.selected}
                            disabled=${member.favorite}
                            onChange=${(event) => togglePhoto(member.remote_path, event.target.checked)}
                          />
                          ${member.favorite ? "Kept as favorite" : "Move to trash"}
                        </label>
                      </article>
                    `;
                  })}
                </div>
              </section>
            `;
          })}
        </main>
      ` : null}
    </div>

    ${showPhotos && plan ? html`
      <footer class="dock">
        <div>
          <p>${plan.selected_count
            ? `${plan.selected_count} ${plan.selected_count === 1 ? "photo" : "photos"} selected, ${mb(plan.selected_bytes)}.`
            : "No photos selected."}</p>
          ${plan.progress && (plan.progress.running || plan.progress.done) ? html`
            <div class="progress">
              <div class="track"><span style=${{ width: `${plan.progress.total ? Math.round((plan.progress.done / plan.progress.total) * 100) : 0}%` }}></span></div>
              <p>${plan.progress.running ? `Moving ${plan.progress.done} / ${plan.progress.total}` : `Moved ${plan.progress.deleted.length} photos`}</p>
            </div>
          ` : null}
        </div>
        <button
          type="button"
          class="danger"
          disabled=${plan.selected_count === 0 || Boolean(plan.progress && plan.progress.running) || batchRunning}
          onClick=${() => setConfirmOpen(true)}
        >
          Move selected to trash
        </button>
      </footer>
    ` : null}

    ${lightboxItem ? html`
      <div class="lightbox" onClick=${(event) => { if (event.target === event.currentTarget) setLightbox(null); }}>
        <button type="button" class="secondary close" onClick=${() => setLightbox(null)}>Close</button>
        <button type="button" class="nav" aria-label="Previous photo" onClick=${() => moveLightbox(-1)}>‹</button>
        <div class="lightbox-photo">
          <img src=${lightboxItem.preview} alt="" />
          ${lightboxItem.favorite ? html`<span class="heart" aria-label="Favorite">♥</span>` : null}
        </div>
        <button type="button" class="nav" aria-label="Next photo" onClick=${() => moveLightbox(1)}>›</button>
        <p>${lightbox.index + 1} / ${lightbox.items.length} · ${lightboxItem.copy}</p>
      </div>
    ` : null}

    ${confirmOpen && plan ? html`
      <div class="confirm-overlay" onClick=${(event) => { if (event.target === event.currentTarget) setConfirmOpen(false); }}>
        <dialog open>
          <h2>Move these photos to Gallery trash?</h2>
          <p>${plan.selected_count} ${plan.selected_count === 1 ? "photo" : "photos"} selected, ${mb(plan.selected_bytes)}.</p>
          <p>They go to the phone Gallery trash, where they can be restored for about 30 days.</p>
          <div class="dialog-actions">
            <button type="button" class="secondary" onClick=${() => setConfirmOpen(false)}>Cancel</button>
            <button type="button" class="danger" onClick=${applyDeletes}>Move to trash</button>
          </div>
        </dialog>
      </div>
    ` : null}
  `;
}

render(html`<${App} />`, document.getElementById("app"));
