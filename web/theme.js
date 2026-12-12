// Light and dark themes. "system" follows the OS; "light" or "dark" pins it on <html data-theme>.
// theme-init.js applies the stored choice before first paint; this module owns the switch and keeps it in sync.
import { icon } from "./icons.js";

const KEY = "linkiq:theme";
const MODES = [["system", "monitor", "Match the system"], ["light", "sun", "Light"], ["dark", "moon", "Dark"]];
const META = {light: "#faf7f1", dark: "#0d1518"};
const PRODUCT_META = {light: "#fafaf7", dark: "#151715"};
const media = matchMedia("(prefers-color-scheme: dark)");

export const theme = () => { const t = localStorage.getItem(KEY); return t === "light" || t === "dark" ? t : "system"; };
export const resolved = () => theme() === "system" ? (media.matches ? "dark" : "light") : theme();

export function setTheme(mode) {
  if (mode === "system") localStorage.removeItem(KEY); else localStorage.setItem(KEY, mode);
  apply();
}

function apply() {
  const t = theme();
  if (t === "system") delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = t;
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", (document.body?.classList.contains("land") ? PRODUCT_META : META)[resolved()]);
  document.querySelectorAll(".themesw button").forEach(b => {
    const on = b.dataset.themeSet === t; b.classList.toggle("on", on); b.setAttribute("aria-pressed", String(on)); });
}

/** A three-way System / Light / Dark switch. Call mountThemeSwitch() after it is in the DOM. */
export const themeSwitch = () => `<div class="seg themesw" role="group" aria-label="Theme">${MODES.map(([k, ic, label]) =>
  `<button type="button" data-theme-set="${k}" title="${label}" aria-label="${label} theme">${icon(ic, 14)}</button>`).join("")}</div>`;

export function mountThemeSwitch(root = document) {
  root.querySelectorAll("[data-theme-set]").forEach(b => b.onclick = () => setTheme(b.dataset.themeSet));
  apply();
}

export const THEME_MODES = MODES;
media.addEventListener("change", apply);
apply();
