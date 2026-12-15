// Phone menu: the three-line button opens the page links as a dropdown on narrow screens.
(() => {
  const bar = document.querySelector(".topbar"), btn = document.getElementById("navtoggle"), nav = document.getElementById("nav");
  if (!bar || !btn || !nav) return;
  const set = (open) => { bar.classList.toggle("nav-open", open); btn.setAttribute("aria-expanded", String(open)); };
  btn.addEventListener("click", (e) => { e.stopPropagation(); set(!bar.classList.contains("nav-open")); });
  nav.addEventListener("click", (e) => { if (e.target.closest("a")) set(false); });
  document.addEventListener("click", (e) => { if (!bar.contains(e.target)) set(false); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") set(false); });
  window.addEventListener("hashchange", () => set(false));
  matchMedia("(min-width: 861px)").addEventListener("change", (m) => { if (m.matches) set(false); });
})();