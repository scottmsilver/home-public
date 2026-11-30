const { test } = require("node:test");
const assert = require("node:assert/strict");
const { latestRead, revisionGate, commandQueue } = require("./control-order.js");

test("a delayed pre-OFF snapshot cannot repaint all heaters ON", () => {
  const order = latestRead();
  const before = order.start();
  const after = order.start();
  const final = order.start();
  const displayed = [];
  for (const [ticket, status] of [[after, "OFF"], [before, "ON"], [final, "OFF"]]) {
    if (order.accept(ticket)) displayed.push(status);
  }
  assert.deepEqual(displayed, ["OFF", "OFF"]);
});

test("stream and HTTP snapshots use the same revision gate", () => {
  const accept = revisionGate();
  assert.equal(accept("0002.0001"), true);
  assert.equal(accept("0001.9999"), false);
  assert.equal(accept("0002.0001"), false);
  assert.equal(accept("0002.0002"), true);
});

test("OFF cancels queued slider updates and waits behind the in-flight command", async () => {
  const enqueue = commandQueue();
  const seen = [];
  let finish;
  const active = enqueue("heater:1", () => new Promise(resolve => {
    seen.push("level:50");
    finish = resolve;
  }), { adjustment: true });
  const obsolete = enqueue("heater:1", () => seen.push("level:30"), { adjustment: true });
  const off = enqueue("heater:1", () => seen.push("off"), { supersede: true });
  assert.equal(await obsolete, false);
  assert.deepEqual(seen, ["level:50"]);
  finish();
  await active;
  await off;
  assert.deepEqual(seen, ["level:50", "off"]);
});

test("group lights OFF discards queued brightness for individual lights", async () => {
  const enqueue = commandQueue();
  const seen = [];
  let finish;
  const active = enqueue("patio", () => new Promise(resolve => {
    seen.push("light one:30");
    finish = resolve;
  }), {adjustment: true, channel: "lights:one"});
  const queued = enqueue("patio", () => seen.push("light one:40"), {adjustment: true, channel: "lights:one"});
  const off = enqueue("patio", () => seen.push("lights off"), {supersede: true, channel: "lights:*"});
  await Promise.resolve();
  finish();
  await active;
  assert.equal(await queued, false);
  await off;
  assert.deepEqual(seen, ["light one:30", "lights off"]);
});

test("release replaces a queued preview and follows the in-flight value", async () => {
  const enqueue = commandQueue();
  const sent = [];
  let finish;
  const preview = enqueue("volume", () => new Promise(resolve => {
    sent.push(35);
    finish = resolve;
  }), {adjustment: true});
  const queued = enqueue("volume", () => sent.push(50), {adjustment: true});
  const release = enqueue("volume", () => sent.push(60), {adjustment: true});
  assert.equal(await queued, false);
  assert.deepEqual(sent, [35]);
  finish();
  await Promise.all([preview, release]);
  assert.deepEqual(sent, [35, 60]);
});

test("OFF invalidates an earlier gesture in the affected group only", async () => {
  const enqueue = commandQueue();
  const group = enqueue.capture("patio", "lights:*");
  const one = enqueue.capture("patio", "lights:one");
  const two = enqueue.capture("patio", "lights:two");
  await enqueue("patio", () => true, {supersede: true, channel: "lights:one"});
  assert.equal(group(), false);
  assert.equal(one(), false);
  assert.equal(two(), true);
  assert.equal(enqueue.capture("patio", "lights:one")(), true);
});

test("confirmation retries only the device that missed the final value", async () => {
  const { confirmAdjustment } = require("./control-order.js");
  const writes = [];
  const a = await confirmAdjustment(65, {
    current: () => true, write: v => writes.push(["a", v]),
    read: () => ({value: 65}), expected: new Set([35]), wait: () => {},
  });
  let polls = 0;
  const b = await confirmAdjustment(65, {
    current: () => true, write: v => writes.push(["b", v]),
    read: () => ({value: ++polls === 1 ? 35 : 65}), expected: new Set([35]), wait: () => {},
  });
  assert.equal(a.status, "confirmed");
  assert.equal(b.status, "confirmed");
  assert.deepEqual(writes, [["a",65],["b",65],["b",65]]);
});

test("newer intent or an external adjustment prevents a retry", async () => {
  const { confirmAdjustment } = require("./control-order.js");
  for (const invalidation of ["off", "external"]) {
    let current = true;
    let writes = 0;
    const result = await confirmAdjustment(65, {
      current: () => current, write: () => ++writes, wait: () => {},
      read: () => {
        if (invalidation === "off") current = false;
        return {value: 42};
      },
      expected: new Set([35]),
    });
    assert.equal(result.status, invalidation === "off" ? "superseded" : "changed");
    assert.equal(writes, 1);
  }
});

test("an unreachable device is not retried without a fresh observation", async () => {
  const { confirmAdjustment } = require("./control-order.js");
  let writes = 0;
  const result = await confirmAdjustment(65, {
    current: () => true, write: () => ++writes, wait: () => {},
    read: () => { throw new Error("unreachable"); }, expected: new Set([35]),
  });
  assert.equal(result.status, "failed");
  assert.equal(writes, 1);
});

test("Goodnight waits for in-flight fixtures and discards unsent levels", async () => {
  const queue = commandQueue();
  const done = [];
  const active = ["a", "b"].map(id => queue("patio", () => new Promise(resolve => done.push(resolve)),
    {parallel:true, adjustment:true, channel:"lights:" + id}));
  const stale = queue("patio", () => assert.fail("stale brightness"), {parallel:true, adjustment:true, channel:"lights:a"});
  let sent = false;
  const off = queue("patio", () => { sent = true; }, {supersede:true, channel:"*"});
  assert.equal(await stale, false);
  assert.equal(done.length, 2);
  done[0]();
  await active[0];
  assert.equal(sent, false);
  done[1]();
  await off;
  assert.equal(sent, true);
});
