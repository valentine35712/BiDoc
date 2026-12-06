"use strict";
(() => {
  const themes = { warm: "#15382d", light: "#315ac8", dark: "#101e20" };
  const labels = { warm: "Warm", light: "Light", dark: "Dark" };
  const storageKey = "bidoc.appearance.v1";
  let selected = "warm";
  try {
    const saved = localStorage.getItem(storageKey);
    if (Object.hasOwn(themes, saved)) selected = saved;
  } catch { /* Appearance still works when browser storage is unavailable. */ }
  const apply = theme => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme === "dark" ? "dark" : "light";
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", themes[theme]);
  };
  apply(selected);
  document.addEventListener("DOMContentLoaded", () => {
    const menu = document.querySelector("[data-appearance-menu]");
    if (!menu) return;
    const choices = [...menu.querySelectorAll("[data-theme-choice]")];
    const announce = document.querySelector("[data-appearance-announcement]");
    const update = () => choices.forEach(button => {
      button.setAttribute("aria-pressed", String(button.dataset.themeChoice === selected));
    });
    update();
    menu.hidden = false;
    choices.forEach(button => button.addEventListener("click", () => {
      selected = button.dataset.themeChoice;
      if (!Object.hasOwn(themes, selected)) return;
      apply(selected);
      update();
      try { localStorage.setItem(storageKey, selected); } catch { /* In-session selection is enough. */ }
      announce.textContent = `${labels[selected]} theme selected.`;
      menu.open = false;
      menu.querySelector("summary").focus();
    }));
    document.addEventListener("click", event => {
      if (!menu.contains(event.target)) menu.open = false;
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && menu.open && !event.defaultPrevented) {
        event.preventDefault();
        menu.open = false;
        menu.querySelector("summary").focus();
      }
    }, { capture: true });
  });
})();
