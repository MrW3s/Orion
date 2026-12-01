// Light/dark theme for Orion (story D1).
// Loaded in <head> without defer so the theme is set before the page paints:
// no flash of the wrong theme on reload.
(function () {
  "use strict";
  var KEY = "orion-theme";
  var root = document.documentElement;
  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function stored() {
    try { var v = localStorage.getItem(KEY); return v === "light" || v === "dark" ? v : null; }
    catch (e) { return null; }   // storage blocked: fall back to the system setting
  }
  function system() { return media && media.matches ? "dark" : "light"; }
  function apply(theme) {
    root.setAttribute("data-theme", theme);
    var btn = document.getElementById("theme-toggle");
    if (btn) {
      var next = theme === "dark" ? "light" : "dark";
      btn.setAttribute("aria-label", "Switch to " + next + " theme");
      btn.setAttribute("title", "Switch to " + next + " theme");
      btn.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
    }
  }

  apply(stored() || system());

  // Follow the system setting live until the user picks a theme.
  if (media && media.addEventListener) {
    media.addEventListener("change", function () { if (!stored()) apply(system()); });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var btn = document.getElementById("theme-toggle");
    if (!btn) return;
    apply(root.getAttribute("data-theme"));   // sync the button label
    btn.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      apply(next);
      try { localStorage.setItem(KEY, next); } catch (e) { /* page still switches */ }
    });
  });
})();
