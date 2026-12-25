// Quick capture (ADR 0124).
// - A draft that was not confirmed as sent is kept in this browser with its capture id; after
//   an interrupted submission the page restores it, so sending again reuses the same id and
//   the server creates one item only.
// - The review fields (date, people) are refreshed from the text until the person edits one
//   of them; from then on their values stay as typed.
// - The matter fields show only when "Vorgang" is chosen.
(function () {
  "use strict";
  var form = document.querySelector("[data-capture-form]");
  if (!form) return;
  var KEY = "jeeves:capture:draft";
  var idField = form.querySelector('input[name="capture_id"]');
  var text = form.querySelector('textarea[name="text"]');
  var link = form.querySelector('input[name="link"]');
  var prefilled = form.querySelector('input[name="prefilled"]');

  function read() {
    try { return JSON.parse(localStorage.getItem(KEY) || "null"); } catch (e) { return null; }
  }
  function clear() { try { localStorage.removeItem(KEY); } catch (e) { /* private mode */ } }

  var done = form.getAttribute("data-done");
  var draft = read();
  if (done && draft && draft.id === done) clear();
  else if (draft && draft.id && !done && !text.value && !(link && link.value)) {
    idField.value = draft.id;
    text.value = draft.text || "";
    if (link) link.value = draft.link || "";
    if (prefilled) prefilled.value = draft.prefilled || "";
    var kind = form.querySelector('input[name="kind"][value="' + (draft.kind || "") + '"]');
    if (kind) kind.checked = true;
    var note = form.querySelector("[data-restored]");
    if (note) note.hidden = false;
  }

  form.addEventListener("submit", function () {
    var kind = form.querySelector('input[name="kind"]:checked');
    try {
      localStorage.setItem(KEY, JSON.stringify({
        id: idField.value,
        text: text.value,
        link: link ? link.value : "",
        prefilled: prefilled ? prefilled.value : "",
        kind: kind ? kind.value : "",
      }));
    } catch (e) { /* private mode: retry still works while the page stays open */ }
  });

  var reviewed = false;
  form.addEventListener("input", function (e) {
    if (e.target.closest && e.target.closest("#capture-review")) reviewed = true;
  });
  document.body.addEventListener("htmx:beforeRequest", function (e) {
    if (reviewed && e.target.matches && e.target.matches("[data-review-source]")) e.preventDefault();
  });

  var matterOnly = form.querySelector("[data-matter-only]");
  function toggle() {
    var kind = form.querySelector('input[name="kind"]:checked');
    if (matterOnly) matterOnly.hidden = !(kind && kind.value === "matter");
  }
  form.addEventListener("change", function (e) {
    if (e.target.name === "kind") toggle();
  });
  toggle();
})();
