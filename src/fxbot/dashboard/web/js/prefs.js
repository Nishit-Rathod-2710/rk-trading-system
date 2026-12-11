// Browser memory for view preferences (theme, chart overlays, filters, manual trade inputs).
// Everything is per browser and best effort: storage can be blocked (private mode, policies), so every read
// falls back to the default and every write is allowed to fail silently. Never used for anything that must
// be reliable; the bot's real state always comes from the server.

const PREFIX = "goldbot.";

export const prefs = {
  /** Stored JSON value, or the fallback. Plain objects are merged over the fallback so new keys get defaults. */
  get(key, fallback = null) {
    let raw = null;
    try { raw = localStorage.getItem(PREFIX + key); } catch { return fallback; }
    if (raw === null) return fallback;
    try {
      const v = JSON.parse(raw);
      if (isPlain(fallback) && isPlain(v)) return { ...fallback, ...v };
      return v ?? fallback;
    } catch {
      return fallback;
    }
  },

  set(key, value) {
    try { localStorage.setItem(PREFIX + key, JSON.stringify(value)); } catch { /* storage blocked: lasts this visit */ }
  },

  remove(key) {
    try { localStorage.removeItem(PREFIX + key); } catch { /* ignore */ }
  },
};

function isPlain(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}
