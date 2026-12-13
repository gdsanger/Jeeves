// Tool classification: tick all, or tick the tools whose suggestion matches. Only ticks boxes;
// nothing is classified until the form is submitted. Delegated, so it survives any swap.
document.addEventListener("change", (event) => {
  const all = event.target.closest("[data-pick-all]");
  if (!all) return;
  for (const box of all.closest("form").querySelectorAll('input[name="tool"]')) {
    box.checked = all.checked;
  }
});
document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-pick]");
  if (!button) return;
  const form = button.closest("form");
  const value = button.dataset.pick;
  for (const box of form.querySelectorAll('input[name="tool"]')) {
    box.checked = box.dataset.suggestion === value;
  }
  form.querySelector('select[name="classification"]').value = value;
});
