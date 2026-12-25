const API = "/api";
const CSRF = window.CSRF_TOKEN;
// Server-provided upload ceiling (settings.MAX_UPLOAD_BYTES). On Vercel the
// platform rejects bodies over 4.5 MB before Django runs, so oversize files
// are refused here with a readable message instead of a cryptic edge 413.
const MAX_UPLOAD_BYTES = Number(window.MAX_UPLOAD_BYTES || 0) || 50 * 1024 * 1024;
const MAX_UPLOAD_MB = Math.max(1, Math.round(MAX_UPLOAD_BYTES / (1024 * 1024)));
// Large files are sliced into chunks below Vercel's request-body cap and
// relayed to Google Drive by the server (no browser-to-Google CORS needed).
const DRIVE_UPLOAD_CHUNK_BYTES = Number(window.DRIVE_UPLOAD_CHUNK_BYTES || 0) || 3 * 1024 * 1024;

const state = {
  subjects: [],
  currentSubject: null,
  draggedMaterial: null,
  draggedSubject: null,
};
let subjectDragJustEnded = 0;
let subjectOrderSaving = false;
let materialOrderSaving = false;
// Cross-topic moves PATCH a different endpoint than reorders; guard both so
// a move and a reorder cannot interleave and resurrect stale row positions.
let materialMoveSaving = false;
// Browsers may synthesize a click right after a drag ends; suppress opening
// the subject for that window only.
const DRAG_CLICK_SUPPRESS_MS = 300;
// Elements currently showing a drop indicator, so per-dragover cleanup only
// touches those nodes instead of sweeping the whole document.
let activeSubjectIndicators = [];
let activeMaterialIndicators = [];

// ---- Shared drag lifecycle -------------------------------------------------
// The HTML5 drag events (mouse) and the touch pointer layer below both go
// through these helpers, so state setup, indicators and cleanup are identical
// no matter which input started the drag.

function trackSubjectIndicator(element, className) {
  element.classList.add(className);
  activeSubjectIndicators.push([element, className]);
}

function trackMaterialIndicator(element, className) {
  element.classList.add(className);
  activeMaterialIndicators.push([element, className]);
}

function clearSubjectDropIndicators() {
  activeSubjectIndicators.forEach(([element, className]) =>
    element.classList.remove(className)
  );
  activeSubjectIndicators = [];
}

function clearMaterialDropIndicators() {
  activeMaterialIndicators.forEach(([element, className]) =>
    element.classList.remove(className)
  );
  activeMaterialIndicators = [];
}

function beginSubjectDrag(card) {
  if (subjectOrderSaving) return false;
  const id = Number(card.dataset.subjectId);
  const subject = state.subjects.find((item) => item.id === id);
  if (!subject) return false;
  state.draggedSubject = { id: subject.id, previousSubjects: [...state.subjects] };
  document.body.classList.add("drag-active");
  startDragAutoScroll();
  return true;
}

function endSubjectDrag(card) {
  state.draggedSubject = null;
  card?.classList.remove("is-dragging");
  clearSubjectDropIndicators();
  document.body.classList.remove("drag-active");
  stopDragAutoScroll();
}

function beginMaterialDrag(li) {
  if (materialOrderSaving || materialMoveSaving) return false;
  if (!Number(li.dataset.materialId)) return false;
  // Read the current topic from the li itself: a document may be moved
  // more than once without a reload, so the closure's original topicId
  // would be stale and reject valid subsequent moves.
  state.draggedMaterial = {
    materialId: Number(li.dataset.materialId),
    sourceTopicId: Number(li.dataset.topicId),
    subjectId: li.dataset.subjectId,
  };
  document.body.classList.add("drag-active");
  startDragAutoScroll();
  return true;
}

function endMaterialDrag(li) {
  state.draggedMaterial = null;
  li?.classList.remove("is-dragging");
  clearMaterialDropIndicators();
  document.body.classList.remove("drag-active");
  stopDragAutoScroll();
}

// ---- Auto-scroll during drag -----------------------------------------------
// When the pointer (mouse during HTML5 drags, finger during touch drags)
// enters an edge band of the viewport, scroll the window so off-screen drop
// targets become reachable. The dashboard scrolls with the window; the top
// band starts below the fixed navbar, since nothing under it can be a target.
const DRAG_AUTOSCROLL_EDGE = 48;
const DRAG_AUTOSCROLL_MAX_SPEED = 16; // px per frame at the very edge
let dragAutoScrollFrame = 0;
let dragAutoScrollPoint = null;

function noteDragPointerPosition(event) {
  dragAutoScrollPoint = { x: event.clientX, y: event.clientY };
}

function dragAutoScrollTopEdge() {
  const nav = document.querySelector(".navbar");
  const navBottom = nav ? nav.getBoundingClientRect().bottom : 0;
  return Math.max(DRAG_AUTOSCROLL_EDGE, navBottom + 12);
}

function startDragAutoScroll() {
  if (dragAutoScrollFrame) return;
  const step = () => {
    dragAutoScrollFrame = 0;
    const point = dragAutoScrollPoint;
    if (point) {
      let delta = 0;
      const topEdge = dragAutoScrollTopEdge();
      if (point.y < topEdge) {
        delta = -Math.ceil((1 - point.y / topEdge) * DRAG_AUTOSCROLL_MAX_SPEED);
      } else if (point.y > window.innerHeight - DRAG_AUTOSCROLL_EDGE) {
        const depth = point.y - (window.innerHeight - DRAG_AUTOSCROLL_EDGE);
        delta = Math.ceil((depth / DRAG_AUTOSCROLL_EDGE) * DRAG_AUTOSCROLL_MAX_SPEED);
      }
      if (delta) {
        window.scrollBy(0, delta);
        // A still finger emits no pointermove while the list scrolls under
        // it (HTML5 drags keep firing dragover), so re-run the hit test.
        if (touchDrag?.active) moveTouchDrag(point.x, point.y);
      }
    }
    dragAutoScrollFrame = requestAnimationFrame(step);
  };
  dragAutoScrollFrame = requestAnimationFrame(step);
}

function stopDragAutoScroll() {
  if (dragAutoScrollFrame) cancelAnimationFrame(dragAutoScrollFrame);
  dragAutoScrollFrame = 0;
  dragAutoScrollPoint = null;
}

// Landing pulse: briefly rings the element that just received a drop.
// Timer-based rather than animationend so the class cannot get stuck when
// animations are disabled (prefers-reduced-motion).
function pulseDropLanding(element) {
  if (!element) return;
  clearTimeout(element.dropLandingTimer);
  element.classList.remove("drop-landing");
  void element.offsetWidth; // restart the pulse if it is still running
  element.classList.add("drop-landing");
  element.dropLandingTimer = setTimeout(
    () => element.classList.remove("drop-landing"),
    650
  );
}

function getBubbleSelection() {
  try {
    const saved = JSON.parse(localStorage.getItem("studyhub:bubble-selection") || "null");
    if (saved && Array.isArray(saved.topics)) {
      return {
        topics: saved.topics.map(Number),
        materials: (saved.materials || []).map(Number),
        subjects: (saved.subjects || []).map(Number),
      };
    }
    return {topics: (saved || []).map(Number), materials: [], subjects: []};
  } catch (err) { return {topics: [], materials: [], subjects: []}; }
}
function setBubbleSelection(selection) {
  const prev = getBubbleSelection();
  const next = {
    topics: [...new Set((selection.topics ?? prev.topics).map(Number))],
    materials: [...new Set((selection.materials ?? prev.materials).map(Number))],
    subjects: [...new Set((selection.subjects ?? prev.subjects).map(Number))],
  };
  try { localStorage.setItem("studyhub:bubble-selection", JSON.stringify(next)); } catch (err) {}
  updateBubbleShare();
  syncDashboardCheckboxes();
  updateDashboardSelectionBar();
}
async function openDashboardCombined() {
  const sel = getBubbleSelection();
  let materialIds = [...sel.materials];
  // Expand topics to their materials
  if (sel.topics.length) {
    try {
      const allTopics = await api(`${API}/topics/`);
      const selectedTopics = allTopics.filter((t) => sel.topics.includes(t.id));
      const matsByTopic = await Promise.all(selectedTopics.map((t) => api(`${API}/materials/?topic=${t.id}`)));
      const topicMats = matsByTopic.flat().map((m) => m.id);
      materialIds = [...new Set([...materialIds, ...topicMats])];
    } catch (e) {}
  }
  if (!materialIds.length) {
    alert("Select at least one document or topic to view.");
    return;
  }
  // Tell the combined viewer where it was opened from so its back link
  // returns to this subject's topics page (not the shared list).
  const params = new URLSearchParams({
    materials: materialIds.join(","),
    from: "topics",
  });
  if (state.currentSubject) params.set("subject", String(state.currentSubject.id));
  const dest = `/shared/combined/?${params.toString()}`;
  // Opening the combined viewer consumes the selection: clear it first so
  // the dashboard is not still ticked when the user comes back.
  setBubbleSelection({ topics: [], materials: [], subjects: [] });
  try { window.__studyhubArmReturn && window.__studyhubArmReturn(dest); } catch (e) {}
  window.location.href = dest;
}
function updateBubbleShare() {
  // Legacy bubble at bottom right removed – keep for backward compat but hide if exists
  const bubble = document.getElementById("bubble-share");
  if (bubble) bubble.classList.add("hidden");
}
function updateDashboardSelectionBar() {
  const bar = document.getElementById("dashboard-selection-bar");
  const countEl = document.getElementById("dashboard-selection-count");
  const openBtn = document.getElementById("dashboard-open-combined");
  const shareBtn = document.getElementById("dashboard-share-action");
  const deleteBtn = document.getElementById("dashboard-delete-action");
  if (!bar || !countEl) return;
  const sel = getBubbleSelection();
  const docCount = sel.topics.length + sel.materials.length;
  const count = docCount + sel.subjects.length;
  const hasSelection = count > 0;
  const hasDocs = docCount > 0;
  bar.classList.toggle("hidden", !hasSelection);
  countEl.textContent = String(count);
  if (openBtn) {
    openBtn.classList.toggle("hidden", !hasDocs);
    openBtn.disabled = !hasDocs;
  }
  // Empty subjects can be deleted/cleared, but not shared or opened in the
  // combined viewer because they contain no topics or documents.
  if (shareBtn) shareBtn.classList.toggle("hidden", !hasDocs);
  if (deleteBtn) deleteBtn.classList.toggle("hidden", !hasSelection);
  // Update share href
  if (shareBtn) {
    if (hasDocs) shareBtn.href = `/share/bubble/?topics=${sel.topics.join(",")}&materials=${sel.materials.join(",")}`;
    else shareBtn.removeAttribute("href");
  }
}

function syncDashboardCheckboxes() {
  const sel = getBubbleSelection();
  const topicSet = new Set(sel.topics);
  const matSet = new Set(sel.materials);
  const subjectSet = new Set(sel.subjects);
  document.querySelectorAll(".bubble-topic-select").forEach((cb) => {
    const tid = Number(cb.dataset.topicId);
    cb.checked = topicSet.has(tid);
    // topic indeterminate if some of its docs checked
    const topicId = cb.dataset.topicId;
    const childMats = Array.from(document.querySelectorAll(`.bubble-material-select[data-topic-id="${topicId}"]`));
    if (childMats.length) {
      const all = childMats.every((c) => matSet.has(Number(c.dataset.materialId)));
      const some = childMats.some((c) => matSet.has(Number(c.dataset.materialId)));
      cb.indeterminate = !cb.checked && some;
      if (all && !cb.checked) {
        // if all docs checked but topic not checked, reflect as checked? 
        // Keep topic checked only if explicitly in selection; otherwise indeterminate is enough
      }
    }
  });
  document.querySelectorAll(".bubble-material-select").forEach((cb) => {
    const mid = Number(cb.dataset.materialId);
    cb.checked = matSet.has(mid);
  });
  document.querySelectorAll(".subject-select-input").forEach((cb) => {
    const sid = Number(cb.dataset.subjectId);
    if (!sid) return;
    if (cb.dataset.empty === "1") {
      cb.checked = subjectSet.has(sid);
      cb.indeterminate = false;
      return;
    }
    const topicsInSubject = Array.from(document.querySelectorAll(`.bubble-topic-select[data-subject-id="${sid}"]`)).map((c) => Number(c.dataset.topicId));
    const matsInSubject = Array.from(document.querySelectorAll(`.bubble-material-select[data-subject-id="${sid}"]`)).map((c) => Number(c.dataset.materialId));
    if (!topicsInSubject.length && !matsInSubject.length) return;
    const allTopics = topicsInSubject.every((id) => topicSet.has(id));
    const allMats = matsInSubject.every((id) => matSet.has(id));
    const someTopics = topicsInSubject.some((id) => topicSet.has(id));
    const someMats = matsInSubject.some((id) => matSet.has(id));
    const all = allTopics && allMats;
    const some = someTopics || someMats;
    cb.checked = all;
    cb.indeterminate = !all && some;
  });
}

function getCookie(name) {
  const value = `; ${document.cookie}`;
  const parts = value.split(`; ${name}=`);
  if (parts.length === 2) return parts.pop().split(";").shift();
  return CSRF;
}

function flattenApiError(data) {
  if (data == null) return "";
  if (typeof data === "string") return data;
  if (typeof data !== "object") return String(data);
  if (data.detail) return String(data.detail);
  if (data.error) return String(data.error);
  const parts = [];
  Object.entries(data).forEach(([key, value]) => {
    const text = Array.isArray(value) ? value.join(" ") : String(value);
    if (text) parts.push(key === "non_field_errors" ? text : `${key}: ${text}`);
  });
  return parts.join(" · ") || JSON.stringify(data);
}

async function api(url, options = {}) {
  const opts = {
    headers: { "X-CSRFToken": getCookie("csrftoken") },
    credentials: "same-origin",
    ...options,
  };
  const res = await fetch(url, opts);
  if (res.status === 204) return null;
  if (!res.ok) {
    let detail = "";
    try {
      detail = flattenApiError(await res.json());
    } catch (e) {}
    // Platform-level failures (Vercel edge/function) arrive as HTML, so
    // translate the statuses users actually hit into actionable text.
    if (res.status === 413) {
      detail = `File too large for the server (max ${MAX_UPLOAD_MB} MB${detail ? ` — ${detail}` : ""}). Compress it or split it into smaller files.`;
    } else if ((res.status === 504 || res.status === 502) && !detail) {
      detail = `The server took too long to respond. Your file may already have uploaded — check the topic list, or try again with a smaller file.`;
    } else if (res.status === 429) {
      detail = "Too many requests — wait a moment and try again.";
    }
    throw new Error(detail || res.statusText || `Request failed (${res.status})`);
  }
  return res.json();
}

function esc(text) {
  const div = document.createElement("div");
  div.textContent = text ?? "";
  return div.innerHTML;
}

function showInstantToast(message, tone = "success") {
  let host = document.getElementById("instant-toast-host");
  if (!host) {
    host = document.createElement("div");
    host.id = "instant-toast-host";
    host.setAttribute("aria-live", "polite");
    document.body.appendChild(host);
  }
  const el = document.createElement("div");
  el.className = `instant-toast instant-toast--${tone}`;
  el.textContent = message;
  host.appendChild(el);
  requestAnimationFrame(() => el.classList.add("is-visible"));
  setTimeout(() => {
    el.classList.remove("is-visible");
    setTimeout(() => el.remove(), 280);
  }, 2600);
}

/* ---------- Subjects ---------- */

async function loadSubjects() {
  state.subjects = await api(`${API}/subjects/`);
  renderSubjects();
}

// Build one subject card (shared by the initial render and by subject
// creation, so a new subject swaps its placeholder in place instead of
// reloading/rebuilding the whole grid — the old reload was the flicker).
function buildSubjectCard(s) {
  const card = document.createElement("div");
  card.className = "subject-card";
  card.dataset.subjectId = s.id;
  card.draggable = true;
  const isEmptySubject = !(s.topic_count ?? 0) && !(s.material_count ?? 0);
  card.innerHTML = `
    <span class="subject-drag-handle" title="Drag to reorder subject" aria-hidden="true">
      <svg viewBox="0 0 10 16" width="10" height="16" fill="currentColor" focusable="false">
        <circle cx="2" cy="3" r="1.25"/><circle cx="8" cy="3" r="1.25"/>
        <circle cx="2" cy="8" r="1.25"/><circle cx="8" cy="8" r="1.25"/>
        <circle cx="2" cy="13" r="1.25"/><circle cx="8" cy="13" r="1.25"/>
      </svg>
    </span>
    <label class="subject-select" title="${isEmptySubject ? "Select subject" : "Select all items in this subject"}">
      <input type="checkbox" class="subject-select-input" data-subject-id="${s.id}" data-empty="${isEmptySubject ? "1" : "0"}" aria-label="${isEmptySubject ? `Select subject ${esc(s.name)}` : "Select all items in this subject"}">
    </label>
    <h3>${esc(s.name)}</h3>
    <p class="subject-meta">${esc(s.class_level)}</p>
    <p class="subject-meta">${s.topic_count ?? 0} topics · ${s.material_count ?? 0} files</p>`;
  const subjectSelect = card.querySelector(".subject-select-input");
  subjectSelect.addEventListener("click", (e) => e.stopPropagation());
  subjectSelect.addEventListener("change", async () => {
    subjectSelect.disabled = true;
    try {
      const selection = getBubbleSelection();
      if (isEmptySubject) {
        // Empty subjects have no topics/documents to tick, so remember the
        // subject itself; the selection bar then offers Delete and Clear.
        if (subjectSelect.checked) {
          setBubbleSelection({ ...selection, subjects: [...selection.subjects, s.id] });
        } else {
          setBubbleSelection({ ...selection, subjects: selection.subjects.filter((id) => id !== s.id) });
        }
        return;
      }
      const topics = (await api(`${API}/topics/`)).filter((topic) => topic.subject === s.id);
      const materials = (await Promise.all(topics.map((topic) => api(`${API}/materials/?topic=${topic.id}`)))).flat();
      if (subjectSelect.checked) {
        setBubbleSelection({topics: [...selection.topics, ...topics.map((topic) => topic.id)], materials: [...selection.materials, ...materials.map((material) => material.id)]});
      } else {
        const topicIds = new Set(topics.map((topic) => topic.id));
        const materialIds = new Set(materials.map((material) => material.id));
        setBubbleSelection({topics: selection.topics.filter((id) => !topicIds.has(id)), materials: selection.materials.filter((id) => !materialIds.has(id))});
      }
      // also update UI checkboxes in current panel if open
      if (state.currentSubject && state.currentSubject.id === s.id) {
        document.querySelectorAll(".bubble-topic-select").forEach((cb) => { cb.checked = subjectSelect.checked; });
        document.querySelectorAll(".bubble-material-select").forEach((cb) => { cb.checked = subjectSelect.checked; });
        // also need to ensure topic indeterminate cleared
        document.querySelectorAll(".bubble-topic-select, .bubble-material-select, .subject-select-input").forEach((cb) => cb.indeterminate = false);
        // re-sync via bubble
        const sel = getBubbleSelection();
        // ensure all topic/material checkboxes reflect
        syncDashboardCheckboxes();
      }
    } finally { subjectSelect.disabled = false; }
  });
  const subjectDragHandle = card.querySelector(".subject-drag-handle");
  if (subjectDragHandle) {
    subjectDragHandle.addEventListener("click", (event) => event.stopPropagation());
  }
  card.addEventListener("dragstart", (event) => {
    // Dragging the checkbox row should not pick up the whole subject card.
    if (event.target.closest("input")) {
      event.preventDefault();
      return;
    }
    if (!beginSubjectDrag(card)) {
      event.preventDefault();
      return;
    }
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", `subject:${s.id}`);
    setTimeout(() => card.classList.add("is-dragging"), 0);
  });
  card.addEventListener("dragend", () => {
    endSubjectDrag(card);
    subjectDragJustEnded = Date.now();
  });
  card.addEventListener("click", () => {
    // A drag finishes with a click in some browsers; don't open the subject.
    if (Date.now() - subjectDragJustEnded < DRAG_CLICK_SUPPRESS_MS) return;
    openSubject(s);
  });
  // The card is a click target, so it must also work from the keyboard.
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.setAttribute("aria-label", `Open subject ${s.name}`);
  card.addEventListener("keydown", (event) => {
    // Ignore keys bubbling up from the checkbox (or any other control).
    if (event.target !== card) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openSubject(s);
    }
  });
  return card;
}

// Subjects are listed by the server in their owner-saved order, and a new
// subject is appended at the end (its server-assigned order is max + 1).
function insertSubjectSorted(subject) {
  let idx = state.subjects.findIndex((s) => s.id === subject.id);
  if (idx !== -1) {
    state.subjects[idx] = subject;
    return idx;
  }
  state.subjects.push(subject);
  return state.subjects.length - 1;
}

function insertSubjectCard(card, subject) {
  const grid = document.getElementById("subjects-grid");
  if (!grid) return;
  const empty = grid.querySelector(".empty-state");
  if (empty) empty.remove();
  const idx = state.subjects.findIndex((s) => s.id === subject.id);
  const cards = Array.from(grid.querySelectorAll(".subject-card:not(.optimistic-item)"));
  if (idx >= 0 && cards[idx]) grid.insertBefore(card, cards[idx]);
  else grid.appendChild(card);
}

// Gently bring a newly created card into view only if it is off-screen;
// never reshuffle the page around the user.
function scrollCardIntoViewIfNeeded(card) {
  if (!card) return;
  const rect = card.getBoundingClientRect();
  if (rect.bottom > window.innerHeight || rect.top < 0) {
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    card.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "nearest" });
  }
}

function renderSubjects() {
  const grid = document.getElementById("subjects-grid");
  grid.innerHTML = "";
  if (!state.subjects.length) {
    grid.innerHTML =
      '<div class="empty-state">No subjects yet. Click <strong>+ New Subject</strong> to create your first one and start organizing.</div>';
    return;
  }
  state.subjects.forEach((s) => {
    grid.appendChild(buildSubjectCard(s));
  });
  syncDashboardCheckboxes();
  const initialId = Number(window.INITIAL_SUBJECT_ID || 0);
  const initialSubject = state.subjects.find((subject) => subject.id === initialId);
  if (initialSubject) openSubject(initialSubject, false);
}

function syncSubjectsFromGrid() {
  const grid = document.getElementById("subjects-grid");
  if (!grid) return;
  const byId = new Map(state.subjects.map((subject) => [subject.id, subject]));
  state.subjects = Array.from(
    grid.querySelectorAll(".subject-card:not(.optimistic-item)")
  )
    .map((card) => byId.get(Number(card.dataset.subjectId)))
    .filter(Boolean);
}

// Resolve the card the pointer is over. The pointer can also land in the
// small gap between cards: resolve that to the nearest card so a drop in the
// gap still reorders in the drag direction instead of jumping to the end of
// the grid. Accepts any {clientX, clientY, target}-like event so the touch
// layer can reuse it.
function subjectDropTarget(grid, event) {
  const card = event.target?.closest?.(".subject-card:not(.optimistic-item)");
  if (card && grid.contains(card)) return card;
  const draggedCard = state.draggedSubject
    ? grid.querySelector(
        `.subject-card[data-subject-id="${state.draggedSubject.id}"]`
      )
    : null;
  const others = Array.from(
    grid.querySelectorAll(".subject-card:not(.optimistic-item)")
  ).filter((candidate) => candidate !== draggedCard);
  if (!others.length) return null;
  const rects = others.map((candidate) => ({
    card: candidate,
    rect: candidate.getBoundingClientRect(),
  }));
  const lowest = Math.max(...rects.map(({ rect }) => rect.bottom));
  // Whitespace below every card is the "append at the end" zone.
  if (event.clientY > lowest) return null;
  let nearest = null;
  let bestDistance = Infinity;
  rects.forEach(({ card: candidate, rect }) => {
    const dx = Math.max(rect.left - event.clientX, 0, event.clientX - rect.right);
    const dy = Math.max(rect.top - event.clientY, 0, event.clientY - rect.bottom);
    const distance = dx * dx + dy * dy;
    if (distance < bestDistance) {
      bestDistance = distance;
      nearest = candidate;
    }
  });
  return nearest;
}

// Shared by the grid dragover handler and the touch layer: clears previous
// indicators and highlights where the dragged card would land.
function showSubjectDropState(grid, event) {
  if (!state.draggedSubject) return false;
  clearSubjectDropIndicators();
  const draggedCard = grid.querySelector(
    `.subject-card[data-subject-id="${state.draggedSubject.id}"]`
  );
  const target = subjectDropTarget(grid, event);
  if (!target || !draggedCard) return false;
  if (target === draggedCard) return false;
  const cards = Array.from(
    grid.querySelectorAll(".subject-card:not(.optimistic-item)")
  );
  const draggedIndex = cards.indexOf(draggedCard);
  const targetIndex = cards.indexOf(target);
  // Direction-independent insertion: dropping on an earlier card puts the
  // dragged card before it (up/left), dropping on a later card puts it
  // after it (down/right). The whole target card is a valid drop zone.
  trackSubjectIndicator(
    target,
    targetIndex < draggedIndex ? "subject-drop-before" : "subject-drop-after"
  );
  return true;
}

// Perform the drop: place the dragged card and persist the new order.
// Returns true when the drop was handled.
function dropSubjectOnGrid(grid, event) {
  const dragged = state.draggedSubject;
  if (!dragged) return false;
  const draggedCard = grid.querySelector(
    `.subject-card[data-subject-id="${dragged.id}"]`
  );
  const target = subjectDropTarget(grid, event);
  clearSubjectDropIndicators();
  if (!draggedCard) return false;
  if (target === draggedCard) return false;
  if (target) {
    const cards = Array.from(
      grid.querySelectorAll(".subject-card:not(.optimistic-item)")
    );
    const draggedIndex = cards.indexOf(draggedCard);
    const targetIndex = cards.indexOf(target);
    if (targetIndex < draggedIndex) {
      grid.insertBefore(draggedCard, target);
    } else {
      grid.insertBefore(draggedCard, target.nextSibling);
    }
  } else {
    grid.appendChild(draggedCard);
  }
  pulseDropLanding(draggedCard);
  syncSubjectsFromGrid();
  state.draggedSubject = null;
  const orderChanged = state.subjects.some(
    (subject, index) => subject.id !== dragged.previousSubjects[index]?.id
  );
  if (orderChanged) persistSubjectOrder(dragged.previousSubjects);
  return true;
}

function setupSubjectGridDragAndDrop() {
  const grid = document.getElementById("subjects-grid");
  if (!grid) return;
  grid.addEventListener("dragover", (event) => {
    if (!state.draggedSubject) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    showSubjectDropState(grid, event);
  });
  grid.addEventListener("dragleave", (event) => {
    if (!state.draggedSubject) return;
    if (!grid.contains(event.relatedTarget)) clearSubjectDropIndicators();
  });
  grid.addEventListener("drop", (event) => {
    if (!state.draggedSubject) return;
    event.preventDefault();
    dropSubjectOnGrid(grid, event);
  });
}

async function persistSubjectOrder(previousSubjects) {
  subjectOrderSaving = true;
  try {
    await api(`${API}/subjects/reorder/`, {
      method: "POST",
      headers: { ...opts_headers(), "Content-Type": "application/json" },
      body: JSON.stringify({ order: state.subjects.map((subject) => subject.id) }),
    });
    showInstantToast("Subject order saved");
  } catch (err) {
    state.subjects = previousSubjects;
    const grid = document.getElementById("subjects-grid");
    if (grid) {
      const cardsById = new Map(
        Array.from(grid.querySelectorAll(".subject-card:not(.optimistic-item)")).map(
          (card) => [Number(card.dataset.subjectId), card]
        )
      );
      state.subjects.forEach((subject) => {
        const card = cardsById.get(subject.id);
        if (card) grid.appendChild(card);
      });
    }
    showInstantToast(`Could not save subject order: ${err.message}`, "error");
  } finally {
    subjectOrderSaving = false;
  }
}

async function createSubject(e) {
  e.preventDefault();
  const form = e.target;
  const data = Object.fromEntries(new FormData(form));
  const btn = form.querySelector('button[type="submit"]');
  const origText = btn ? btn.textContent : "";
  // ── Instant optimistic placeholder (appended, never prepended into a
  // list-wide reshuffle) ────────────────────────────────────────────────
  const grid = document.getElementById("subjects-grid");
  let placeholder = null;
  if (grid && data.name) {
    const empty = grid.querySelector(".empty-state");
    if (empty) empty.remove();
    placeholder = document.createElement("div");
    placeholder.className = "subject-card optimistic-item";
    placeholder.innerHTML = `<h3>${esc(data.name)}</h3><p class="subject-meta">${esc(data.class_level || "")}</p><p class="subject-meta"><span class="badge badge-optimistic">Creating ✓</span></p>`;
    placeholder.style.opacity = "0.72";
    grid.appendChild(placeholder);
  }
  form.reset();
  form.classList.add("hidden");
  if (btn) { btn.disabled = true; btn.textContent = "Creating…"; }
  showInstantToast(data.name ? `Subject “${data.name}” created — syncing…` : "Subject created — syncing…");
  try {
    const created = await api(`${API}/subjects/`, {
      method: "POST",
      headers: { ...opts_headers(), "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
    if (placeholder) placeholder.remove();
    if (created && created.id) {
      // Swap the placeholder for the real card, in place, at its sorted
      // position — NO loadSubjects() reload (that rebuilt the whole grid,
      // re-animated every card and yanked the scroll position).
      insertSubjectSorted(created);
      const card = buildSubjectCard(created);
      insertSubjectCard(card, created);
      syncDashboardCheckboxes();
      scrollCardIntoViewIfNeeded(card);
    } else {
      await loadSubjects();
    }
  } catch (err) {
    if (placeholder) { const b = placeholder.querySelector(".badge-optimistic"); if (b) b.textContent = "Failed"; placeholder.classList.add("optimistic-failed"); }
    showInstantToast(`Could not create subject: ${err.message}`, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = origText; }
  }
}

function opts_headers() {
  return { "X-CSRFToken": getCookie("csrftoken") };
}

/* ---------- Subject panel ---------- */

async function openSubject(subject, updateUrl = true) {
  state.currentSubject = subject;
  document.getElementById("dashboard-header").classList.add("hidden");
  if (updateUrl && location.pathname !== `/dashboard/subject/${subject.id}/`) {
    history.pushState({ subjectId: subject.id }, "", `/dashboard/subject/${subject.id}/`);
  }
  document.getElementById("subjects-grid").classList.add("hidden");
  document.getElementById("btn-new-subject").classList.add("hidden");
  document.getElementById("subject-form").classList.add("hidden");
  document.getElementById("subject-panel").classList.remove("hidden");

  document.getElementById("panel-title").textContent = subject.name;
  document.getElementById("panel-meta").textContent = `Class: ${subject.class_level}`;
  document.getElementById("open-viewer").href = `/viewer/subject/${subject.id}/`;

  await loadTopics(subject.id);
}

async function renameSubject() {
  const subject = state.currentSubject;
  if (!subject) return;
  const form = document.getElementById("rename-form");
  const input = document.getElementById("rename-input");
  document.getElementById("rename-class-input").value = subject.class_level || "";
  document.getElementById("panel-title").classList.add("hidden");
  form.classList.remove("hidden");
  input.value = subject.name;
  input.focus();
  input.select();
}

function closeRenameForm() {
  document.getElementById("rename-form").classList.add("hidden");
  document.getElementById("panel-title").classList.remove("hidden");
}

async function submitRename(e) {
  e.preventDefault();
  const subject = state.currentSubject;
  if (!subject) return;
  const newName = document.getElementById("rename-input").value.trim();
  const newClass = document.getElementById("rename-class-input").value.trim();
  const changed =
    (newName && newName !== subject.name) ||
    (newClass && newClass !== (subject.class_level || ""));
  if (!newName) {
    closeRenameForm();
    return;
  }
  if (!changed) {
    closeRenameForm();
    return;
  }
  const body = {};
  if (newName !== subject.name) body.name = newName;
  if (newClass !== (subject.class_level || "")) body.class_level = newClass;
  try {
    const updated = await api(`${API}/subjects/${subject.id}/`, {
      method: "PATCH",
      headers: { ...opts_headers(), "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    updated.color = updated.color || subject.color;
    updated.topic_count = updated.topic_count ?? subject.topic_count;
    updated.material_count = updated.material_count ?? subject.material_count;
    state.currentSubject = updated;
    const idx = state.subjects.findIndex((s) => s.id === subject.id);
    if (idx !== -1) state.subjects[idx] = updated;
    renderSubjects();
    document.getElementById("panel-title").textContent = updated.name;
    document.getElementById("panel-meta").textContent = `Class: ${updated.class_level}`;
    closeRenameForm();
  } catch (err) {
    alert("Edit failed: " + err.message);
  }
}

function backToSubjects(updateUrl = true) {
  if (updateUrl && location.pathname !== "/dashboard/") {
    history.pushState({}, "", "/dashboard/");
  }
  document.getElementById("subject-panel").classList.add("hidden");
  document.getElementById("subjects-grid").classList.remove("hidden");
  document.getElementById("btn-new-subject").classList.remove("hidden");
  document.getElementById("dashboard-header").classList.remove("hidden");
  state.currentSubject = null;
}

/* ---------- Topics & materials ---------- */

function rememberTopic(subjectId, topicId) {
  try { sessionStorage.setItem(`studyhub:last-topic:${subjectId}`, String(topicId)); } catch (err) {}
}

function restoreTopicPosition(subjectId) {
  let topicId = null;
  try { topicId = sessionStorage.getItem(`studyhub:last-topic:${subjectId}`); } catch (err) {}
  if (!topicId) return;
  const card = document.querySelector(`.topic-card[data-topic-id="${topicId}"]`);
  if (!card) return;
  requestAnimationFrame(() => {
    const top = card.getBoundingClientRect().top + window.scrollY - 88;
    window.scrollTo({ top: Math.max(0, top), behavior: "auto" });
  });
}

// Build one topic card (shared by the initial load and by topic creation,
// so a new topic swaps its placeholder in place instead of reloading —
// and destroying — every other topic card/upload form on the page).
function buildTopicCard(topic, materials) {
  const node = document.getElementById("tpl-topic").content.cloneNode(true);
  const topicCard = node.querySelector(".topic-card");
  topicCard.dataset.topicId = topic.id;
  topicCard.dataset.subjectId = topic.subject;
  setupTopicDropZone(topicCard, topic);
  const topicSelect = node.querySelector(".bubble-topic-select");
  topicSelect.dataset.topicId = topic.id;
  topicSelect.dataset.subjectId = topic.subject;
  topicSelect.checked = getBubbleSelection().topics.includes(topic.id);
  topicSelect.addEventListener("click", (event) => event.stopPropagation());
  topicSelect.addEventListener("change", async () => {
    const mats = await api(`${API}/materials/?topic=${topic.id}`);
    const selection = getBubbleSelection();
    if (topicSelect.checked) {
      const newMats = mats.map((m) => m.id).filter((id) => !selection.materials.includes(id));
      setBubbleSelection({topics: [...selection.topics, topic.id], materials: [...selection.materials, ...newMats]});
      // visually check all its docs
      topicCard.querySelectorAll(".bubble-material-select").forEach((cb) => { cb.checked = true; });
    } else {
      const matIds = new Set(mats.map((m) => m.id));
      setBubbleSelection({topics: selection.topics.filter((id) => id !== topic.id), materials: selection.materials.filter((id) => !matIds.has(id))});
      topicCard.querySelectorAll(".bubble-material-select").forEach((cb) => { cb.checked = false; });
    }
    syncDashboardCheckboxes();
  });
  const topicNameLink = node.querySelector(".topic-name");
  if (topicNameLink) {
    topicNameLink.textContent = topic.name;
    topicNameLink.href = `/viewer/topic/${topic.id}/`;
  }
  const count = topic.material_count ?? 0;
  node.querySelector(".topic-count").textContent = `${count} file${count === 1 ? "" : "s"}`;

  // Inline topic title editing (replaces the old external topic viewer link).
  const topicEdit = node.querySelector(".topic-edit");
  const topicRenameForm = node.querySelector(".topic-rename-form");
  const topicRenameInput = node.querySelector(".topic-rename-input");
  const topicRenameCancel = node.querySelector(".topic-rename-cancel");
  if (topicEdit && topicRenameForm && topicRenameInput) {
    const syncEditLabel = () => {
      const label = `Edit topic title: ${topic.name}`;
      topicEdit.setAttribute("aria-label", label);
      topicEdit.title = label;
    };
    const closeRename = () => {
      topicRenameForm.classList.add("hidden");
      topicRenameForm.hidden = true;
      topicCard.classList.remove("is-editing");
    };
    const openRename = () => {
      topicRenameInput.value = topic.name;
      topicRenameForm.classList.remove("hidden");
      topicRenameForm.hidden = false;
      topicCard.classList.add("is-editing");
      topicRenameInput.focus();
      topicRenameInput.select();
    };
    syncEditLabel();
    topicEdit.addEventListener("click", openRename);
    topicRenameCancel?.addEventListener("click", closeRename);
    topicRenameInput.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closeRename();
    });
    topicRenameForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const nextName = topicRenameInput.value.trim();
      if (!nextName) {
        topicRenameInput.focus();
        return;
      }
      if (nextName === topic.name) {
        closeRename();
        return;
      }
      const saveBtn = topicRenameForm.querySelector('button[type="submit"]');
      const origText = saveBtn ? saveBtn.textContent : "";
      if (saveBtn) {
        saveBtn.disabled = true;
        saveBtn.textContent = "Saving…";
      }
      try {
        const updated = await api(`${API}/topics/${topic.id}/`, {
          method: "PATCH",
          headers: { ...opts_headers(), "Content-Type": "application/json" },
          body: JSON.stringify({ name: nextName }),
        });
        topic.name = (updated && updated.name) || nextName;
        if (topicNameLink) topicNameLink.textContent = topic.name;
        syncEditLabel();
        closeRename();
        showInstantToast(`Topic renamed to “${topic.name}”`);
      } catch (err) {
        showInstantToast(`Could not rename topic: ${err.message}`, "error");
      } finally {
        if (saveBtn) {
          saveBtn.disabled = false;
          saveBtn.textContent = origText;
        }
      }
    });
  }

  // Collapsible add-material panel: stays compact until the user opens it.
  const addPanel = node.querySelector(".topic-add-panel");
  const addToggle = node.querySelector(".topic-add-toggle");
  const addBody = node.querySelector(".topic-add-body");
  if (addPanel && addToggle && addBody) {
    const bodyId = `topic-add-body-${topic.id}`;
    addBody.id = bodyId;
    addToggle.setAttribute("aria-controls", bodyId);
    const setAddPanelOpen = (open) => {
      addBody.classList.toggle("hidden", !open);
      addBody.hidden = !open;
      addToggle.setAttribute("aria-expanded", String(open));
      addPanel.classList.toggle("is-open", open);
    };
    setAddPanelOpen(false);
    addToggle.addEventListener("click", () => {
      setAddPanelOpen(addToggle.getAttribute("aria-expanded") !== "true");
    });
  }
  const ul = node.querySelector(".material-list");
  const mats = materials || [];
  if (!mats.length) {
    ul.innerHTML = '<li class="muted material-empty">No files uploaded yet.</li>';
  }
  mats.forEach((m) => {
    ul.appendChild(materialListItem(m, topic.id, topicCard));
  });
  // after materials loaded, set topic indeterminate
  const topicMatsInit = Array.from(node.querySelectorAll(".bubble-material-select"));
  if (topicMatsInit.length) {
    const selMats = getBubbleSelection().materials;
    const some = topicMatsInit.some((cb) => selMats.includes(Number(cb.dataset.materialId)));
    if (!topicSelect.checked && some) topicSelect.indeterminate = true;
  }

  const uploadForm = node.querySelector(".upload-form");
  uploadForm.addEventListener("submit", (e) => uploadMaterial(e, topic.id));
  const pickerForm = node.querySelector(".drive-picker-form");
  if (pickerForm) {
    pickerForm.addEventListener("submit", (e) => importMaterialFromDrive(e, topic.id, topicCard));
  }
  const urlUploadForm = node.querySelector(".url-upload-form");
  if (urlUploadForm) {
    urlUploadForm.addEventListener("submit", (e) => uploadFromUrl(e, topic.id));
  }

  return node;
}

async function loadTopics(subjectId) {
  const list = document.getElementById("topics-list");
  // Token guard: if the user opens another subject (or goes back) while
  // this load is still in flight on a slow connection, the stale response
  // must not overwrite the newer subject's topics (visible flash/glitch).
  const requestId = (state.topicsRequestId = (state.topicsRequestId || 0) + 1);
  // Show a stable loading state immediately and keep it until ALL data is
  // ready, then swap everything in ONE paint (replaceChildren). The old
  // flow cleared the list, waited, appended cards one by one and finally
  // auto-scrolled to a remembered topic — blank panel, flicker, jump.
  list.setAttribute("aria-busy", "true");
  list.innerHTML =
    '<div class="card empty-state topics-loading" role="status">Loading topics…</div>';
  try {
    const allTopics = await api(`${API}/topics/`);
    if (requestId !== state.topicsRequestId) return;
    const topics = allTopics.filter((t) => t.subject === subjectId);

    if (!topics.length) {
      list.innerHTML =
        '<div class="card empty-state">No topics yet. Add one above, then upload your files into it.</div>';
      return;
    }

    // Fetch every topic's materials in parallel: doing it one topic at a
    // time inside the render loop left the list blank/flickering for
    // seconds on slow (e.g. Vercel cold-start) responses.
    const materialsByTopic = await Promise.all(
      topics.map((t) =>
        api(`${API}/materials/?topic=${t.id}`).catch(() => [])
      )
    );
    if (requestId !== state.topicsRequestId) return;
    if (state.currentSubject && state.currentSubject.id !== subjectId) return;

    const fragment = document.createDocumentFragment();
    topics.forEach((topic, topicIndex) => {
      fragment.appendChild(buildTopicCard(topic, materialsByTopic[topicIndex] || []));
    });
    list.replaceChildren(fragment);
    syncDashboardCheckboxes();
    // Deliberately NO restoreTopicPosition() auto-scroll here: opening a
    // subject lands at the top and stays there (back/forward scroll is
    // handled by scroll_memory.js). The old auto-jump to the last-used
    // topic on every open was the sudden scroll glitch.
  } catch (err) {
    if (requestId === state.topicsRequestId) {
      list.innerHTML =
        '<div class="card empty-state">Could not load topics. Go back and open the subject again.</div>';
    }
  } finally {
    if (requestId === state.topicsRequestId) list.removeAttribute("aria-busy");
  }
}

async function addTopic(e) {
  e.preventDefault();
  const form = e.target;
  const name = new FormData(form).get("name").trim();
  if (!state.currentSubject || !name) return;
  const btn = form.querySelector('button[type="submit"]');
  const origText = btn ? btn.textContent : "";
  // ── Instant optimistic placeholder, appended at the end where the new
  // topic will live (topics are ordered by creation), never prepended ──
  const list = document.getElementById("topics-list");
  let placeholder = null;
  if (list) {
    const empty = list.querySelector(".empty-state");
    if (empty) empty.remove();
    placeholder = document.createElement("div");
    placeholder.className = "topic-card card optimistic-item";
    placeholder.innerHTML = `<div class="topic-head"><h3>${esc(name)} <span class="badge badge-optimistic">Creating ✓</span></h3><span class="badge topic-count">0 files</span></div>`;
    placeholder.style.opacity = "0.72";
    list.appendChild(placeholder);
  }
  form.reset();
  if (btn) { btn.disabled = true; btn.textContent = "Creating…"; }
  showInstantToast(`Topic “${name}” created — syncing in background`);
  try {
    const created = await api(`${API}/topics/`, {
      method: "POST",
      headers: { ...opts_headers(), "Content-Type": "application/json" },
      body: JSON.stringify({ name, subject: state.currentSubject.id }),
    });
    if (created && created.id) {
      // Swap the placeholder for the real card in place — NO loadTopics()
      // reload (that wiped and rebuilt every topic card, killing any
      // upload in progress, flickering the list and jumping scroll).
      const node = buildTopicCard(created, []);
      if (placeholder && placeholder.isConnected) placeholder.replaceWith(node);
      else if (list) list.appendChild(node);
      if (typeof state.currentSubject.topic_count === "number") {
        state.currentSubject.topic_count += 1;
      }
      syncDashboardCheckboxes();
      scrollCardIntoViewIfNeeded(list?.querySelector(`.topic-card[data-topic-id="${created.id}"]`));
    } else {
      if (placeholder) placeholder.remove();
      await loadTopics(state.currentSubject.id);
    }
  } catch (err) {
    if (placeholder) { placeholder.querySelector(".badge-optimistic").textContent = "Failed"; placeholder.classList.add("optimistic-failed"); }
    showInstantToast(`Could not create topic: ${err.message}`, "error");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = origText; }
  }
}

// Build the real material row for an uploaded file (same markup/handlers
// loadTopics uses), so a finished upload can swap its placeholder in place
// instead of reloading — and flicker/jump — the whole topics list.
function materialListItem(m, topicId, topicCard) {
  const li = document.createElement("li");
  li.className = "material-row";
  li.draggable = true;
  li.dataset.materialId = String(m.id);
  li.dataset.materialTitle = m.title || "Document";
  li.dataset.topicId = String(topicId);
  li.dataset.subjectId = String(
    m.subject_id || topicCard?.dataset.subjectId || state.currentSubject?.id || ""
  );
  li.innerHTML = `
    <span class="material-drag-handle" title="Drag to reorder or move to another topic" aria-hidden="true">
      <svg viewBox="0 0 10 16" width="10" height="16" fill="currentColor" focusable="false">
        <circle cx="2" cy="3" r="1.25"/><circle cx="8" cy="3" r="1.25"/>
        <circle cx="2" cy="8" r="1.25"/><circle cx="8" cy="8" r="1.25"/>
        <circle cx="2" cy="13" r="1.25"/><circle cx="8" cy="13" r="1.25"/>
      </svg>
    </span>
    <label class="bubble-material-check" title="Select document for Bubble Share"><input type="checkbox" class="bubble-material-select" aria-label="Select document"></label>
    <a href="/viewer/topic/${topicId}/?material=${m.id}" draggable="false"><span class="file-chip">${esc(m.file_type)}</span> ${esc(m.title)}</a>`;
  li.addEventListener("dragstart", (event) => {
    if (event.target?.closest?.("input")) {
      event.preventDefault();
      return;
    }
    if (!beginMaterialDrag(li)) {
      event.preventDefault();
      return;
    }
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", `material:${li.dataset.materialId}`);
    setTimeout(() => li.classList.add("is-dragging"), 0);
  });
  li.addEventListener("dragend", () => {
    endMaterialDrag(li);
  });
  const materialSelect = li.querySelector(".bubble-material-select");
  materialSelect.dataset.materialId = m.id;
  materialSelect.dataset.topicId = topicId;
  materialSelect.dataset.subjectId = m.subject_id || "";
  materialSelect.checked = getBubbleSelection().materials.includes(m.id);
  materialSelect.addEventListener("click", (event) => event.stopPropagation());
  materialSelect.addEventListener("change", () => {
    const selection = getBubbleSelection();
    if (materialSelect.checked) {
      setBubbleSelection({ topics: selection.topics, materials: [...selection.materials, m.id] });
    } else {
      setBubbleSelection({ topics: selection.topics, materials: selection.materials.filter((id) => id !== m.id) });
    }
    const topicSelect = topicCard?.querySelector(".bubble-topic-select");
    if (topicCard && topicSelect) {
      const topicMats = Array.from(topicCard.querySelectorAll(".bubble-material-select"));
      const allChecked = topicMats.every((cb) => cb.checked);
      const someChecked = topicMats.some((cb) => cb.checked);
      topicSelect.checked = allChecked;
      topicSelect.indeterminate = !allChecked && someChecked;
    }
    syncDashboardCheckboxes();
  });
  return li;
}

function materialRowsIn(topicCard) {
  return Array.from(topicCard.querySelectorAll(".material-list > .material-row"));
}

function planMaterialReorder(topicCard, event, dragged) {
  const rows = materialRowsIn(topicCard);
  const draggedRow = rows.find(
    (row) => Number(row.dataset.materialId) === Number(dragged.materialId)
  );
  if (!draggedRow || rows.length < 2) return null;
  const targetRow = event.target?.closest?.(".material-row");
  let beforeRow = null;
  let indicatorRow = null;
  let placement = null;
  if (targetRow && targetRow !== draggedRow && topicCard.contains(targetRow)) {
    const targetIndex = rows.indexOf(targetRow);
    if (targetIndex === -1) return null;
    const draggedIndex = rows.indexOf(draggedRow);
    if (targetIndex < draggedIndex) {
      beforeRow = targetRow;
      indicatorRow = targetRow;
      placement = "before";
    } else {
      beforeRow = targetRow.nextElementSibling;
      indicatorRow = targetRow;
      placement = "after";
    }
  } else if (targetRow === draggedRow) {
    return null;
  } else {
    // Pointer is over the topic header, a gap or list padding: there is no
    // hovered row to compare indexes with, so find the insertion slot by
    // position — above the first row whose middle is below the pointer,
    // otherwise at the end. Resolving to a "nearest" row and comparing
    // indexes would be wrong here: with the dragged row at the top of the
    // list the nearest row is the one after it, which would move it down.
    const others = rows.filter((row) => row !== draggedRow);
    if (!others.length) return null;
    const nextRow = others.find((row) => {
      const rect = row.getBoundingClientRect();
      return event.clientY < rect.top + rect.height / 2;
    });
    if (nextRow) {
      beforeRow = nextRow;
      indicatorRow = nextRow;
      placement = "before";
    } else {
      const last = others[others.length - 1];
      beforeRow = last.nextElementSibling;
      indicatorRow = last;
      placement = "after";
    }
  }
  const noChange =
    beforeRow === draggedRow || beforeRow === draggedRow.nextElementSibling;
  return { kind: "reorder", beforeRow, indicatorRow, placement, noChange };
}

function resolveMaterialDrop(topicCard, topic, event) {
  const dragged = state.draggedMaterial;
  if (!dragged || materialOrderSaving || materialMoveSaving) return null;
  if (Number(dragged.subjectId) !== Number(topic.subject)) return null;
  if (Number(dragged.sourceTopicId) === Number(topic.id)) {
    return planMaterialReorder(topicCard, event, dragged);
  }
  return { kind: "move" };
}

// Shared by the topic drop-zone handlers and the touch layer: resolves the
// plan and shows the matching indicator (whole-topic highlight for a
// cross-topic move, insertion line for a same-topic reorder).
function showTopicDropState(topicCard, topic, event) {
  const plan = resolveMaterialDrop(topicCard, topic, event);
  if (!plan) return null;
  clearMaterialDropIndicators();
  if (plan.kind === "move") {
    trackMaterialIndicator(topicCard, "material-drop-target");
  } else if (!plan.noChange && plan.indicatorRow) {
    trackMaterialIndicator(
      plan.indicatorRow,
      plan.placement === "before" ? "material-drop-before" : "material-drop-after"
    );
  }
  return plan;
}

function setupTopicDropZone(topicCard, topic) {
  const showDropState = (event) => {
    const plan = showTopicDropState(topicCard, topic, event);
    if (!plan) return null;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    return plan;
  };
  topicCard.addEventListener("dragenter", (event) => {
    showDropState(event);
  });
  topicCard.addEventListener("dragover", (event) => {
    showDropState(event);
  });
  topicCard.addEventListener("dragleave", (event) => {
    if (!topicCard.contains(event.relatedTarget)) {
      clearMaterialDropIndicators();
    }
  });
  topicCard.addEventListener("drop", (event) => {
    const plan = resolveMaterialDrop(topicCard, topic, event);
    if (!plan) return;
    event.preventDefault();
    const dragged = { ...state.draggedMaterial };
    clearMaterialDropIndicators();
    if (plan.kind === "move") {
      moveMaterialToTopic(dragged, topic);
    } else if (!plan.noChange) {
      reorderMaterialInTopic(topicCard, topic, dragged, plan);
    }
  });
}

function reorderMaterialInTopic(topicCard, topic, dragged, plan) {
  const rows = materialRowsIn(topicCard);
  const draggedRow = rows.find(
    (row) => Number(row.dataset.materialId) === Number(dragged.materialId)
  );
  if (!draggedRow) return;
  const originalParent = draggedRow.parentNode;
  const originalNextSibling = draggedRow.nextSibling;
  const beforeRow =
    plan.beforeRow && plan.beforeRow.parentNode === originalParent
      ? plan.beforeRow
      : null;
  if (beforeRow === draggedRow || beforeRow === draggedRow.nextElementSibling) {
    return;
  }
  const previousIds = rows.map((row) => Number(row.dataset.materialId));
  originalParent.insertBefore(draggedRow, beforeRow);
  const nextIds = materialRowsIn(topicCard).map((row) =>
    Number(row.dataset.materialId)
  );
  if (nextIds.join(",") === previousIds.join(",")) return;
  pulseDropLanding(draggedRow);
  persistMaterialOrder(
    topic,
    nextIds,
    draggedRow,
    originalParent,
    originalNextSibling
  );
}

async function persistMaterialOrder(
  topic,
  order,
  movedRow,
  originalParent,
  originalNextSibling
) {
  materialOrderSaving = true;
  try {
    await api(`${API}/materials/reorder/`, {
      method: "POST",
      headers: { ...opts_headers(), "Content-Type": "application/json" },
      body: JSON.stringify({ topic: topic.id, order }),
    });
    showInstantToast("Document order saved");
  } catch (err) {
    if (
      originalParent &&
      originalNextSibling &&
      originalNextSibling.parentNode === originalParent
    ) {
      originalParent.insertBefore(movedRow, originalNextSibling);
    } else if (originalParent) {
      originalParent.appendChild(movedRow);
    }
    showInstantToast(`Could not save document order: ${err.message}`, "error");
  } finally {
    materialOrderSaving = false;
  }
}

function updateTopicFileCount(topicCard, delta) {
  const badge = topicCard?.querySelector(".topic-count");
  if (!badge) return;
  const match = badge.textContent.match(/\d+/);
  const current = match ? parseInt(match[0], 10) : 0;
  const next = Math.max(0, current + delta);
  badge.textContent = `${next} file${next === 1 ? "" : "s"}`;
}

function ensureMaterialEmptyState(topicCard) {
  const ul = topicCard?.querySelector(".material-list");
  if (!ul) return;
  const rows = ul.querySelectorAll(".material-row");
  const empty = ul.querySelector(".material-empty");
  if (rows.length && empty) {
    empty.remove();
  } else if (!rows.length && !empty) {
    const li = document.createElement("li");
    li.className = "muted material-empty";
    li.textContent = "No files uploaded yet.";
    ul.appendChild(li);
  }
}

async function moveMaterialToTopic(dragged, destinationTopic) {
  const materialId = Number(dragged.materialId);
  const sourceTopicId = Number(dragged.sourceTopicId);
  const destinationTopicId = Number(destinationTopic.id);
  if (!materialId || !sourceTopicId || sourceTopicId === destinationTopicId) return;
  const sourceCard = document.querySelector(
    `.topic-card[data-topic-id="${sourceTopicId}"]`
  );
  const destinationCard = document.querySelector(
    `.topic-card[data-topic-id="${destinationTopicId}"]`
  );
  if (!sourceCard || !destinationCard) return;
  if (Number(sourceCard.dataset.subjectId) !== Number(destinationCard.dataset.subjectId)) {
    showInstantToast(
      "Documents can only be moved between topics in the same subject.",
      "error"
    );
    return;
  }
  const row = sourceCard.querySelector(
    `.material-row[data-material-id="${materialId}"]`
  );
  const sourceList = sourceCard.querySelector(".material-list");
  const destinationList = destinationCard.querySelector(".material-list");
  if (!row || !sourceList || !destinationList) return;
  const originalParent = row.parentNode;
  const originalNextSibling = row.nextSibling;
  const link = row.querySelector("a");
  const originalHref = link?.getAttribute("href") || "";
  const materialSelect = row.querySelector(".bubble-material-select");
  const title =
    row.dataset.materialTitle ||
    row.querySelector("a")?.textContent.replace(/\s+/g, " ").trim() ||
    "Document";

  // Optimistically move the row so the drag feels instant; roll back on error.
  destinationList.querySelector(".material-empty")?.remove();
  destinationList.appendChild(row);
  row.dataset.topicId = String(destinationTopicId);
  if (materialSelect) materialSelect.dataset.topicId = String(destinationTopicId);
  if (link) link.href = `/viewer/topic/${destinationTopicId}/?material=${materialId}`;
  updateTopicFileCount(sourceCard, -1);
  updateTopicFileCount(destinationCard, 1);
  ensureMaterialEmptyState(sourceCard);
  ensureMaterialEmptyState(destinationCard);

  // A live move must not race a concurrent reorder (or vice versa): the flag
  // blocks new drags and drop planning until the PATCH settles.
  materialMoveSaving = true;
  try {
    await api(`${API}/materials/${materialId}/`, {
      method: "PATCH",
      headers: { ...opts_headers(), "Content-Type": "application/json" },
      body: JSON.stringify({ topic: destinationTopicId }),
    });
    pulseDropLanding(row);
    showInstantToast(`Moved "${title}" to ${destinationTopic.name}`);
  } catch (err) {
    if (originalNextSibling && originalNextSibling.parentNode === originalParent) {
      originalParent.insertBefore(row, originalNextSibling);
    } else {
      originalParent.appendChild(row);
    }
    row.dataset.topicId = String(sourceTopicId);
    if (materialSelect) materialSelect.dataset.topicId = String(sourceTopicId);
    if (link) link.setAttribute("href", originalHref);
    updateTopicFileCount(sourceCard, 1);
    updateTopicFileCount(destinationCard, -1);
    ensureMaterialEmptyState(sourceCard);
    ensureMaterialEmptyState(destinationCard);
    showInstantToast(`Could not move document: ${err.message}`, "error");
  } finally {
    materialMoveSaving = false;
  }
}

// ---- Touch dragging ---------------------------------------------------------
// HTML5 drag events never fire for touch input, so reordering and moving
// used to be desktop-only. This pointer-event layer mirrors the mouse flow:
// long-press an item (or press its drag handle) to lift it, drag to see the
// same drop indicators, and release to drop. It reuses the shared
// planning/indicator/persist helpers, so mouse and touch behave identically.
// Touch only: pens and mice already drive the HTML5 drag events.

const TOUCH_LONG_PRESS_MS = 280;
const TOUCH_MOVE_CANCEL_PX = 10;

let touchDrag = null;

// A drag only starts from "dead" card/row areas (or the drag handle):
// controls, links and forms keep their native touch behavior.
function touchDragExcludedTarget(target) {
  return !!target?.closest?.("input, a, button, label, textarea, select, form");
}

function touchDragHandle(target) {
  return target?.closest?.(".subject-drag-handle, .material-drag-handle") || null;
}

function touchDragHit(x, y) {
  // Touch pointers implicitly capture to their start element, so event.target
  // is useless while dragging: hit-test with elementFromPoint instead and
  // feed the shared helpers a {clientX, clientY, target}-shaped object.
  const element = document.elementFromPoint(x, y);
  if (!element) return null;
  return { clientX: x, clientY: y, target: element };
}

// The drop-zone handlers close over their topic object; the touch layer
// hit-tests by position, so reconstruct it from the card's dataset.
function touchTopicFromCard(topicCard) {
  return {
    id: Number(topicCard.dataset.topicId),
    subject: Number(topicCard.dataset.subjectId),
    name: topicCard.querySelector(".topic-name")?.textContent.trim() || "topic",
  };
}

function positionTouchDragGhost(ghost, rect, x, y) {
  // Hover the ghost just above the finger so the finger never hides the
  // drop indicator, tilted like a card being picked up. Keep it on screen
  // when the finger is near the top edge.
  const left = Math.round(x - rect.width / 2);
  const top = Math.round(Math.max(4, y - rect.height - 18));
  ghost.style.transform =
    `translate(${left}px, ${top}px) rotate(2.5deg) scale(1.03)`;
}

function createTouchDragGhost(element, x, y) {
  const rect = element.getBoundingClientRect();
  const ghost = element.cloneNode(true);
  ghost.classList.remove(
    "is-dragging",
    "subject-drop-before",
    "subject-drop-after",
    "material-drop-before",
    "material-drop-after",
    "material-drop-target"
  );
  ghost.style.width = `${rect.width}px`;
  // Row styling lives on ".material-list ..." descendant rules, so keep the
  // clone inside a list instead of mirroring them onto a detached <li>.
  let node = ghost;
  if (ghost.classList.contains("material-row")) {
    node = document.createElement("ul");
    node.className = "material-list";
    node.appendChild(ghost);
  }
  node.classList.add("touch-drag-ghost");
  // Purely visual: keep it out of focus order, the accessibility tree and
  // any document-wide lookups made during the drag.
  node.removeAttribute("id");
  node.setAttribute("aria-hidden", "true");
  node.inert = true;
  document.body.appendChild(node);
  positionTouchDragGhost(node, rect, x, y);
  return node;
}

function moveTouchDrag(x, y) {
  if (!touchDrag?.active) return;
  if (touchDrag.ghost) positionTouchDragGhost(touchDrag.ghost, touchDrag.ghostRect, x, y);
  noteDragPointerPosition({ clientX: x, clientY: y });
  const hit = touchDragHit(x, y);
  if (touchDrag.kind === "subject") {
    const grid = document.getElementById("subjects-grid");
    if (grid) {
      showSubjectDropState(grid, hit || { clientX: x, clientY: y, target: null });
    }
    return;
  }
  const topicCard = hit?.target?.closest?.(".topic-card");
  if (topicCard) {
    showTopicDropState(topicCard, touchTopicFromCard(topicCard), hit);
  } else {
    clearMaterialDropIndicators();
  }
}

function beginTouchDrag(event) {
  if (!touchDrag || touchDrag.active) return;
  const element = touchDrag.element;
  const started =
    touchDrag.kind === "subject"
      ? beginSubjectDrag(element)
      : beginMaterialDrag(element);
  if (!started) {
    touchDrag = null;
    return;
  }
  touchDrag.active = true;
  touchDrag.ghostRect = element.getBoundingClientRect();
  touchDrag.ghost = createTouchDragGhost(element, event.clientX, event.clientY);
  element.classList.add("is-dragging");
  // Light haptic "picked it up" cue where the device supports it.
  navigator.vibrate?.(12);
  beginTouchClickGuard();
  moveTouchDrag(event.clientX, event.clientY);
}

// Swallow the click mobile browsers synthesize from the release gesture, so
// dropping on a link or card does not navigate. Kept for a short window after
// the drag ends because that click can arrive just after pointerup.
let touchClickSwallow = null;

function beginTouchClickGuard() {
  if (touchClickSwallow) return;
  touchClickSwallow = (event) => {
    event.preventDefault();
    event.stopPropagation();
  };
  document.addEventListener("click", touchClickSwallow, true);
}

function endTouchClickGuard() {
  const swallow = touchClickSwallow;
  if (!swallow) return;
  touchClickSwallow = null;
  setTimeout(
    () => document.removeEventListener("click", swallow, true),
    DRAG_CLICK_SUPPRESS_MS
  );
}

function onTouchDragPointerDown(event) {
  if (event.pointerType !== "touch") return; // mouse/pen use HTML5 drag events
  if (touchDrag) return;
  const target = event.target;
  if (touchDragExcludedTarget(target)) return;
  const card = target.closest?.(".subject-card:not(.optimistic-item)");
  const row = card ? null : target.closest?.(".material-row");
  const element = card || row;
  if (!element) return;
  if (card && subjectOrderSaving) return;
  if (row && (materialOrderSaving || materialMoveSaving)) return;
  // The grip is an explicit drag affordance (and opts out of browser
  // panning via touch-action), so it lifts at once; everywhere else the
  // drag only starts after a hold, leaving plain swipes free to scroll.
  const handle = touchDragHandle(target);
  const immediate = !!handle && element.contains(handle);
  touchDrag = {
    kind: card ? "subject" : "material",
    element,
    pointerId: event.pointerId,
    startX: event.clientX,
    startY: event.clientY,
    active: false,
    ghost: null,
    ghostRect: null,
    timer: setTimeout(
      () => beginTouchDrag(event),
      immediate ? 0 : TOUCH_LONG_PRESS_MS
    ),
  };
}

function onTouchDragPointerMove(event) {
  if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
  if (!touchDrag.active) {
    const dx = event.clientX - touchDrag.startX;
    const dy = event.clientY - touchDrag.startY;
    if (dx * dx + dy * dy > TOUCH_MOVE_CANCEL_PX * TOUCH_MOVE_CANCEL_PX) {
      // Moved before the long-press elapsed: that gesture is a scroll.
      clearTimeout(touchDrag.timer);
      touchDrag = null;
    }
    return;
  }
  moveTouchDrag(event.clientX, event.clientY);
}

function onTouchDragPointerUp(event) {
  if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
  if (!touchDrag.active) {
    clearTimeout(touchDrag.timer);
    touchDrag = null;
    return;
  }
  const hit = touchDragHit(event.clientX, event.clientY);
  if (touchDrag.kind === "subject") {
    const grid = document.getElementById("subjects-grid");
    if (grid && hit) dropSubjectOnGrid(grid, hit);
    endSubjectDrag(touchDrag.element);
  } else {
    const dragged = state.draggedMaterial ? { ...state.draggedMaterial } : null;
    const topicCard = hit?.target?.closest?.(".topic-card");
    if (dragged && topicCard) {
      const topic = touchTopicFromCard(topicCard);
      const plan = resolveMaterialDrop(topicCard, topic, hit);
      if (plan?.kind === "move") {
        moveMaterialToTopic(dragged, topic);
      } else if (plan && !plan.noChange) {
        reorderMaterialInTopic(topicCard, topic, dragged, plan);
      }
    }
    endMaterialDrag(touchDrag.element);
  }
  cleanupTouchDrag();
}

function onTouchDragPointerCancel(event) {
  if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
  if (!touchDrag.active) {
    clearTimeout(touchDrag.timer);
    touchDrag = null;
    return;
  }
  if (touchDrag.kind === "subject") {
    endSubjectDrag(touchDrag.element);
  } else {
    endMaterialDrag(touchDrag.element);
  }
  cleanupTouchDrag();
}

function cleanupTouchDrag() {
  touchDrag?.ghost?.remove();
  touchDrag = null;
  endTouchClickGuard();
}

function setupTouchDrag() {
  // Feed the auto-scroll loop during HTML5 (mouse) drags as well. Leaving
  // the window drops the last point so the loop cannot keep scrolling
  // against a pointer that is no longer over the page.
  document.addEventListener("dragover", (event) => {
    if (state.draggedSubject || state.draggedMaterial) {
      noteDragPointerPosition(event);
    }
  });
  document.addEventListener("dragleave", (event) => {
    if (!event.relatedTarget) dragAutoScrollPoint = null;
  });
  if (!window.PointerEvent) return;
  document.addEventListener("pointerdown", onTouchDragPointerDown);
  document.addEventListener("pointermove", onTouchDragPointerMove);
  document.addEventListener("pointerup", onTouchDragPointerUp);
  document.addEventListener("pointercancel", onTouchDragPointerCancel);
  // Android fires contextmenu on any long-press; it must not pop up over a
  // drag that is being held or is in progress.
  document.addEventListener("contextmenu", (event) => {
    if (touchDrag) event.preventDefault();
  });
  // A live touch drag owns the gesture: keep the page from scrolling under it.
  document.addEventListener(
    "touchmove",
    (event) => {
      if (touchDrag?.active) event.preventDefault();
    },
    { passive: false }
  );
}

async function sendUploadChunk(sessionId, blob, offset) {
  const res = await fetch(`/cloud/google/upload-chunk/${sessionId}/?offset=${offset}`, {
    method: "POST",
    headers: { ...opts_headers(), "Content-Type": "application/octet-stream" },
    credentials: "same-origin",
    body: blob,
  });
  if (!res.ok) {
    let detail = "";
    try {
      detail = flattenApiError(await res.json());
    } catch (e) {}
    if (res.status === 413) {
      detail = detail || "The upload chunk was too large. Reload and try again.";
    } else if (res.status === 504 || res.status === 502) {
      if (!detail) detail = "The server took too long to respond. Please try again.";
    }
    throw new Error(detail || `Upload chunk failed (${res.status}).`);
  }
  return res.json();
}

async function uploadFileViaChunks(file, topicId, title, badge) {
  const start = await api("/cloud/google/upload-chunked/start/", {
    method: "POST",
    headers: { ...opts_headers(), "Content-Type": "application/json" },
    body: JSON.stringify({
      topic_id: topicId,
      filename: file.name,
      size: file.size,
      mime_type: file.type || "",
    }),
  });
  const sessionId = start.session_id;
  const chunkSize = Number(start.chunk_size || DRIVE_UPLOAD_CHUNK_BYTES);
  let offset = Number(start.next_offset || 0);
  let fileId = "";
  let stalled = 0;
  while (offset < file.size) {
    const end = Math.min(offset + chunkSize, file.size);
    const blob = file.slice(offset, end);
    let result = null;
    let attempt = 0;
    while (result === null) {
      try {
        result = await sendUploadChunk(sessionId, blob, offset);
      } catch (err) {
        attempt += 1;
        if (attempt >= 3) throw err;
        await new Promise((resolve) => setTimeout(resolve, 700 * attempt));
      }
    }
    if (result.done) {
      fileId = result.file_id || "";
      offset = file.size;
      break;
    }
    const nextOffset = Number(result.next_offset ?? offset + blob.size);
    if (nextOffset === offset) {
      stalled += 1;
      if (stalled >= 3) {
        throw new Error("Google Drive didn't accept the upload chunk. Please try again.");
      }
      await new Promise((resolve) => setTimeout(resolve, 700 * stalled));
      continue;
    }
    stalled = 0;
    offset = Math.min(nextOffset, file.size);
    if (badge) {
      badge.textContent = `Uploading ${Math.round((offset / file.size) * 100)}%…`;
    }
  }
  if (!fileId) throw new Error("Google Drive didn't confirm the upload.");
  return api("/cloud/google/upload-complete/", {
    method: "POST",
    headers: { ...opts_headers(), "Content-Type": "application/json" },
    body: JSON.stringify({ topic_id: topicId, file_id: fileId, title: title || "" }),
  });
}

async function uploadFileViaServer(file, topicId, title) {
  // Server-side relay for files within the deployment's request-body limit.
  // Larger files use uploadFileViaChunks above so every request stays below
  // Vercel's cap while the browser never talks directly to Google.
  const form = new FormData();
  form.append("topic", String(topicId));
  form.append("title", title || "");
  form.append("file", file, file.name);
  return api(`${API}/materials/`, { method: "POST", body: form });
}

async function uploadFileToDrive(file, topicId, title, badge) {
  if (file.size <= MAX_UPLOAD_BYTES) {
    return uploadFileViaServer(file, topicId, title);
  }
  return uploadFileViaChunks(file, topicId, title, badge);
}

function loadPickerApi() {
  return new Promise((resolve, reject) => {
    if (window.google && window.google.picker) return resolve();
    if (!window.gapi) return reject(new Error("Google Picker didn't load. Check your connection and try again."));
    window.gapi.load("picker", { callback: resolve, onerror: () => reject(new Error("Google Picker didn't load.")) });
  });
}

// Import files already in the user's Drive via the Google Picker: the picker
// hands us file IDs only; the server copies them into this topic's Drive
// folder and registers them as materials.
async function importMaterialFromDrive(e, topicId, topicCard) {
  e.preventDefault();
  const form = e.target;
  const btn = form.querySelector('button[type="submit"]');
  const origText = btn ? btn.textContent : "";
  if (!window.GOOGLE_DRIVE_CONNECTED) {
    showInstantToast("Connect Google Drive first (Profile → Google Drive).", "error");
    return;
  }
  const pickerApiKey = String(window.GOOGLE_PICKER_API_KEY || "").trim();
  const pickerAppId = String(window.GOOGLE_PICKER_APP_ID || "").trim();
  if (!pickerApiKey || !pickerAppId) {
    showInstantToast("Google Drive import isn't configured on this server yet.", "error");
    return;
  }
  if (!pickerApiKey.startsWith("AIza")) {
    showInstantToast(
      "The server's Google Picker API key is invalid. Ask an admin to paste the API key (starts with AIza...), not the OAuth client ID, in Google Drive setup.",
      "error"
    );
    return;
  }
  if (!/^\d+$/.test(pickerAppId)) {
    showInstantToast(
      "The server's Google Picker App ID is invalid. Ask an admin to use the Google Cloud project number (digits only) in Google Drive setup.",
      "error"
    );
    return;
  }
  if (state.currentSubject) rememberTopic(state.currentSubject.id, topicId);
  const ul = topicCard?.querySelector(".material-list");
  const countBadge = topicCard?.querySelector(".topic-count");
  const finish = () => {
    if (btn) { btn.disabled = false; btn.textContent = origText; }
  };
  if (btn) { btn.disabled = true; btn.textContent = "Opening Drive…"; }
  let tokenResponse;
  try {
    // The Drive account is already connected server-side; ask StudyHub for
    // a short-lived drive.file token instead of starting a second Google
    // Identity Services popup (which can stall on accounts.google.com/gsi/transform).
    tokenResponse = await api("/cloud/google/picker-token/", { method: "POST" });
    if (!tokenResponse || !tokenResponse.access_token) {
      throw new Error("Could not get Google Drive access. Reconnect Google Drive and try again.");
    }
    await loadPickerApi();
  } catch (err) {
    showInstantToast(err.message, "error");
    finish();
    return;
  }
  const picker = new window.google.picker.PickerBuilder()
    .setOAuthToken(tokenResponse.access_token)
    .setDeveloperKey(pickerApiKey)
    // Required for the drive.file scope: identifies the Cloud project
    // so files picked here become accessible to this app.
    .setAppId(pickerAppId)
    // Google validates website-restricted API keys against this origin.
    .setOrigin(window.location.origin)
    .addView(window.google.picker.ViewId.DOCS)
    .setCallback(async (data) => {
      if (!data || data.action !== window.google.picker.Action.PICKED) {
        finish();
        return;
      }
      const ids = (data.docs || []).map((d) => d.id).filter(Boolean);
      if (!ids.length) { finish(); return; }
      if (btn) btn.textContent = "Importing…";
      try {
        const result = await api("/cloud/google/import/", {
          method: "POST",
          headers: { ...opts_headers(), "Content-Type": "application/json" },
          body: JSON.stringify({ topic_id: topicId, file_ids: ids }),
        });
        const created = result.created || [];
        created.forEach((m) => {
          if (ul) {
            const empty = ul.querySelector(".muted");
            if (empty && empty.textContent.includes("No files")) empty.remove();
            ul.appendChild(materialListItem(m, topicId, topicCard));
          }
        });
        if (countBadge && created.length) {
          const match = countBadge.textContent.match(/\d+/);
          const next = (match ? parseInt(match[0], 10) : 0) + created.length;
          countBadge.textContent = `${next} file${next === 1 ? "" : "s"}`;
        }
        (result.errors || []).forEach((msg) => showInstantToast(msg, "error"));
        if (created.length) showInstantToast(created.length === 1 ? "File imported from Drive ✓" : `${created.length} files imported from Drive ✓`);
        syncDashboardCheckboxes();
      } catch (err) {
        showInstantToast(`Import failed: ${err.message}`, "error");
      } finally {
        finish();
      }
    })
    .build();
  picker.setVisible(true);
}

async function uploadMaterial(e, topicId) {
  e.preventDefault();
  const form = e.target;
  const fileInput = form.querySelector('input[type="file"]');
  const files = Array.from(fileInput?.files || []);
  if (!files.length) return;
  if (state.currentSubject) rememberTopic(state.currentSubject.id, topicId);
  const title = form.querySelector('input[name="title"]')?.value.trim() || "";
  const btn = form.querySelector('button[type="submit"]');
  const origText = btn.textContent;
  const topicCard = form.closest(".topic-card") || document.querySelector(`.topic-card[data-topic-id="${topicId}"]`);
  const ul = topicCard?.querySelector(".material-list");
  const countBadge = topicCard?.querySelector(".topic-count");

  // Optimistic rows appear instantly; files that can never upload
  // (empty/oversize for this deployment) are marked now, not after a
  // doomed round-trip to the platform edge.
  const queue = [];
  files.forEach((file) => {
    const li = document.createElement("li");
    li.className = "optimistic-item";
    let badge = "Queued ✓";
    let problem = "";
    if (!file.size) {
      badge = "Empty file";
      problem = "The file is empty.";
    }
    li.innerHTML = `<label class="bubble-material-check"><input type="checkbox" disabled></label><a href="#"><span class="file-chip">…</span> ${esc(file.name)} <span class="badge badge-optimistic">${badge}</span></a>`;
    if (problem) {
      li.classList.add("optimistic-failed");
      li.title = problem;
    }
    if (ul) {
      const empty = ul.querySelector(".muted");
      if (empty && empty.textContent.includes("No files")) empty.remove();
      ul.appendChild(li);
    }
    if (problem) {
      showInstantToast(problem, "error");
    } else {
      queue.push({ file, li });
    }
  });

  form.reset();
  if (!queue.length) return;

  // Keep the button disabled until this batch finishes (previously it was
  // re-enabled after 700ms mid-flight, inviting duplicate submits), and
  // update the row in place on success — no loadTopics() reload, so there
  // is no list-wide refresh/flicker or scroll jump while uploading.
  btn.disabled = true;
  let uploaded = 0;
  let attempted = 0;
  for (const { file, li } of queue) {
    attempted += 1;
    btn.textContent = queue.length === 1 ? "Uploading…" : `Uploading ${attempted}/${queue.length}…`;
    const badge = li.querySelector(".badge-optimistic");
    if (badge) badge.textContent = "Uploading…";
    try {
      if (!window.GOOGLE_DRIVE_CONNECTED) {
        throw new Error("Connect Google Drive first (Profile → Google Drive) — your documents are stored in your Drive.");
      }
      // Uploads are relayed in bounded chunks to Google Drive, so files
      // larger than the deployment's request cap still work while documents
      // live only in the user's Drive.
      const created = await uploadFileToDrive(
        file,
        topicId,
        title && files.length === 1 ? title : "",
        badge
      );
      uploaded += 1;
      if (created && created.id && li.parentNode) {
        li.replaceWith(materialListItem(created, topicId, topicCard));
      } else if (badge) {
        badge.textContent = "Done ✓";
        li.classList.add("optimistic-done");
      }
      if (countBadge) {
        const match = countBadge.textContent.match(/\d+/);
        const next = (match ? parseInt(match[0], 10) : uploaded - 1) + 1;
        countBadge.textContent = `${next} file${next === 1 ? "" : "s"}`;
      }
    } catch (err) {
      if (badge) badge.textContent = "Failed";
      li.classList.add("optimistic-failed");
      li.title = err.message;
      showInstantToast(`Upload failed for “${file.name}”: ${err.message}`, "error");
    }
  }
  btn.disabled = false;
  btn.textContent = origText;
  syncDashboardCheckboxes();
  if (uploaded === queue.length && uploaded) {
    showInstantToast(uploaded === 1 ? "File uploaded ✓" : `${uploaded} files uploaded ✓`);
  }
}

// Import a document from an http(s) link: the server downloads, validates
// and stores it like a normal upload. Updates the row in place on success
// (same no-reload behaviour as uploadMaterial); on failure the typed link
// stays in the form so it can be corrected.
async function uploadFromUrl(e, topicId) {
  e.preventDefault();
  const form = e.target;
  const urlInput = form.querySelector('input[name="url"]');
  const url = (urlInput?.value || "").trim();
  if (!url) return;
  let parsed;
  try {
    parsed = new URL(url);
  } catch (err) {
    showInstantToast("That link doesn't look valid — paste a full http(s) link.", "error");
    urlInput?.focus();
    return;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    showInstantToast("Only http(s) links can be imported.", "error");
    urlInput?.focus();
    return;
  }
  if (state.currentSubject) rememberTopic(state.currentSubject.id, topicId);
  const title = form.querySelector('input[name="title"]')?.value.trim() || "";
  const btn = form.querySelector('button[type="submit"]');
  const origText = btn.textContent;
  const topicCard = form.closest(".topic-card") || document.querySelector(`.topic-card[data-topic-id="${topicId}"]`);
  const ul = topicCard?.querySelector(".material-list");
  const countBadge = topicCard?.querySelector(".topic-count");

  let placeholder = null;
  if (ul) {
    const empty = ul.querySelector(".muted");
    if (empty && empty.textContent.includes("No files")) empty.remove();
    placeholder = document.createElement("li");
    placeholder.className = "optimistic-item";
    placeholder.innerHTML = `<label class="bubble-material-check"><input type="checkbox" disabled></label><a href="#"><span class="file-chip">…</span> ${esc(url)} <span class="badge badge-optimistic">Fetching…</span></a>`;
    ul.appendChild(placeholder);
  }
  btn.disabled = true;
  btn.textContent = "Fetching…";
  showInstantToast("Fetching file from link — downloading on the server…");
  try {
    const fd = new FormData();
    fd.append("url", url);
    fd.append("topic", topicId);
    if (title) fd.append("title", title);
    const created = await api(`${API}/materials/from-url/`, { method: "POST", body: fd });
    if (created && created.id && placeholder && placeholder.parentNode) {
      placeholder.replaceWith(materialListItem(created, topicId, topicCard));
    } else if (placeholder) {
      placeholder.remove();
    }
    if (countBadge && created) {
      const match = countBadge.textContent.match(/\d+/);
      const next = (match ? parseInt(match[0], 10) : 0) + 1;
      countBadge.textContent = `${next} file${next === 1 ? "" : "s"}`;
    }
    form.reset();
    syncDashboardCheckboxes();
    showInstantToast("File imported ✓");
  } catch (err) {
    if (placeholder) {
      const badge = placeholder.querySelector(".badge-optimistic");
      if (badge) badge.textContent = "Failed";
      placeholder.classList.add("optimistic-failed");
      placeholder.title = err.message;
    }
    showInstantToast(`Import failed: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

/* ---------- Wire up ---------- */

document.getElementById("rename-subject").addEventListener("click", renameSubject);
document.getElementById("rename-form").addEventListener("submit", submitRename);
document.getElementById("rename-cancel").addEventListener("click", closeRenameForm);
document.getElementById("rename-input").addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeRenameForm();
});
const settingsTrigger = document.getElementById("subject-settings");
const settingsMenu = document.getElementById("subject-settings-menu");
function closeSettingsMenu() {
  settingsMenu.classList.add("hidden");
  settingsTrigger.setAttribute("aria-expanded", "false");
}
settingsTrigger.addEventListener("click", (e) => {
  e.stopPropagation();
  const isOpen = !settingsMenu.classList.contains("hidden");
  if (isOpen) closeSettingsMenu();
  else {
    settingsMenu.classList.remove("hidden");
    settingsTrigger.setAttribute("aria-expanded", "true");
  }
});
settingsMenu.addEventListener("click", () => closeSettingsMenu());
document.addEventListener("click", (e) => {
  if (!e.target.closest(".subject-settings")) closeSettingsMenu();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeSettingsMenu();
});
document.addEventListener("click", () => {
  document.querySelectorAll(".topic-settings-menu:not(.hidden)").forEach((menu) => {
    menu.classList.add("hidden");
    menu.closest(".topic-settings")?.querySelector(".topic-settings-trigger")?.setAttribute("aria-expanded", "false");
  });
});
document.getElementById("btn-new-subject").addEventListener("click", () => {
  document.getElementById("subject-form").classList.toggle("hidden");
});
document.getElementById("cancel-subject").addEventListener("click", () => {
  document.getElementById("subject-form").classList.add("hidden");
});
document.getElementById("subject-form").addEventListener("submit", createSubject);
document.getElementById("topic-form").addEventListener("submit", addTopic);
const topicForm = document.getElementById("topic-form");
const topicFormToggle = document.getElementById("topic-form-toggle");
if (topicForm && topicFormToggle) {
  const setTopicFormOpen = (open) => {
    topicForm.classList.toggle("hidden", !open);
    topicForm.hidden = !open;
    topicFormToggle.setAttribute("aria-expanded", String(open));
    if (open) topicForm.querySelector('input[name="name"]')?.focus();
  };
  setTopicFormOpen(false);
  topicFormToggle.addEventListener("click", () => {
    setTopicFormOpen(topicFormToggle.getAttribute("aria-expanded") !== "true");
  });
}
document.getElementById("bubble-share-action")?.addEventListener("click", (event) => {
  event.preventDefault();
  const selection = getBubbleSelection();
  if (selection.topics.length || selection.materials.length) {
    try { window.__studyhubArmReturn && window.__studyhubArmReturn(); } catch (e) {}
    location.href = `/share/bubble/?topics=${selection.topics.join(",")}&materials=${selection.materials.join(",")}`;
  }
});
document.getElementById("bubble-delete-action")?.addEventListener("click", async () => {
  const selection = getBubbleSelection();
  const count = selection.topics.length + selection.materials.length + selection.subjects.length;
  if (!count || !confirm(`Delete ${count} selected item${count === 1 ? "" : "s"}?`)) return;
  try {
    for (const id of selection.materials) await api(`${API}/materials/${id}/`, { method: "DELETE" });
    for (const id of selection.topics) await api(`${API}/topics/${id}/`, { method: "DELETE" });
    for (const id of selection.subjects) await api(`${API}/subjects/${id}/`, { method: "DELETE" });
    setBubbleSelection({topics: [], materials: [], subjects: []});
    if (state.currentSubject) {
      if (selection.subjects.includes(state.currentSubject.id)) backToSubjects();
      else await loadTopics(state.currentSubject.id);
    }
  } catch (err) { alert("Delete failed: " + err.message); }
});
document.getElementById("bubble-clear-action")?.addEventListener("click", () => {
  setBubbleSelection({topics: [], materials: [], subjects: []});
  document.querySelectorAll(".bubble-topic-select, .bubble-material-select, .subject-select-input").forEach((input) => { input.checked = false; input.indeterminate = false; });
});
document.getElementById("bubble-open-combined")?.addEventListener("click", (e) => {
  e.preventDefault();
  openDashboardCombined();
});
document.getElementById("dashboard-open-combined")?.addEventListener("click", openDashboardCombined);
document.getElementById("dashboard-share-action")?.addEventListener("click", (e) => {
  e.preventDefault();
  const sel = getBubbleSelection();
  if (sel.topics.length || sel.materials.length) {
    try { window.__studyhubArmReturn && window.__studyhubArmReturn(); } catch (e) {}
    location.href = `/share/bubble/?topics=${sel.topics.join(",")}&materials=${sel.materials.join(",")}`;
  }
});
document.getElementById("dashboard-delete-action")?.addEventListener("click", async () => {
  const sel = getBubbleSelection();
  const count = sel.topics.length + sel.materials.length + sel.subjects.length;
  if (!count || !confirm(`Delete ${count} selected item${count === 1 ? "" : "s"}?`)) return;
  try {
    for (const id of sel.materials) await api(`${API}/materials/${id}/`, { method: "DELETE" });
    for (const id of sel.topics) await api(`${API}/topics/${id}/`, { method: "DELETE" });
    for (const id of sel.subjects) await api(`${API}/subjects/${id}/`, { method: "DELETE" });
    const deletedSubjectIds = new Set(sel.subjects);
    setBubbleSelection({topics: [], materials: [], subjects: []});
    if (state.currentSubject) {
      if (deletedSubjectIds.has(state.currentSubject.id)) backToSubjects();
      else await loadTopics(state.currentSubject.id);
    }
    await loadSubjects();
  } catch (err) { alert("Delete failed: " + err.message); }
});
document.getElementById("dashboard-clear-selection")?.addEventListener("click", () => {
  setBubbleSelection({topics: [], materials: [], subjects: []});
  document.querySelectorAll(".bubble-topic-select, .bubble-material-select, .subject-select-input").forEach((input) => { input.checked = false; input.indeterminate = false; });
});
document.getElementById("back-to-subjects").addEventListener("click", (e) => {
  e.preventDefault();
  backToSubjects();
});

window.addEventListener("popstate", () => {
  const match = location.pathname.match(/^\/dashboard\/subject\/(\d+)\/$/);
  const subject = match && state.subjects.find((item) => item.id === Number(match[1]));
  if (subject) openSubject(subject, false);
  else backToSubjects(false);
});

window.addEventListener("pageshow", (event) => {
  // Returning from the share page may restore this page from the bfcache;
  // re-sync the ticked documents with what is actually remembered.
  if (event.persisted) {
    syncDashboardCheckboxes();
    updateDashboardSelectionBar();
  }
});

setupSubjectGridDragAndDrop();
setupTouchDrag();
loadSubjects();
updateBubbleShare();
syncDashboardCheckboxes();
updateDashboardSelectionBar();
