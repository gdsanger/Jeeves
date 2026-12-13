// The dashboard reserves room below its content for the fixed dock. Its height changes with
// the screen width and with the suggestions shown, so measure it instead of guessing.
(() => {
  const dock = document.querySelector(".dock");
  if (!dock) return;
  const apply = () =>
    document.documentElement.style.setProperty("--dock-h", `${Math.ceil(dock.offsetHeight)}px`);
  apply();
  if ("ResizeObserver" in window) new ResizeObserver(apply).observe(dock);
  else window.addEventListener("resize", apply);
})();
