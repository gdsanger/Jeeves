// HTML editor for mail bodies before approval (ADR 0073). No package, no build step: a
// contenteditable area with a small toolbar. The server sanitizes whatever arrives here, so this
// script only formats; it is never the safety line. Delegated on document, survives HTMX swaps.
(function () {
  "use strict";

  function editorOf(el) {
    var form = el.closest("form.mail-editor-form");
    return form ? form.querySelector("[data-mail-editor]") : null;
  }

  document.addEventListener("mousedown", function (event) {
    // Keep the selection in the text while a toolbar button is pressed.
    if (event.target.closest(".mail-toolbar button")) event.preventDefault();
  });

  document.addEventListener("click", function (event) {
    var button = event.target.closest(".mail-toolbar button[data-cmd]");
    if (!button) return;
    var editor = editorOf(button);
    if (!editor) return;
    editor.focus();
    var cmd = button.dataset.cmd;
    var value = button.dataset.value || null;
    if (cmd === "createLink") {
      value = window.prompt(button.dataset.prompt || "URL", "https://");
      if (!value || !/^(https?:|mailto:)/i.test(value.trim())) return;
      value = value.trim();
    }
    document.execCommand(cmd, false, value);
    editor.dataset.dirty = "1";
  });

  document.addEventListener("input", function (event) {
    if (event.target.matches && event.target.matches("[data-mail-editor]")) {
      event.target.dataset.dirty = "1";
    }
  });

  document.addEventListener("paste", function (event) {
    // Paste as plain text: formatting from Word or a web page brings markup nobody wants in a
    // mail; the toolbar formats instead.
    var editor = event.target.closest && event.target.closest("[data-mail-editor]");
    if (!editor || !event.clipboardData) return;
    event.preventDefault();
    document.execCommand("insertText", false, event.clipboardData.getData("text/plain"));
  });

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form.matches || !form.matches("form.mail-editor-form")) return;
    var editor = form.querySelector("[data-mail-editor]");
    form.querySelector("input[name=html]").value = editor ? editor.innerHTML : "";
    if (editor) editor.dataset.dirty = "";
  });

  window.addEventListener("beforeunload", function (event) {
    if (document.querySelector("[data-mail-editor][data-dirty='1']")) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
})();
