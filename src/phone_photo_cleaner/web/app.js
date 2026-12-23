import { h, render } from "preact";
import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import htm from "htm";

const html = htm.bind(h);

function mb(bytes) {
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function space(bytes) {
  const value = Number(bytes) || 0;
  if (value >= 1024 * 1024 * 1024) return `${(value / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  return mb(value);
}

function groupNeedsReview(group) {
  if (group.members.some((member) => member.action === "review" || member.reasons.includes("score_too_close"))) {
    return true;
  }
  const kept = group.members.filter((member) => member.action === "keep");
  const dropped = group.members.filter((member) => member.action === "delete" && !member.reasons.includes("near_copy"));
  if (kept.some((member) => member.reasons.includes("eyes_closed"))) return true;
  if (!kept.length || !dropped.length) return false;
  const cutoff = Math.min(...kept.map((member) => member.score));
  const bestDrop = Math.max(...dropped.map((member) => member.score));
  const gap = cutoff - bestDrop;
  return gap <= 5 || gap / Math.max(Math.abs(cutoff), 1) <= 0.05;
}

const REASON_LABELS = {
  best_in_group: "Best shot in this group",
  kept_for_group_size: "Kept because the group is large",
  lower_quality_copy: "Weaker copy",
  near_copy: "Nearly identical, lower score",
  blurry: "Looks blurry",
  eyes_closed: "Eyes look closed",
  blurry_unique: "Only copy, but looks blurry",
  last_remaining_in_group: "Last photo left in this group",
  score_too_close: "Score is too close to the kept photos",
  favorite: "Favorite on the phone",
};

function detailReasons(member) {
  const decisions = (member.reasons || []).map((reason) => REASON_LABELS[reason] || reason);
  const scored = member.score_reasons || [];
  return [...decisions, ...scored];
}

function reasonLabel(member) {
  const text = member.reasons.map((reason) => REASON_LABELS[reason] || reason).join(" · ");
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

function batchDetail(batch) {
  if (!batch || !batch.running) return "";
  if (batch.stage === "preparing") return "Preparing the next photos.";
  if (batch.stage === "pulling") {
    const pulled = (batch.pulled || []).length;
    if (!pulled) return "Making previews on the phone. Copying starts as soon as the first photo is ready.";
    if (batch.total && batch.done >= batch.total) return "Checking the original files on the phone.";
    return "Making previews and copying them over as they finish.";
  }
  if (batch.stage === "scoring" && !batch.live) return "Scoring the first photo.";
  if (batch.stage === "grouping") return "Grouping similar photos.";
  return "";
}

function batchProgress(batch) {
  const steps = Object.entries(STEP_LABELS).map(([key, label]) => {
    const step = (batch && batch.steps && batch.steps[key]) || { done: 0, total: 0, status: "pending" };
    return { key, label, ...step, percent: stepPercent(step) };
  });
  const active = steps.find((step) => step.status === "active") || steps.find((step) => step.status !== "done") || steps[steps.length - 1];
  const doneSteps = steps.filter((step) => step.status === "done").length;
  const overall = Math.round(((doneSteps + (active && active.status === "active" ? active.percent / 100 : 0)) / steps.length) * 100);
  const current = batch && batch.current ? batch.current.split("/").pop() : "";
  return { steps, active, overall, current };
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
  const [deleteWatch, setDeleteWatch] = useState(false);
  const [autoConfirmOpen, setAutoConfirmOpen] = useState(false);
  const [flight, setFlight] = useState(null);
  const seenLive = useRef("");
  const seenPulled = useRef([]);

  const phoneConnected = Boolean(device && device.connected);
  const showPhotos = Boolean(plan && plan.show_photos !== false && phoneConnected);
  const batchRunning = Boolean(plan && plan.batch && plan.batch.running);
  const analyzed = plan ? (plan.folder_analyzed_count ?? (plan.batch ? plan.batch.analyzed_count : plan.photo_count)) : 0;
  const inventoryCount = plan ? (plan.folder_inventory_count ?? (plan.batch ? plan.batch.inventory_count : plan.photo_count)) : 0;

  async function loadPlan() {
    const response = await fetch("/api/plan");
    const next = await response.json();
    setPlan(next);
    if (next.device) setDevice(next.device);
    if (next.batch && next.batch.running) pollBatch();
    if (next.progress && next.progress.running) {
      setConfirmOpen(true);
      setDeleteWatch(true);
      pollProgress();
    }
    if (next.auto && next.auto.running) pollAuto();
  }

  async function pollAuto() {
    const response = await fetch("/api/plan");
    const next = await response.json();
    setPlan(next);
    if (next.device) setDevice(next.device);
    if (next.auto && next.auto.running) {
      setTimeout(pollAuto, 500);
      return;
    }
    if (next.auto && next.auto.stage === "done") {
      const permanent = Boolean(next.settings && next.settings.delete_permanently);
      setNotice(`Auto mode finished. ${permanent ? "Permanently deleted" : "Moved"} ${next.auto.deleted} recommended photos${permanent ? "" : " to trash"}.`);
    }
    if (next.auto && next.auto.error) setNotice(next.auto.error);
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
      setConfirmOpen(true);
      setDeleteWatch(true);
      setTimeout(pollProgress, 250);
      return;
    }
    if (payload.plan) setPlan(payload.plan);
    setConfirmOpen(true);
    setDeleteWatch(true);
  }

  async function pauseDeletes() {
    const response = await fetch("/api/apply/pause", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    const result = await response.json();
    setPlan((current) => ({ ...(current || {}), progress: { ...(current && current.progress), ...result } }));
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

  useEffect(() => {
    const liveName = plan && plan.batch && plan.batch.live ? plan.batch.live.name : "";
    const pulled = (plan && plan.batch && plan.batch.pulled) || [];
    if (liveName && liveName !== seenLive.current) {
      const card = seenPulled.current.find((item) => item.name === liveName) || { name: liveName, stamp: Date.now() };
      seenLive.current = liveName;
      setFlight(card);
      const timer = setTimeout(() => setFlight(null), 520);
      seenPulled.current = pulled;
      return () => clearTimeout(timer);
    }
    seenPulled.current = pulled;
  }, [plan && plan.batch && plan.batch.live && plan.batch.live.stamp, plan && plan.batch && plan.batch.pulled]);

  function openLightbox(group, path) {
    const items = group.members.map((member) => ({
      path: member.remote_path,
      preview: `/preview-score?path=${encodeURIComponent(member.remote_path)}`,
      copy: `${member.favorite ? "Favorite" : member.selected ? "Move" : "Keep"} · score ${member.score}`,
      favorite: Boolean(member.favorite),
      reasons: detailReasons(member),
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

  async function saveFolders(paths) {
    const response = await fetch("/api/paths", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paths }),
    });
    const result = await response.json();
    if (!response.ok) {
      setNotice(result.error || "Could not save the photo folders");
      return;
    }
    await loadPlan();
  }

  async function saveSettings(next) {
    const response = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(next),
    });
    const result = await response.json();
    if (!response.ok) {
      setNotice(result.error || "Could not save settings");
      return;
    }
    if (result.plan) setPlan(result.plan);
    setNotice("Settings saved. Groups were rebuilt from the photos already analyzed.");
  }

  async function startScan() {
    const response = await fetch("/api/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ size: plan?.settings?.batch_size || 1000 }),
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
      body: JSON.stringify({ size: plan?.settings?.batch_size || 1000 }),
    });
    const result = await response.json();
    if (!response.ok) {
      setNotice(result.error || "Could not start the next batch");
      return;
    }
    pollBatch();
  }

  async function startAuto() {
    setAutoConfirmOpen(false);
    const response = await fetch("/api/auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: true }),
    });
    const result = await response.json();
    if (!response.ok) {
      setNotice(result.error || "Could not start auto mode");
      return;
    }
    pollAuto();
  }

  async function stopAuto() {
    await fetch("/api/auto/stop", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  }

  async function applyDeletes() {
    setDeleteWatch(true);
    const response = await fetch("/api/apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: true }),
    });
    const result = await response.json();
    if (!response.ok) {
      setDeleteWatch(false);
      setNotice(result.error || "Could not move the selected photos");
      return;
    }
    setPlan((current) => ({ ...(current || {}), progress: result }));
    pollProgress();
  }

  function closeDeleteModal() {
    if (plan && plan.progress && plan.progress.running) return;
    setConfirmOpen(false);
    setDeleteWatch(false);
  }

  const iosPhone = Boolean(device && device.platform === "ios");
  const deviceCopy = useMemo(() => {
    if (!device) return "Checking phone connection…";
    if (device.error && !device.devices?.length) return device.error;
    if (phoneConnected) {
      const current = (device.devices || []).find((item) => item.serial === device.serial) || {};
      const model = deviceLabel(device, device.serial);
      if (plan && plan.resume_delete) return `Connected to ${model}. Confirm again to finish moving the remaining photos to trash.`;
      return device.paused
        ? `Connected to ${model}. Resuming ${device.pending || "processing"}…`
        : `Connected to ${model}.`;
    }
    if (!(device.devices || []).length) {
      return device.paused
        ? "Phone disconnected. Plug it in to continue from where it left off."
        : "Phone disconnected. Plug it in to continue.";
    }
    return device.paused
      ? "Waiting for the phone to reconnect…"
      : "Waiting for the phone…";
  }, [device, phoneConnected, plan]);

  const lightboxItem = lightbox ? lightbox.items[lightbox.index] : null;

  return html`
    <div class="app">
      <header class="top">
        <div class="brand-lockup">
          <img class="logo" src="/web/logo.png" alt="" />
          <h1>OPC</h1>
        </div>
        ${showPhotos && plan ? html`
          <dl class="stats">
            <div><dt>Remaining</dt><dd>${plan.remaining_count ?? plan.photo_count}</dd></div>
            <div><dt>Groups</dt><dd>${plan.group_count}</dd></div>
            <div><dt>Selected</dt><dd>${plan.selected_count}</dd></div>
            <div><dt>Deleted</dt><dd>${plan.deleted_count ?? 0}</dd></div>
            <div><dt>Saved</dt><dd>${space(plan.saved_bytes)}</dd></div>
            <div><dt>Local files</dt><dd>${space(plan.cache_bytes)}</dd></div>
          </dl>
        ` : null}
      </header>

      <section class="panel ${phoneConnected ? "" : "offline"}">
        <div>
          <p>${deviceCopy}</p>
        </div>
      </section>

      ${showPhotos && plan ? html`
        <section class="panel">
          <div>
            <p>Analyzed ${analyzed} of ${inventoryCount} photos.</p>
            ${plan.batch && (plan.batch.running || ["error", "paused"].includes(plan.batch.stage)) ? html`
              ${(() => {
                const progress = batchProgress(plan.batch);
                return html`
                  <div class="batch-meter">
                    <div class="batch-meter-head">
                      <span>${progress.active ? progress.active.label : "Batch"}</span>
                      <span>${progress.active && progress.active.total ? `${progress.active.done} / ${progress.active.total}` : `${progress.overall}%`}</span>
                    </div>
                    <div class="meter ${progress.active && progress.active.done === 0 ? "waiting" : "busy"}"><span style=${{ width: `${progress.active && progress.active.done === 0 ? 28 : progress.overall}%` }}></span></div>
                    ${batchDetail(plan.batch) ? html`<p class="step-current">${batchDetail(plan.batch)}</p>` : null}
                    <ol class="batch-stages">
                      ${progress.steps.map((step) => html`
                        <li class=${step.status}>${step.label}</li>
                      `)}
                    </ol>
                    ${progress.current ? html`<p class="step-current">${progress.current}</p>` : null}
                  </div>
                `;
              })()}
              ${plan.batch.stage === "error" || plan.batch.stage === "paused" ? html`<p>${plan.batch.error || "Batch failed"}</p>` : null}
            ` : null}
          </div>
          <label class="folder-select">
            Folder
            <select
              disabled=${batchRunning}
              value=${(plan.scan_paths || [])[0] || ""}
              onChange=${(event) => saveFolders([event.target.value])}
            >
              ${(plan.scan_folders || []).map((folder) => html`
                <option value=${folder.path}>${folder.label}</option>
              `)}
            </select>
          </label>
          <div class="actions">
            ${analyzed === 0 ? html`
              <button type="button" disabled=${!phoneConnected || batchRunning} onClick=${startScan}>Start scan</button>
            ` : null}
            ${plan.resume_delete ? html`
              <button type="button" class="danger" onClick=${() => setConfirmOpen(true)}>${plan.settings && plan.settings.delete_permanently ? "Confirm remaining delete" : "Confirm remaining trash"}</button>
            ` : null}
            <button type="button" class="secondary" disabled=${batchRunning || Boolean(plan.auto && plan.auto.running) || !plan.next_batch_available || analyzed === 0} onClick=${loadNextBatch}>
              Load next ${plan.settings ? plan.settings.batch_size : 1000}
            </button>
            ${plan.auto && plan.auto.running ? html`
              <button type="button" class="danger" onClick=${stopAuto}>Stop auto mode</button>
            ` : html`
              <button type="button" disabled=${!phoneConnected || batchRunning || analyzed === 0} onClick=${() => setAutoConfirmOpen(true)}>
                Auto mode
              </button>
            `}
          </div>
        </section>
      ` : null}

      ${plan && plan.settings ? html`
        <details class="panel settings">
          <summary>Cleanup settings</summary>
          <div class="settings-grid">
            <label>Photos per batch
              <input type="number" min="50" max="5000" value=${plan.settings.batch_size}
                onChange=${(event) => saveSettings({ ...plan.settings, batch_size: Number(event.target.value) })} />
              <span>How many new photos to pull and score when you load the next batch.</span>
            </label>
            <label>How similar photos must be to group
              <input type="number" min="1" max="24" value=${plan.settings.max_distance}
                onChange=${(event) => saveSettings({ ...plan.settings, max_distance: Number(event.target.value) })} />
              <span>Lower means only near-copies stay together. Higher groups more loosely similar shots. Default 8.</span>
            </label>
            <label>Maximum photos in one group
              <input type="number" min="2" max="80" value=${plan.settings.max_group_size}
                onChange=${(event) => saveSettings({ ...plan.settings, max_group_size: Number(event.target.value) })} />
              <span>Larger groups are split into smaller sets so unlike photos are not reviewed together.</span>
            </label>
            <label>Blur sensitivity
              <input type="number" min="10" max="200" value=${plan.settings.blur_threshold}
                onChange=${(event) => saveSettings({ ...plan.settings, blur_threshold: Number(event.target.value) })} />
              <span>Higher marks more photos as blurry. Default 60.</span>
            </label>
            <label>Seconds between burst shots
              <input type="number" min="2" max="900" value=${plan.settings.burst_window_seconds}
                onChange=${(event) => saveSettings({ ...plan.settings, burst_window_seconds: Number(event.target.value) })} />
              <span>Photos taken within this many seconds can be grouped even if the framing changed.</span>
            </label>
            <label>Minimum score gap before auto-delete
              <input type="number" min="0" max="50" step="0.5" value=${plan.settings.score_gap_min}
                onChange=${(event) => saveSettings({ ...plan.settings, score_gap_min: Number(event.target.value) })} />
              <span>A weaker copy is selected for trash only when its score is at least this far below the kept photo.</span>
            </label>
            <label class="check">
              <input type="checkbox" checked=${plan.settings.always_delete_blurry}
                onChange=${(event) => saveSettings({ ...plan.settings, always_delete_blurry: event.target.checked })} />
              <span>
                <strong>Always select blurry photos for trash</strong>
                ${" "}Unique blurry photos are normally left for review. Turn this on to select them automatically. Favorites are still kept.
              </span>
            </label>
            <label class="check">
              <input type="checkbox" checked=${Boolean(plan.settings.delete_permanently) || iosPhone}
                disabled=${iosPhone}
                onChange=${(event) => saveSettings({ ...plan.settings, delete_permanently: event.target.checked })} />
              <span>
                <strong>${iosPhone ? "iPhone deletes remove the photo file over USB" : "Delete permanently instead of using Gallery trash"}</strong>
                ${" "}${iosPhone
                  ? "A USB connection cannot move photos to Recently Deleted. Confirmed photos are removed from the iPhone. Favorites are still kept."
                  : "Off by default. When this is on, confirmed photos are removed immediately and cannot be restored from the phone trash. Favorites are still kept."}
              </span>
            </label>
          </div>
        </details>
      ` : null}

      ${notice ? html`<p class="notice">${notice}</p>` : null}

      ${showPhotos && plan && batchRunning ? html`
        <main class="batch-loading" aria-live="polite">
          <p class="batch-loading-label">Processing the next batch. The previous photos are hidden until this batch is ready.</p>
          ${(() => {
            const pulled = (plan.batch && plan.batch.pulled) || [];
            const scoring = plan.batch && plan.batch.stage === "scoring";
            const waiting = pulled.filter((card) => !flight || card.name !== flight.name);
            const visible = waiting.slice(-17);
            const cards = flight ? [...visible, flight] : waiting.slice(-18);
            if (!cards.length) return null;
            return html`
            <p class="pull-stack-label">${scoring ? "Scoring takes the top photo from this stack" : "Pulled photos stack up here"} · ${pulled.length} waiting</p>
            <section class="pull-stack" aria-label="Photos waiting to be scored">
              ${cards.map((card, index) => {
                const spin = `${(index - cards.length + 1) * 1.1}deg`;
                const leaving = Boolean(flight && card.name === flight.name);
                return html`
                <img
                  key=${card.name}
                  class=${leaving ? "departing" : ""}
                  src=${`/pull-card?name=${encodeURIComponent(card.name)}&t=${card.stamp}`}
                  alt=""
                  onError=${(event) => { event.currentTarget.style.visibility = "hidden"; }}
                  style=${{
                    left: `${16 + index * 14}px`,
                    transform: `rotate(${spin})`,
                    zIndex: leaving ? 30 : index + 1,
                    "--spin": spin,
                  }}
                />
              `;
              })}
            </section>
            `;
          })()}
          ${plan.batch && plan.batch.live ? html`
            <section class="live-score">
              <div class="live-score-photo">
                <img class=${flight ? "arriving" : ""} src=${`/live-score?t=${plan.batch.live.stamp}`} alt="" />
                <span class="scan-line" key=${plan.batch.live.stamp}></span>
              </div>
              <div>
                <p class="live-score-name">${plan.batch.live.name}</p>
                <p>Focus score ${plan.batch.live.sharpness}</p>
                <p>${plan.batch.live.face_count ? `${plan.batch.live.face_count} face${plan.batch.live.face_count === 1 ? "" : "s"} · eyes open ${Math.round(plan.batch.live.eyes_open_ratio * 100)}%` : "No face detected"}</p>
                <p class=${plan.batch.live.blurry ? "live-score-warn" : ""}>${plan.batch.live.blurry ? "Looks unfocused. Soft areas on the face are painted red." : "Focus looks usable. Green boxes mark a detected face."}</p>
              </div>
            </section>
          ` : html`<p class="batch-loading-label">${batchDetail(plan.batch) || "Working on the next photos."}</p>`}
        </main>
      ` : showPhotos && plan ? html`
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
                  <h2>Group ${group.group_id} · ${group.size} similar photos</h2>
                  ${uncertain ? html`<span class="look-closer">Look closer</span>` : null}
                </div>
                <div class="shots">
                  ${group.members.map((member) => {
                    const klass = member.favorite ? "favorite" : member.action === "delete" ? "remove" : member.action === "review" ? "review" : "keep";
                    return html`
                      <article class="shot ${klass}" key=${member.remote_path}>
                        <div class="shot-photo">
                          <img
                            src=${member.thumb}
                            alt=""
                            onClick=${() => openLightbox(group, member.remote_path)}
                            onError=${(event) => {
                              const img = event.currentTarget;
                              if (img.dataset.fallback) return;
                              img.dataset.fallback = "1";
                              img.src = `/preview?path=${encodeURIComponent(member.remote_path)}`;
                            }}
                          />
                          ${member.favorite ? html`<span class="heart" aria-label="Favorite">♥</span>` : null}
                        </div>
                        <div class="meta">
                          <span class="badge ${klass}">${member.favorite ? "Favorite" : member.action === "delete" ? "Move" : member.action === "review" ? "Review" : "Keep"}</span>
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
                          ${member.favorite ? "Kept as favorite" : plan.settings && plan.settings.delete_permanently ? "Delete permanently" : "Move to trash"}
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

    ${showPhotos && plan && !batchRunning ? html`
      <footer class="dock">
        <div>
          <p>${plan.selected_count
            ? `${plan.selected_count} ${plan.selected_count === 1 ? "photo" : "photos"} selected, ${mb(plan.selected_bytes)}.`
            : "No photos selected."}</p>
        </div>
        <button
          type="button"
          class="danger"
          disabled=${plan.selected_count === 0 || Boolean(plan.progress && plan.progress.running) || batchRunning || Boolean(plan.auto && plan.auto.running)}
          onClick=${() => setConfirmOpen(true)}
        >
          ${iosPhone || (plan.settings && plan.settings.delete_permanently) ? "Delete selected from the phone" : "Move selected to trash"}
        </button>
      </footer>
    ` : null}

    ${lightboxItem && !batchRunning ? html`
      <div class="lightbox" onClick=${(event) => { if (event.target === event.currentTarget) setLightbox(null); }}>
        <button type="button" class="secondary close" onClick=${() => setLightbox(null)}>Close</button>
        <button type="button" class="nav" aria-label="Previous photo" onClick=${() => moveLightbox(-1)}>‹</button>
        <div class="lightbox-body">
          <div class="lightbox-photo">
            <img src=${lightboxItem.preview} alt="" onError=${(event) => {
              const img = event.currentTarget;
              if (img.dataset.fallback) return;
              img.dataset.fallback = "1";
              img.src = `/preview?path=${encodeURIComponent(lightboxItem.path)}`;
            }} />
            ${lightboxItem.favorite ? html`<span class="heart" aria-label="Favorite">♥</span>` : null}
          </div>
          <ul class="lightbox-reasons">
            ${(lightboxItem.reasons || []).map((reason) => html`<li>${reason}</li>`)}
          </ul>
        </div>
        <button type="button" class="nav" aria-label="Next photo" onClick=${() => moveLightbox(1)}>›</button>
        <p>${lightbox.index + 1} / ${lightbox.items.length} · ${lightboxItem.copy}</p>
      </div>
    ` : null}

    ${autoConfirmOpen && plan ? html`
      <div class="confirm-overlay" onClick=${(event) => { if (event.target === event.currentTarget) setAutoConfirmOpen(false); }}>
        <dialog open>
          <h2>Run auto mode?</h2>
          <p>${plan.settings && plan.settings.delete_permanently
            ? "This permanently deletes the recommended photos in the current batch, then keeps loading and cleaning later batches until this folder is done."
            : "This trashes the recommended photos in the current batch, then keeps loading and cleaning later batches until this folder is done."}</p>
          <p>Photos marked Review, favorites, and anything you would normally keep are left alone. You can stop auto mode while it runs.</p>
          <div class="dialog-actions">
            <button type="button" class="secondary" onClick=${() => setAutoConfirmOpen(false)}>Cancel</button>
            <button type="button" class="danger" onClick=${startAuto}>Start auto mode</button>
          </div>
        </dialog>
      </div>
    ` : null}

    ${(confirmOpen || deleteWatch) && plan ? html`
      <div class="confirm-overlay" onClick=${(event) => { if (event.target === event.currentTarget) closeDeleteModal(); }}>
        <dialog open>
          ${deleteWatch ? html`
            ${(() => {
              const permanent = iosPhone || Boolean(plan.settings && plan.settings.delete_permanently);
              const progress = plan.progress || {};
              const running = Boolean(progress.running);
              const total = progress.total || 0;
              const done = progress.done || 0;
              const percent = total ? Math.round((done / total) * 100) : 0;
              const errors = progress.errors || [];
              const deleted = (progress.deleted || []).length;
              const paused = Boolean(progress.paused) || Boolean(plan.resume_delete && !running);
              const remaining = Math.max(0, (plan.selected_count || 0));
              return html`
                <h2>${running
                  ? (permanent ? "Permanently delete these photos?" : "Move these photos to Gallery trash?")
                  : paused
                    ? (permanent ? "Delete paused" : "Trash paused")
                    : (errors.length
                      ? (permanent ? "Delete finished with errors" : "Trash finished with errors")
                      : (permanent ? "Photos deleted" : "Photos moved to Gallery trash"))}</h2>
                ${running ? html`<p>${permanent
                  ? "They will be deleted immediately and cannot be restored from the phone trash."
                  : "They go to the phone Gallery trash, where they can be restored for about 30 days."}</p>` : null}
                <p class="delete-count">${running || paused ? `${done} / ${total}` : `${deleted} ${deleted === 1 ? "photo" : "photos"}`}</p>
                <div class="meter ${running && done === 0 ? "waiting" : running ? "busy" : ""}">
                  <span style=${{ width: `${running && done === 0 ? 28 : percent}%` }}></span>
                </div>
                <p class="delete-current">${running
                  ? (progress.current || "Working on the phone…")
                  : paused
                    ? `${deleted} already ${permanent ? "deleted" : "moved"}. ${remaining} still selected. Resume continues with those remaining photos.`
                    : (errors.length
                      ? `${errors.length} could not be ${permanent ? "deleted" : "moved"}.`
                      : (permanent ? "These photos were removed from the phone." : "They can be restored from Gallery trash for about 30 days."))}</p>
                ${running ? html`
                  <div class="dialog-actions">
                    <button type="button" class="secondary" onClick=${pauseDeletes} disabled=${progress.current === "Pausing"}>
                      ${progress.current === "Pausing" ? "Pausing…" : "Pause"}
                    </button>
                  </div>
                ` : html`
                  <div class="dialog-actions">
                    <button type="button" class="secondary" onClick=${closeDeleteModal}>Close</button>
                    ${paused ? html`<button type="button" class="danger" onClick=${applyDeletes}>Resume</button>` : null}
                  </div>
                `}
              `;
            })()}
          ` : html`
            <h2>${iosPhone || (plan.settings && plan.settings.delete_permanently) ? "Permanently delete these photos?" : "Move these photos to Gallery trash?"}</h2>
            <p>${plan.resume_delete
              ? `Confirm again to finish the interrupted ${plan.settings && plan.settings.delete_permanently ? "delete" : "trash"}.`
              : `${plan.selected_count} ${plan.selected_count === 1 ? "photo" : "photos"} selected, ${mb(plan.selected_bytes)}.`}</p>
            <p>${iosPhone
              ? "They will be removed from the iPhone over USB. This connection cannot place them in Recently Deleted."
              : plan.settings && plan.settings.delete_permanently
              ? "They will be deleted immediately and cannot be restored from the phone trash."
              : "They go to the phone Gallery trash, where they can be restored for about 30 days."}</p>
            <div class="dialog-actions">
              <button type="button" class="secondary" onClick=${closeDeleteModal}>Cancel</button>
              <button type="button" class="danger" onClick=${applyDeletes}>${iosPhone || (plan.settings && plan.settings.delete_permanently) ? "Delete permanently" : "Move to trash"}</button>
            </div>
          `}
        </dialog>
      </div>
    ` : null}
  `;
}

render(html`<${App} />`, document.getElementById("app"));
