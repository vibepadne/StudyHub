function getCookie(name) {
  const value = `; ${document.cookie}`;
  const parts = value.split(`; ${name}=`);
  if (parts.length === 2) return parts.pop().split(";").shift();
  return window.CSRF_TOKEN;
}

const avatarBtn = document.getElementById("avatar-btn");
const avatarMenu = document.getElementById("avatar-menu");
const viewOption = document.getElementById("view-avatar-option");
const changeOption = document.getElementById("change-avatar-option");
const fileInput = document.getElementById("avatar-file-input");
const statusEl = document.getElementById("avatar-status");
const modal = document.getElementById("avatar-modal");
const modalImg = document.getElementById("modal-img");
const modalCloseBtn = document.getElementById("modal-close-btn");
const modalChangeBtn = document.getElementById("modal-change-btn");

let hasPhoto = !!(viewOption && !viewOption.disabled);

// Ensure profile opens at the top (below navbar) on navigation.
if ("scrollRestoration" in history) history.scrollRestoration = "manual";
window.addEventListener("DOMContentLoaded", () => {
  window.scrollTo({ top: 0, left: 0, behavior: "auto" });
});
window.addEventListener("load", () => window.scrollTo({ top: 0, left: 0, behavior: "auto" }));

function showStatus(text, isError = false) {
  statusEl.textContent = text;
  statusEl.style.color = isError ? "var(--danger-text)" : "var(--success-text)";
  statusEl.classList.remove("hidden");
  setTimeout(() => statusEl.classList.add("hidden"), 4000);
}

/* Popover menu */
function closeMenu() {
  if (!avatarMenu || !avatarBtn) return;
  avatarMenu.classList.add("hidden");
  avatarBtn.setAttribute("aria-expanded", "false");
}
if (avatarBtn && avatarMenu) {
  avatarBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = !avatarMenu.classList.contains("hidden");
    avatarMenu.classList.toggle("hidden", open);
    avatarBtn.setAttribute("aria-expanded", String(!open));
  });
}

document.addEventListener("click", (e) => {
  if (avatarMenu && avatarBtn &&
      !avatarMenu.classList.contains("hidden") &&
      !avatarMenu.contains(e.target)) {
    closeMenu();
  }
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeMenu();
    closeModal();
  }
});

/* View modal */
function openModal() {
  if (!modal || !modalImg) return;
  const img = document.getElementById("avatar-preview-img");
  if (!img) return;
  modalImg.src = img.src;
  modal.classList.remove("hidden");
}
function closeModal() {
  if (modal) modal.classList.add("hidden");
}

if (viewOption) {
  viewOption.addEventListener("click", () => {
    closeMenu();
    openModal();
  });
}
if (modalCloseBtn) modalCloseBtn.addEventListener("click", closeModal);
if (modal) {
  modal.addEventListener("click", (e) => {
    if (e.target === modal) closeModal();
  });
}

/* Change photo */
function triggerPicker() {
  closeMenu();
  closeModal();
  if (fileInput) fileInput.click();
}
if (changeOption) changeOption.addEventListener("click", triggerPicker);
if (modalChangeBtn) modalChangeBtn.addEventListener("click", triggerPicker);

if (fileInput) fileInput.addEventListener("change", async () => {
  const file = fileInput.files[0];
  if (!file) return;
  statusEl.textContent = "Uploading…";
  statusEl.classList.remove("hidden");
  try {
    const fd = new FormData();
    fd.append("avatar", file);
    const res = await fetch("/profile/avatar/", {
      method: "POST",
      headers: { "X-CSRFToken": getCookie("csrftoken") },
      credentials: "same-origin",
      body: fd,
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Upload failed.");
    applyPhoto(data.url);
    showStatus("Profile photo updated.");
  } catch (err) {
    showStatus(err.message, true);
  } finally {
    fileInput.value = "";
  }
});

function applyPhoto(url) {
  let img = document.getElementById("avatar-preview-img");
  const initials = document.getElementById("avatar-initials");
  if (!img && initials) {
    img = document.createElement("img");
    img.id = "avatar-preview-img";
    img.alt = "Profile picture";
    initials.replaceWith(img);
  }
  if (img) img.src = url;

  const navAvatar = document.querySelector(".nav-avatar");
  if (navAvatar) {
    let navImg = navAvatar.querySelector("img");
    const navInitials = navAvatar.querySelector(".avatar-initials");
    if (!navImg && navInitials) {
      navImg = document.createElement("img");
      navInitials.replaceWith(navImg);
    }
    if (navImg) navImg.src = url;
  }

  if (!hasPhoto) {
    hasPhoto = true;
    if (viewOption) viewOption.disabled = false;
  }
}

/* Settings sidebar + section switching */
(function () {
  const root = document.querySelector("[data-profile-settings]");
  if (!root) return;

  const toggle = document.getElementById("profile-sidebar-toggle");
  const navItems = Array.from(root.querySelectorAll("[data-profile-tab]"));
  const panels = Array.from(root.querySelectorAll("[data-profile-panel]"));
  const COLLAPSE_KEY = "studyhub:profile-sidebar-collapsed";

  function syncToggle() {
    if (!toggle) return;
    const collapsed = root.classList.contains("is-sidebar-collapsed");
    const label = collapsed ? "Expand settings menu" : "Collapse settings menu";
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.setAttribute("aria-label", label);
    toggle.title = label;
  }

  let collapsed = false;
  try {
    collapsed = localStorage.getItem(COLLAPSE_KEY) === "1";
  } catch (e) {}
  if (collapsed) root.classList.add("is-sidebar-collapsed");
  syncToggle();

  if (toggle) {
    toggle.addEventListener("click", () => {
      root.classList.toggle("is-sidebar-collapsed");
      const nextCollapsed = root.classList.contains("is-sidebar-collapsed");
      try {
        localStorage.setItem(COLLAPSE_KEY, nextCollapsed ? "1" : "0");
      } catch (e) {}
      syncToggle();
    });
  }

  if (!panels.length || !navItems.length) return;
  root.classList.add("is-enhanced");

  function panelFromHash() {
    const hash = (window.location.hash || "").replace(/^#/, "");
    const match = panels.find((panel) => panel.id === hash);
    return match ? match.dataset.profilePanel : (root.dataset.defaultPanel || "personal");
  }

  function activatePanel(name, updateHash) {
    let target = panels.find((panel) => panel.dataset.profilePanel === name);
    if (!target) {
      const fallback = root.dataset.defaultPanel || "personal";
      target = panels.find((panel) => panel.dataset.profilePanel === fallback) || panels[0];
    }

    panels.forEach((panel) => {
      const active = panel === target;
      panel.classList.toggle("is-active", active);
      panel.hidden = !active;
    });
    navItems.forEach((item) => {
      const active = item.dataset.profileTab === target.dataset.profilePanel;
      item.classList.toggle("is-active", active);
      if (active) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    });

    if (updateHash && target.id) {
      window.history.replaceState(null, "", `#${target.id}`);
    }
  }

  navItems.forEach((item) => {
    item.addEventListener("click", (event) => {
      event.preventDefault();
      activatePanel(item.dataset.profileTab, true);
    });
  });

  window.addEventListener("hashchange", () => activatePanel(panelFromHash(), false));
  activatePanel(panelFromHash(), false);
})();
