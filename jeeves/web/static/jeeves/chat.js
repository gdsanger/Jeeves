// Chat page: Enter sends the message (Shift+Enter makes a new line), the box grows with its
// text, and the thread stays scrolled to the newest message. No logic beyond the form submit.
(function () {
  "use strict";

  function grow(box) {
    box.style.height = "auto";
    box.style.height = Math.min(box.scrollHeight + 2, 240) + "px";
  }

  function hasContent(form) {
    var box = form.querySelector("textarea[name=text]");
    var files = form.querySelector("input[type=file]");
    return (box && box.value.trim() !== "") || (files && files.files && files.files.length > 0);
  }

  var follow = true;  // the polled refresh replaces the element, so the state lives here

  function thread() { return document.getElementById("chat-thread"); }

  function toEnd(force) {
    var t = thread();
    if (t && (force || follow)) t.scrollTop = t.scrollHeight;
  }

  document.addEventListener("keydown", function (e) {
    var box = e.target;
    if (!box || !box.matches || !box.matches(".chat-form textarea[name=text]")) return;
    if (e.key !== "Enter" || e.shiftKey || e.ctrlKey || e.altKey || e.metaKey) return;
    // An input method (e.g. for accents) confirms its candidate with Enter: not a send.
    if (e.isComposing || e.keyCode === 229) return;
    e.preventDefault();
    var form = box.form;
    if (!form || form.dataset.sending === "1" || !hasContent(form)) return;
    form.dataset.sending = "1";
    if (form.requestSubmit) form.requestSubmit(); else form.submit();
  });

  document.addEventListener("input", function (e) {
    if (e.target.matches && e.target.matches(".chat-form textarea[name=text]")) grow(e.target);
  });

  // Follow the end of the thread only while the person is reading the end.
  document.addEventListener("scroll", function (e) {
    var t = e.target;
    if (t && t.id === "chat-thread") follow = t.scrollHeight - t.scrollTop - t.clientHeight < 80;
  }, true);

  document.addEventListener("htmx:afterSettle", function () { toEnd(false); });

  document.addEventListener("DOMContentLoaded", function () {
    var box = document.querySelector(".chat-form textarea[name=text]");
    if (box) grow(box);
    toEnd(true);
    if (box && thread()) box.focus({ preventScroll: true });
  });
})();
