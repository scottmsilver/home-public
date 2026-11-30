(function (root) {
  "use strict";

  // A successful newer read supersedes earlier reads, even if those complete last.
  function latestRead() {
    let issued = 0;
    let applied = 0;
    return {
      start: () => ++issued,
      accept: ticket => {
        if (ticket <= applied) return false;
        applied = ticket;
        return true;
      },
      invalidate: () => { applied = ++issued; },
    };
  }

  function revisionGate() {
    let latest = null;
    return revision => {
      if (typeof revision !== "string") return latest === null;
      if (latest !== null && revision <= latest) return false;
      latest = revision;
      return true;
    };
  }

  // Send at most one command per resource at a time. Only unsent adjustments
  // can be superseded. Power changes retain their order.
  function commandQueue() {
    const queues = new Map();
    const intentRevisions = new Map();
    let revision = 0;
    function overlaps(a, b) {
      return a === "*" || b === "*" || a === b
        || (a.endsWith(":*") && b.startsWith(a.slice(0, -1)))
        || (b.endsWith(":*") && a.startsWith(b.slice(0, -1)));
    }
    function drain(key, state) {
      const blocked = [...state.active];
      for (const item of [...state.pending]) {
        const conflict = blocked.some(other => !other.parallel || !item.parallel || overlaps(other.channel, item.channel));
        blocked.push(item);
        if (conflict) continue;
        state.pending.splice(state.pending.indexOf(item), 1);
        state.active.add(item);
        Promise.resolve().then(item.send).then(item.resolve, item.reject).then(() => {
          state.active.delete(item);
          drain(key, state);
        });
      }
      if (!state.active.size && !state.pending.length) queues.delete(key);
    }
    function mark(key, channel) {
      if (!intentRevisions.has(key)) intentRevisions.set(key, new Map());
      intentRevisions.get(key).set(channel, ++revision);
    }
    function discard(state, obsolete) {
      if (!state) return;
      state.pending = state.pending.filter(item => {
        if (!obsolete(item)) return true;
        item.resolve(false);
        return false;
      });
    }
    function enqueue(key, send, { adjustment = false, energizes = false, supersede = false, parallel = false, channel = key } = {}) {
      return new Promise((resolve, reject) => {
        if (supersede) enqueue.invalidate(key, channel);
        let state = queues.get(key);
        const fresh = !state;
        if (fresh) {
          state = { pending: [], active: new Set() };
          queues.set(key, state);
        }
        if (adjustment) discard(state, item => item.channel === channel && item.adjustment);
        state.pending.push({ send, resolve, reject, adjustment, energizes, channel, parallel });
        drain(key, state);
      });
    }
    enqueue.invalidate = (key, channel) => {
      mark(key, channel);
      discard(queues.get(key), item => overlaps(item.channel, channel) && (item.adjustment || item.energizes));
    };
    enqueue.capture = (key, channel) => {
      const started = revision;
      return () => {
        for (const [changed, at] of intentRevisions.get(key) || []) {
          if (at > started && overlaps(changed, channel)) return false;
        }
        return true;
      };
    };
    enqueue.begin = (key, channel) => {
      mark(key, channel);
      return enqueue.capture(key, channel);
    };
    return enqueue;
  }

  // A write response acknowledges delivery. A fresh device read confirms it.
  async function confirmAdjustment(value, { current, write, read, expected, wait }) {
    const matches = (a, b) => Number.isFinite(a) && Number.isFinite(b) && Math.abs(a - b) <= 1;
    let actual;
    for (let attempt = 0; attempt < 2; attempt++) {
      if (!current()) return { status: "superseded" };
      try { await write(value); } catch (_) { /* read back even if delivery was uncertain */ }
      if (!current()) return { status: "superseded" };
      await wait();
      if (!current()) return { status: "superseded" };
      let observation;
      try { observation = await read(); } catch (_) { return { status: "failed" }; }
      if (!current()) return { status: "superseded" };
      actual = observation?.value;
      if (!Number.isFinite(actual)) return { status: "failed" };
      if (observation.ready === false) return { status: "changed", value: actual };
      if (matches(actual, value)) return { status: "confirmed", value: actual };
      // A value this gesture never used may be a newer adjustment elsewhere.
      if (![...expected].some(v => matches(actual, v))) return { status: "changed", value: actual };
    }
    return { status: "failed", value: actual };
  }

  const api = { latestRead, revisionGate, commandQueue, confirmAdjustment };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.ControlOrder = api;
})(typeof window === "undefined" ? globalThis : window);
