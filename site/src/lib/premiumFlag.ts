// "Premium features are locked for me", remembered in the browser so the sidebar can show a lock on
// Agent without a request of its own (it rides on the job list's first load). Written whenever the
// billing or quota answer arrives; the server still decides every request (api/src/billing.py).
const KEY = "aventra:premium-locked";
const listeners = new Set<() => void>();

export function setPremiumLocked(locked: boolean) {
  try {
    if (locked) localStorage.setItem(KEY, "1");
    else localStorage.removeItem(KEY);
  } catch {}
  listeners.forEach((fn) => fn());
}

export function readPremiumLocked(): boolean {
  try { return localStorage.getItem(KEY) === "1"; } catch { return false; }
}

export function subscribePremiumLocked(fn: () => void) {
  listeners.add(fn);
  const onStorage = (e: StorageEvent) => { if (e.key === KEY) fn(); };
  addEventListener("storage", onStorage);
  return () => { listeners.delete(fn); removeEventListener("storage", onStorage); };
}
