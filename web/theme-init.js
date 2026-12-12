// Runs before first paint (a classic, blocking script in <head>) so a pinned theme never flashes the other one.
(function () {
  try {
    var t = localStorage.getItem("linkiq:theme");
    if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
    var dark = t === "dark" || (t !== "light" && matchMedia("(prefers-color-scheme: dark)").matches);
    var m = document.querySelector('meta[name="theme-color"]');
    if (m) m.setAttribute("content", dark ? "#151715" : "#fafaf7");
  } catch (e) { /* storage blocked: follow the system */ }
})();
