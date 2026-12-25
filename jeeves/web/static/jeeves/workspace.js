// The home page as a workspace (ADR 0122).
//
// 1. Cards with data-fold can be collapsed; the choice is kept in localStorage and applied
//    again after every HTMX refresh of the card.
// 2. A polling refresh never replaces a card the person is working in: if the card holds the
//    keyboard focus or a form field that differs from its loaded value, the swap is skipped and
//    the next poll tries again. So typed input and focus survive. Only the card's own poll is
//    held back: a click inside the card (e.g. "Zur Kenntnis genommen") answers with the card and
//    is always swapped in, although its button still holds the focus.
(function () {
  "use strict";
  var KEY = "jeeves:home:folded";

  function folded() {
    try { return JSON.parse(localStorage.getItem(KEY) || "[]"); } catch (e) { return []; }
  }

  function store(list) {
    try { localStorage.setItem(KEY, JSON.stringify(list)); } catch (e) { /* private mode */ }
  }

  function apply(root) {
    if (!root || !root.querySelectorAll) return;
    var cards = Array.prototype.slice.call(root.querySelectorAll("[data-fold]"));
    if (root.matches && root.matches("[data-fold]")) cards.push(root);
    var list = folded();
    var label = document.body.getAttribute("data-fold-label") || "";
    cards.forEach(function (card) {
      var title = card.querySelector("h2");
      if (!title) return;
      var button = title.querySelector(".fold-btn");
      if (!button) {
        button = document.createElement("button");
        button.type = "button";
        button.className = "fold-btn";
        button.setAttribute("aria-label", label);
        button.title = label;
        title.appendChild(button);
      }
      var closed = list.indexOf(card.getAttribute("data-fold")) !== -1;
      card.classList.toggle("folded", closed);
      button.setAttribute("aria-expanded", closed ? "false" : "true");
      button.textContent = closed ? "▸" : "▾";
    });
  }

  document.addEventListener("click", function (e) {
    var button = e.target.closest ? e.target.closest(".fold-btn") : null;
    if (!button) return;
    var card = button.closest("[data-fold]");
    var key = card.getAttribute("data-fold");
    var list = folded();
    var at = list.indexOf(key);
    if (at === -1) list.push(key); else list.splice(at, 1);
    store(list);
    apply(card);
    button.focus();
  });

  function dirty(root) {
    if (root.querySelector("[data-mail-editor][data-dirty='1']")) return true;
    var fields = root.querySelectorAll("input, textarea, select");
    for (var i = 0; i < fields.length; i++) {
      var f = fields[i];
      if (f.type === "hidden" || f.type === "submit" || f.type === "button") continue;
      if (f.type === "checkbox" || f.type === "radio") {
        if (f.checked !== f.defaultChecked) return true;
      } else if (f.tagName === "SELECT") {
        for (var j = 0; j < f.options.length; j++) {
          if (f.options[j].selected !== f.options[j].defaultSelected) return true;
        }
      } else if (f.type === "file") {
        if (f.files && f.files.length) return true;
      } else if (f.value !== f.defaultValue) {
        return true;
      }
    }
    return false;
  }

  // Exposed for the browser check in the PR; not used elsewhere.
  window.jeevesKeepsCard = function (target, source) {
    if (!target || !target.getAttribute) return false;
    if (source && source !== target) return false;
    var trigger = target.getAttribute("hx-trigger") || "";
    if (trigger.indexOf("every") === -1) return false;
    var active = document.activeElement;
    var focused = active && active !== document.body && target.contains(active);
    return Boolean(focused || dirty(target));
  };

  document.addEventListener("htmx:beforeSwap", function (e) {
    var source = e.detail.requestConfig ? e.detail.requestConfig.elt : e.detail.elt;
    if (window.jeevesKeepsCard(e.detail.target, source)) e.detail.shouldSwap = false;
  });
  document.addEventListener("htmx:load", function (e) { apply(e.detail.elt); });
  document.addEventListener("DOMContentLoaded", function () { apply(document); });
})();
