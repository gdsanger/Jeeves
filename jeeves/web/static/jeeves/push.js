// Web push on this device (ADR 0082). Registers the service worker on every page; the
// buttons on /benachrichtigungen/ subscribe or unsubscribe this browser.
(function () {
  const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const swUrl = "/sw.js";
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register(swUrl, { scope: "/" }).catch(() => {});
    });
  }

  function csrf() {
    const m = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  function keyBytes(base64) {
    const padded = (base64 + "===".slice((base64.length + 3) % 4)).replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(padded);
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }

  async function post(url, body) {
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
      body: JSON.stringify(body),
    });
    let data = {};
    try { data = await response.json(); } catch (e) { data = {}; }
    if (!response.ok || !data.ok) throw new Error(data.error || "Fehler " + response.status);
    return data;
  }

  async function current() {
    const reg = await navigator.serviceWorker.ready;
    return { reg, sub: await reg.pushManager.getSubscription() };
  }

  async function refresh(box) {
    const state = box.querySelector("[data-push-state]");
    const on = box.querySelector("[data-push-on]");
    const off = box.querySelector("[data-push-off]");
    if (!supported) {
      state.textContent = box.dataset.textUnsupported;
      on.hidden = off.hidden = true;
      return;
    }
    if (Notification.permission === "denied") {
      state.textContent = box.dataset.textDenied;
      on.hidden = off.hidden = true;
      return;
    }
    const { sub } = await current();
    state.textContent = sub ? box.dataset.textOn : box.dataset.textOff;
    on.hidden = !!sub;
    off.hidden = !sub;
  }

  async function enable(box) {
    const permission = await Notification.requestPermission();
    if (permission !== "granted") return refresh(box);
    const { reg } = await current();
    let sub = await reg.pushManager.getSubscription();
    if (!sub) {
      sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: keyBytes(box.dataset.key),
      });
    }
    await post(box.dataset.subscribeUrl, sub.toJSON());
    window.location.reload();
  }

  async function disable(box) {
    const { sub } = await current();
    if (sub) {
      await post(box.dataset.unsubscribeUrl, { endpoint: sub.endpoint });
      await sub.unsubscribe();
    }
    window.location.reload();
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-push-on], [data-push-off]");
    if (!button) return;
    const box = button.closest("[data-push]");
    if (!box) return;
    event.preventDefault();
    const action = button.hasAttribute("data-push-on") ? enable : disable;
    const error = box.querySelector("[data-push-error]");
    error.textContent = "";
    button.disabled = true;
    action(box).catch((e) => {
      error.textContent = e.message || String(e);
      button.disabled = false;
    });
  });

  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-push]").forEach((box) => refresh(box).catch(() => {}));
  });
})();
