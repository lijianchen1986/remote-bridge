import { createApp } from "vue";
import App from "./App.vue";
import "@xterm/xterm/css/xterm.css";
import "./styles.css";

let baselineViewportHeight = Math.max(
  window.innerHeight,
  window.visualViewport?.height ?? 0,
);
let baselineViewportWidth = window.innerWidth;

function syncVisibleAppHeight() {
  // iOS standalone web apps can pan the layout viewport when a terminal's
  // hidden textarea is focused. Reset only the page scroll; never reposition
  // the app shell based on visualViewport.offsetTop, which differs between
  // iOS versions and caused the title bar to be pushed out of view.
  if (window.scrollY !== 0 || window.scrollX !== 0) {
    window.scrollTo(0, 0);
  }
  if (document.documentElement.scrollTop !== 0) {
    document.documentElement.scrollTop = 0;
  }
  if (document.body.scrollTop !== 0) {
    document.body.scrollTop = 0;
  }

  const viewport = window.visualViewport;
  const visibleHeight = Math.max(
    1,
    Math.round(viewport?.height ?? window.innerHeight),
  );
  const widthChanged = window.innerWidth !== baselineViewportWidth;
  if (widthChanged) {
    baselineViewportWidth = window.innerWidth;
    baselineViewportHeight = Math.max(window.innerHeight, visibleHeight);
  }
  const keyboardOpen =
    window.innerWidth <= 900 &&
    Math.max(
      window.innerHeight - visibleHeight,
      baselineViewportHeight - visibleHeight,
    ) > 120;
  const root = document.documentElement;
  if (keyboardOpen) {
    root.classList.add("keyboard-open");
    root.style.setProperty("--app-height", `${visibleHeight}px`);
  } else {
    root.classList.remove("keyboard-open");
    root.style.removeProperty("--app-height");
    baselineViewportHeight = Math.max(
      baselineViewportHeight,
      visibleHeight,
    );
  }
}

syncVisibleAppHeight();
window.addEventListener("resize", syncVisibleAppHeight);
window.addEventListener("orientationchange", () => {
  window.setTimeout(() => {
    baselineViewportWidth = window.innerWidth;
    baselineViewportHeight = Math.max(
      window.innerHeight,
      window.visualViewport?.height ?? 0,
    );
    syncVisibleAppHeight();
  }, 180);
});
window.visualViewport?.addEventListener("resize", syncVisibleAppHeight);
window.visualViewport?.addEventListener("scroll", syncVisibleAppHeight);
window.addEventListener("scroll", syncVisibleAppHeight);
document.addEventListener("focusin", (event) => {
  if (event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement) {
    window.setTimeout(syncVisibleAppHeight, 0);
    window.setTimeout(syncVisibleAppHeight, 180);
  }
});

createApp(App).mount("#app");

if (import.meta.env.PROD && "serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    const hadController = Boolean(navigator.serviceWorker.controller);
    let refreshing = false;
    navigator.serviceWorker.addEventListener("controllerchange", () => {
      if (!hadController || refreshing) return;
      refreshing = true;
      window.location.reload();
    });
    void navigator.serviceWorker
      .register("/sw.js", { scope: "/" })
      .then((registration) => {
        const activateWaiting = () => {
          registration.waiting?.postMessage({ type: "SKIP_WAITING" });
        };
        registration.addEventListener("updatefound", () => {
          registration.installing?.addEventListener("statechange", () => {
            if (registration.installing?.state === "installed") {
              activateWaiting();
            }
          });
        });
        activateWaiting();
        void registration.update();
      })
      .catch(() => {
        // The console remains fully usable if browser policy disables workers.
      });
  });
}

