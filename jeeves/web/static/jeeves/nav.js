// Main navigation: one open group at a time, close on outside click or Escape,
// and the phone menu button that folds the whole list away.
(function () {
  "use strict";
  var phone = window.matchMedia("(max-width: 860px)");

  function groups() { return document.querySelectorAll("[data-nav-group]"); }

  function closeGroups(except) {
    groups().forEach(function (g) { if (g !== except) g.open = false; });
  }

  function setMenu(open, keep) {
    var header = document.querySelector("header");
    var toggle = document.querySelector("[data-nav-toggle]");
    if (!header || !toggle) return;
    header.classList.toggle("nav-open", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      // On the phone the group of the current page starts unfolded.
      document.querySelectorAll("#main-nav [data-nav-group]").forEach(function (g) {
        if (g.querySelector("summary.on")) g.open = true;
      });
    } else {
      closeGroups(keep || null);
    }
  }

  document.addEventListener("toggle", function (e) {
    var g = e.target;
    if (!g.matches || !g.matches("[data-nav-group]") || !g.open) return;
    // Desktop: groups are dropdowns, only one at a time. Phone: the user menu closes the list.
    if (!phone.matches || g.classList.contains("user-menu")) {
      closeGroups(g);
      if (g.classList.contains("user-menu")) setMenu(false, g);
    } else {
      var user = document.querySelector(".user-menu");
      if (user) user.open = false;
    }
  }, true);

  document.addEventListener("click", function (e) {
    var toggle = e.target.closest("[data-nav-toggle]");
    if (toggle) {
      var open = !document.querySelector("header").classList.contains("nav-open");
      if (open) { var user = document.querySelector(".user-menu"); if (user) user.open = false; }
      setMenu(open);
      return;
    }
    if (!e.target.closest("header")) { closeGroups(null); setMenu(false); return; }
    if (!phone.matches && !e.target.closest("[data-nav-group]")) closeGroups(null);
  });

  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape") return;
    closeGroups(null);
    setMenu(false);
  });

  phone.addEventListener("change", function () { closeGroups(null); setMenu(false); });

  // "n" opens the quick capture (ADR 0124), unless the person is typing somewhere. The
  // "Erfassen" button in the header is the manual way on every device.
  document.addEventListener("keydown", function (e) {
    if (e.key !== "n" || e.ctrlKey || e.metaKey || e.altKey) return;
    var t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    var link = document.querySelector("[data-capture-link]");
    if (!link) return;
    e.preventDefault();
    window.location.href = link.getAttribute("href");
  });

  // "/" focuses the global search field (ADR 0095), unless the person is typing somewhere.
  document.addEventListener("keydown", function (e) {
    if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
    var t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    var field = document.querySelector("[data-global-search]") ||
      document.querySelector('main input[type="search"][name="q"]');
    if (!field) return;
    e.preventDefault();
    if (phone.matches && field.matches("[data-global-search]")) setMenu(true);
    field.focus();
  });
})();
