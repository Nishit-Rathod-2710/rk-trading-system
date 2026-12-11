// Tiny shared state with topic subscriptions. Filled by app.js from the SSE stream and the polling fallback.
// Topics: "status", "positions", "approvals", "event" (one new feed event), "online" (boolean).

const listeners = new Map();
const MAX_EVENTS = 300;

export const store = {
  status: null,
  positions: new Map(), // ticket -> Position
  approvals: new Map(), // id -> Approval
  events: [], // oldest first
  lastEventId: 0,
  lastStatusAt: 0, // Date.now() of the last status from stream or poll
  online: false,
  session: null,

  on(topic, fn) {
    if (!listeners.has(topic)) listeners.set(topic, new Set());
    listeners.get(topic).add(fn);
    return () => listeners.get(topic).delete(fn);
  },

  emit(topic, data) {
    for (const fn of listeners.get(topic) || []) {
      try { fn(data); } catch (e) { console.error("listener for " + topic + " failed", e); }
    }
  },

  setStatus(s) {
    this.status = s;
    this.lastStatusAt = Date.now();
    this.emit("status", s);
  },

  setPositions(list) {
    this.positions = new Map(list.map((p) => [p.ticket, p]));
    this.emit("positions", this.positionList());
  },

  upsertPosition(action, p) {
    if (action === "closed") this.positions.delete(p.ticket);
    else this.positions.set(p.ticket, p);
    this.emit("positions", this.positionList());
  },

  positionList() {
    return [...this.positions.values()].sort((a, b) => String(a.opened_at).localeCompare(String(b.opened_at)));
  },

  setApprovals(list) {
    this.approvals = new Map(list.map((a) => [a.id, a]));
    this.emit("approvals", this.approvalList());
  },

  applyApproval(msg) {
    if (msg.action === "added") this.approvals.set(msg.approval.id, msg.approval);
    else this.approvals.delete(msg.approval.id);
    this.emit("approvals", this.approvalList());
  },

  approvalList() {
    return [...this.approvals.values()].sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)));
  },

  addEvents(list) {
    let added = 0;
    for (const ev of list) {
      if (typeof ev.id === "number" && ev.id <= this.lastEventId) continue;
      this.events.push(ev);
      if (typeof ev.id === "number") this.lastEventId = ev.id;
      added++;
      this.emit("event", ev);
    }
    if (this.events.length > MAX_EVENTS) this.events.splice(0, this.events.length - MAX_EVENTS);
    return added;
  },

  setOnline(v) {
    if (v === this.online) return;
    this.online = v;
    this.emit("online", v);
  },
};
