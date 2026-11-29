// Keep credentials out of NEXT_PUBLIC_* and the static frontend bundle.
let tokenPromise = null;

function validToken(value) {
  return typeof value === "string" && value.length >= 32 && !/\s/.test(value);
}

export async function getControlHeaders() {
  if (typeof window === "undefined") {
    throw new Error("Desktop authentication requires a local app session.");
  }
  if (!tokenPromise) {
    tokenPromise = (async () => {
      let token;
      if (window.__TAURI_INTERNALS__) {
        const { invoke } = await import("@tauri-apps/api/core");
        token = await invoke("control_token");
      } else {
        token = window.prompt(
          "Local browser development: enter PEKKA_CONTROL_TOKEN from your Windows launcher setup. The key stays in memory for this page."
        );
      }
      if (!validToken(token)) {
        throw new Error("Authentication required. Start the desktop app with run.ps1, or enter a valid local development key.");
      }
      return token;
    })();
  }
  // Do not repeatedly prompt from background status polling after cancellation.
  const token = await tokenPromise;
  return { Authorization: `Bearer ${token}` };
}
