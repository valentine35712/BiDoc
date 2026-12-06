"use strict";
(() => {
  const sidebar = document.getElementById("workspace-navigation");
  const navigationToggle = document.querySelector("[data-nav-toggle]");
  if (sidebar && navigationToggle) {
    const close = sidebar.querySelector("[data-nav-close]");
    const backdrop = document.querySelector("[data-nav-backdrop]");
    const shell = document.querySelector(".page-shell");
    const skip = document.querySelector(".skip-link");
    const narrow = window.matchMedia("(max-width: 900px)");
    let opened = false;
    let returnFocus = navigationToggle;
    const setOpen = (next, restoreFocus = true) => {
      const wasOpened = opened;
      opened = narrow.matches && next;
      navigationToggle.hidden = !narrow.matches;
      navigationToggle.setAttribute("aria-expanded", String(opened));
      sidebar.hidden = narrow.matches && !opened;
      close.hidden = !opened;
      backdrop.hidden = !opened;
      shell.inert = opened;
      skip.inert = opened;
      document.body.classList.toggle("navigation-open", opened);
      if (opened) {
        sidebar.setAttribute("role", "dialog");
        sidebar.setAttribute("aria-modal", "true");
        if (!wasOpened) {
          returnFocus = document.activeElement;
          close.focus();
        }
      } else {
        sidebar.removeAttribute("role");
        sidebar.removeAttribute("aria-modal");
        if (wasOpened && restoreFocus && narrow.matches) {
          (returnFocus?.isConnected ? returnFocus : navigationToggle).focus();
        }
      }
    };
    navigationToggle.addEventListener("click", () => setOpen(!opened));
    close.addEventListener("click", () => setOpen(false));
    backdrop.addEventListener("click", () => setOpen(false));
    sidebar.querySelectorAll("a").forEach((link) => link.addEventListener("click", () => setOpen(false, false)));
    document.addEventListener("keydown", (event) => {
      if (!opened) return;
      if (event.key === "Escape") {
        event.preventDefault();
        setOpen(false);
      } else if (event.key === "Tab") {
        const controls = Array.from(sidebar.querySelectorAll("a[href], button:not([hidden])"));
        const first = controls[0], last = controls[controls.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault(); last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault(); first.focus();
        }
      }
    });
    document.addEventListener("focusin", (event) => {
      if (opened && !sidebar.contains(event.target)) close.focus();
    });
    narrow.addEventListener("change", () => {
      const focusWasInside = sidebar.contains(document.activeElement);
      const wasOpened = opened;
      setOpen(false, false);
      if (narrow.matches && focusWasInside) navigationToggle.focus();
      else if (!narrow.matches && wasOpened) {
        (sidebar.querySelector('[aria-current="page"]') || sidebar.querySelector("a")).focus();
      }
    });
    document.body.classList.add("navigation-ready");
    setOpen(false, false);
  }

  document.querySelectorAll("[data-password-target]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = document.getElementById(button.dataset.passwordTarget);
      if (!input) return;
      const visible = input.type === "password";
      input.type = visible ? "text" : "password";
      button.setAttribute("aria-label", visible ? "Hide password" : "Show password");
      button.setAttribute("aria-pressed", String(visible));
    });
  });

  const upload = document.querySelector("[data-upload-form]");
  if (upload) {
    const input = upload.querySelector('input[type="file"]');
    const zone = upload.querySelector("[data-dropzone]");
    const description = upload.querySelector("[data-file-description]");
    const error = upload.querySelector("[data-upload-error]");
    ["dragover", "drop"].forEach((name) => document.addEventListener(name, (event) => {
      if (Array.from(event.dataTransfer?.types || []).includes("Files")) event.preventDefault();
    }));
    const showError = (message) => {
      input.value = "";
      error.textContent = message;
      error.hidden = false;
      description.textContent = "";
    };
    const updateSelection = () => {
      error.hidden = true;
      const file = input.files[0];
      if (!file) { description.textContent = ""; return; }
      if (!/\.(png|jpe?g|pdf)$/i.test(file.name)) {
        input.value = "";
        showError("Choose a PNG, JPEG or single-page PDF.");
        return;
      }
      if (file.size > 10 * 1024 * 1024) {
        input.value = "";
        showError("This file exceeds the 10 MiB upload limit. Choose a smaller file.");
        return;
      }
      description.textContent = `${file.name} · ${(file.size / 1024).toFixed(0)} KiB`;
    };
    input.addEventListener("change", updateSelection);
    ["dragenter", "dragover"].forEach((name) => zone.addEventListener(name, (event) => {
      event.preventDefault();
      zone.classList.add("is-dragging");
      if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    }));
    zone.addEventListener("dragleave", (event) => {
      if (!zone.contains(event.relatedTarget)) zone.classList.remove("is-dragging");
    });
    zone.addEventListener("drop", (event) => {
      event.preventDefault();
      zone.classList.remove("is-dragging");
      if (!event.dataTransfer || event.dataTransfer.files.length !== 1) {
        showError("Upload one document at a time. Drop a single file here.");
        return;
      }
      try {
        const transfer = new DataTransfer();
        transfer.items.add(event.dataTransfer.files[0]);
        input.files = transfer.files;
        updateSelection();
      } catch {
        showError("Use “choose a file” to select this document in your browser.");
      }
    });
    upload.addEventListener("submit", () => {
      if (!upload.checkValidity()) return;
      upload.querySelector('[type="submit"]').disabled = true;
      upload.querySelector("[data-upload-label]").textContent = "Uploading…";
    });
    window.addEventListener("pageshow", () => {
      upload.querySelector('[type="submit"]').disabled = false;
      upload.querySelector("[data-upload-label]").textContent = "Upload document";
    });
  }

  const toolbar = document.querySelector("[data-recognition-toolbar]");
  const layoutView = document.getElementById("recognition-layout-view");
  const plainView = document.getElementById("recognition-plain-view");
  const fieldsView = document.getElementById("recognition-fields-view");
  if (toolbar && plainView) {
    const buttons = toolbar.querySelectorAll("[data-text-mode]");
    const overlayControl = toolbar.querySelector("[data-source-overlay]");
    const overlayImage = layoutView?.querySelector(".recognition-source-overlay");
    const setMode = (mode) => {
      const layout = mode === "layout";
      if (layoutView) layoutView.hidden = !layout;
      plainView.hidden = mode !== "plain";
      plainView.open = mode === "plain";
      if (fieldsView) { fieldsView.hidden = mode !== "fields"; fieldsView.open = mode === "fields"; }
      overlayControl.disabled = !layout;
      buttons.forEach(button => button.setAttribute("aria-pressed", String(button.dataset.textMode === mode)));
    };
    plainView.classList.add("enhanced");
    buttons.forEach(button => button.addEventListener("click", () => setMode(button.dataset.textMode)));
    overlayControl.addEventListener("change", () => {
      if (overlayImage) overlayImage.hidden = !overlayControl.checked;
      layoutView?.querySelectorAll(".layout-artwork").forEach(image=>image.setAttribute("opacity", overlayControl.checked ? "0" : "1"));
    });
    if (fieldsView) fieldsView.classList.add("enhanced");
    setMode(fieldsView && toolbar.hasAttribute("data-open-fields") ? "fields" : layoutView ? "layout" : fieldsView ? "fields" : "plain");
    toolbar.hidden = false;

    // Fit actual glyph ink to each OCR box after the local font loads. The
    // SVG viewBox then handles resize/zoom without reflowing columns or rows.
    const fitWords = async () => {
      if (!layoutView) return;
      const named = layoutView.querySelector("svg")?.dataset.fontFamily || "";
      const family = /^BiDocSnapshot[0-9a-f]{32}$/.test(named) ? named : "BiDoc OCR";
      if (document.fonts) await document.fonts.load(`1000px "${family}"`);
      const canvas = document.createElement("canvas");
      const context = canvas.getContext("2d");
      if (!context) return;
      context.font = `1000px "${family}"`;
      const metrics = new Map();
      layoutView.querySelectorAll("[data-word-box], [data-layout-quad]").forEach(group => {
        const text = group.querySelector("text");
        const content = text.textContent;
        if (!metrics.has(content)) metrics.set(content, context.measureText(content));
        const measured = metrics.get(content);
        const inkWidth = measured.actualBoundingBoxLeft + measured.actualBoundingBoxRight;
        const inkHeight = measured.actualBoundingBoxAscent + measured.actualBoundingBoxDescent;
        if (![inkWidth, inkHeight].every(Number.isFinite) || inkWidth <= 0 || inkHeight <= 0) return;
        text.setAttribute("x", String(measured.actualBoundingBoxLeft));
        text.setAttribute("y", String(measured.actualBoundingBoxAscent));
        if (group.dataset.layoutQuad) {
          const [x, y, tx, ty, rx, ry, bx, by] = group.dataset.layoutQuad.split(",").map(Number);
          if (![x, y, tx, ty, rx, ry, bx, by].every(Number.isFinite)) return;
          group.setAttribute("transform", `matrix(${(tx-x)/inkWidth} ${(ty-y)/inkWidth} ${(bx-x)/inkHeight} ${(by-y)/inkHeight} ${x} ${y})`);
        } else {
          const [x, y, width, height] = group.dataset.wordBox.split(",").map(Number);
          if (![x, y, width, height].every(Number.isFinite)) return;
          group.setAttribute("transform", `translate(${x} ${y}) scale(${width / inkWidth} ${height / inkHeight})`);
        }
      });
      layoutView.querySelector("svg").dataset.fitted = "true";
    };
    fitWords().catch(() => {}); // Server-measured layout remains usable without font APIs.
  }

  const raster = document.querySelector("#source-raster");
  const highlight = document.querySelector("[data-evidence-box]");
  if (raster && highlight) {
    let pinned = null;
    const returnButton = document.querySelector("[data-return-to-fields]");
    document.querySelectorAll("[data-token-box]").forEach((button) => {
      const show = () => {
        if (button.dataset.tokenRaster !== raster.dataset.rasterId) return false;
        const [x, y, width, height] = button.dataset.tokenBox.split(",").map(Number);
        const rw = Number(raster.getAttribute("width")), rh = Number(raster.getAttribute("height"));
        if (![x, y, width, height, rw, rh].every(Number.isFinite) || rw <= 0 || rh <= 0 || width <= 0 || height <= 0 || x < 0 || y < 0 || x + width > rw || y + height > rh) return false;
        highlight.style.left = `${100 * x / rw}%`;
        highlight.style.top = `${100 * y / rh}%`;
        highlight.style.width = `${100 * width / rw}%`;
        highlight.style.height = `${100 * height / rh}%`;
        highlight.hidden = false;
        return true;
      };
      const preview = () => { if (pinned !== button) pinned = null; show(); };
      const hide = () => { if (!pinned) highlight.hidden = true; };
      button.addEventListener("pointerenter", preview);
      button.addEventListener("focus", preview);
      button.addEventListener("pointerleave", hide);
      button.addEventListener("blur", hide);
      if (button.hasAttribute("data-reveal-source")) button.addEventListener("click", () => {
        if (!show()) return;
        pinned = button;
        if (returnButton) returnButton.hidden = false;
        highlight.scrollIntoView({ behavior: "smooth", block: "center" });
      });
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !event.defaultPrevented) { pinned = null; highlight.hidden = true; if (returnButton) returnButton.hidden = true; }
    });
    returnButton?.addEventListener("click", () => {
      const target = fieldsView?.querySelector("input:not([type=hidden]), select, textarea") || pinned;
      document.querySelector('[data-text-mode="fields"]')?.click();
      target?.focus();
      target?.scrollIntoView({behavior: "smooth", block: "center"});
    });
  }

  const correction = document.querySelector("[data-correction-form]");
  if (correction) {
    let dirty = correction.hasAttribute("data-unsaved");
    const markDirty = () => {
      dirty = true;
      document.querySelectorAll("[data-unsaved-status], [data-unsaved-action-note]").forEach(note => { note.hidden = false; });
      document.querySelectorAll("[data-review-action]").forEach(button => { button.disabled = true; });
    };
    if (dirty) markDirty();
    correction.addEventListener("input", markDirty);
    correction.addEventListener("change", markDirty);
    correction.addEventListener("submit", () => { dirty = false; });
    window.addEventListener("beforeunload", (event) => { if (dirty) { event.preventDefault(); event.returnValue = ""; } });
    const rowContainer = correction.querySelector("[data-row-editor]");
    const bindRow = (row) => {
      const deletion = row.querySelector('input[name$="-DELETE"]');
      if (deletion) { deletion.closest(".field").hidden = true; if (deletion.checked) row.hidden = true; }
      row.querySelector("[data-remove-row]")?.addEventListener("click", () => { deletion.checked = true; row.hidden = true; markDirty(); });
    };
    rowContainer.querySelectorAll("[data-edit-row]").forEach(bindRow);
    correction.querySelector("[data-add-row]").addEventListener("click", () => {
      const removed = [...rowContainer.querySelectorAll("[data-edit-row]")].find(row => row.hidden);
      if (removed) {
        removed.querySelectorAll("input, textarea").forEach(input => { input.value = ""; if (input.type === "checkbox") input.checked = false; });
        removed.hidden = false;
        removed.querySelector('input:not([type="hidden"]):not([type="checkbox"])')?.focus();
        markDirty();
        return;
      }
      const total = correction.querySelector('[name="rows-TOTAL_FORMS"]');
      const index = Number(total.value);
      if (index >= 10) return;
      const template = correction.querySelector("[data-empty-row]");
      const html = template.innerHTML.replaceAll("__prefix__", String(index));
      rowContainer.insertAdjacentHTML("beforeend", html); // Only the server-authored empty form template.
      total.value = String(index+1);
      const row = rowContainer.lastElementChild;
      bindRow(row);
      row.querySelector('input:not([type="hidden"]):not([type="checkbox"])')?.focus();
      markDirty();
    });
  }

  const panel = document.querySelector("[data-status-url]");
  if (panel) {
    const poll = async () => {
      try {
        const response = await fetch(panel.dataset.statusUrl, {cache: "no-store", credentials: "same-origin"});
        if (!response.ok || !response.headers.get("content-type")?.includes("application/json")) return;
        const result = await response.json();
        if (result.status !== panel.dataset.status || String(result.version) !== panel.dataset.version) {
          window.location.reload();
          return;
        }
        window.setTimeout(poll, 2000);
      } catch { window.setTimeout(poll, 5000); }
    };
    window.setTimeout(poll, 2000);
  }
})();
