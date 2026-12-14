import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { MacroClock, dailyBriefDue, dueAt } from "../worker.js";
import schedule from "../../macro_schedule.json" with { type: "json" };

const baseTime = Date.parse("2026-10-20T12:00:00Z"); // 19:00 Thai
const freshLedger = () => ({ version: 1, activated_on: "2026-10-15", days: {} });
const env = {
  ENABLED: "true", REPOSITORY: "owner/repo", WORKFLOW: "scheduled-send.yml",
  BRIEF_WORKFLOW: "daily-brief.yml",
  REF: "main", GH_DISPATCH_TOKEN: "test-token", CONTROL_TOKEN: "x".repeat(64),
};

function fixture(t) {
  let now = baseTime;
  const values = new Map();
  const ctx = { storage: {
    async get(key) { return structuredClone(values.get(key)); },
    async put(key, value) { values.set(key, structuredClone(value)); },
  }};
  const f = {
    ctx, ledger: freshLedger(), runs: [], calls: [], paused: false,
    briefLedger: { version: 1, activated_on: "2026-10-15", days: {} },
    ledgerError: false, ledgerRedirect: false, postError: false, variablesForbidden: false,
    advance(ms) { now += ms; },
    setTime(iso) { now = Date.parse(iso); },
    clock: new MacroClock(ctx, env),
    tick() { return this.clock.fetch(new Request("https://clock/tick", {
      method: "POST", headers: { "X-Clock-Source": "cron" },
    })).then((r) => r.json()); },
    brief() { return this.clock.fetch(new Request("https://clock/brief", {
      method: "POST", headers: { "X-Clock-Source": "cron" },
    })).then((r) => r.json()); },
  };
  t.mock.method(Date, "now", () => now);
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(options.redirect, "manual", "Cloudflare-safe redirect mode must not forward auth");
    f.calls.push({ path: new URL(url).pathname, method: options.method || "GET", body: options.body });
    if (url.includes("/actions/variables/"))
      return f.paused ? Response.json({ value: "false" }) : Response.json({}, { status: 404 });
    if (url.includes("/actions/variables?"))
      return f.variablesForbidden ? Response.json({}, { status: 403 }) : Response.json({ variables: [] });
    if (url.includes("/contents/brief_delivery.json"))
      return Response.json({ content: btoa(JSON.stringify(f.briefLedger)) });
    if (url.includes("/contents/")) {
      if (f.ledgerRedirect) return new Response(null, { status: 302, headers: { Location: "https://example.invalid" } });
      if (f.ledgerError) return Response.json({}, { status: 403 });
      return Response.json({ content: btoa(JSON.stringify(f.ledger)) });
    }
    if (url.includes("/runs?")) return Response.json({ workflow_runs: f.runs });
    if (url.endsWith("/dispatches")) {
      if (f.postError) throw new Error("test-token must not leak");
      return new Response(null, { status: 204 });
    }
    throw new Error("Unexpected endpoint");
  });
  f.posts = () => f.calls.filter((call) => call.method === "POST");
  return f;
}

test("morning brief confirms Telegram delivery each day including bank holidays and weekends", async (t) => {
  const f = fixture(t);
  for (const day of ["2026-12-10", "2026-12-12", "2026-12-13", "2026-12-14", "2028-01-01"]) {
    f.setTime(`${day}T07:45:00+07:00`);
    const first = await f.brief();
    assert.equal(first.last_brief_dispatch.day, day);
    assert.equal(first.brief_status, "awaiting_confirmation");
    assert.deepEqual(JSON.parse(f.posts().at(-1).body), { ref: "main", inputs: { scheduled_day: day } });
    f.briefLedger.days[day] = { status: "sent", message_id: 42, at: `${day}T07:45:30+07:00` };
    f.advance(60_000);
    const confirmation = await f.brief();
    assert.equal(confirmation.brief_status, "confirmed");
    assert.equal(confirmation.last_brief_confirmed.message_id, 42);
  }
  assert.equal(f.posts().length, 5);
  assert.ok(f.posts().every(({ path }) => path.endsWith("/daily-brief.yml/dispatches")));
  assert.equal(dailyBriefDue(Date.parse("2026-12-12T07:44:59+07:00")), null);
  assert.equal(dailyBriefDue(Date.parse("2026-12-12T09:59:59+07:00")), "2026-12-12");
  assert.equal(dailyBriefDue(Date.parse("2026-12-12T10:00:00+07:00")), null);
});

test("morning brief recovers from dispatch failure or missing acknowledgement with bounded retries", async (t) => {
  const f = fixture(t);
  f.setTime("2026-12-12T07:45:00+07:00");
  f.postError = true;
  const failure = await f.brief();
  assert.equal(failure.brief_status, "error");
  assert.doesNotMatch(failure.brief_error, /test-token/);
  f.postError = false;
  f.advance(60_000);
  assert.equal((await f.brief()).brief_status, "awaiting_confirmation");
  assert.equal(f.posts().length, 1);
  f.advance(7 * 60_000);
  assert.equal((await f.brief()).last_brief_dispatch.attempts, 2);
  assert.equal(f.posts().length, 2);
  f.briefLedger.days["2026-12-12"] = { status: "sending" };
  f.advance(8 * 60_000);
  assert.equal((await f.brief()).brief_status, "awaiting_review");
  assert.equal(f.posts().length, 2);
  f.setTime("2026-12-12T10:07:00+07:00");
  assert.equal((await f.brief()).brief_alert, true);
  assert.equal((await f.brief()).brief_alert, false);
  assert.equal(f.posts().length, 2);
});

test("calendar uses Thai time, opening round, half hours, holidays and cutoff", () => {
  assert.equal(dueAt(Date.parse("2026-10-20T02:44:59Z")).slot, null);
  assert.equal(dueAt(Date.parse("2026-10-20T02:45:00Z")).slot, "09:45");
  assert.equal(dueAt(Date.parse("2026-10-20T03:29:59Z")).slot, "10:00");
  assert.equal(dueAt(Date.parse("2026-10-20T03:30:00Z")).slot, "10:30");
  assert.equal(dueAt(Date.parse("2026-10-20T14:30:01Z")).slot, null);
  assert.equal(dueAt(Date.parse("2026-10-23T03:30:00Z")).reason, "bank_closed");
  assert.equal(dueAt(Date.parse("2026-10-24T03:30:00Z")).reason, "bank_closed");
  assert.equal(dueAt(Date.parse("2027-01-04T03:30:00Z")).slot, "10:30");
});

test("new policy serves all 35 rounds on its trading day", () => {
  const slots = schedule.schedule_changes[0].send_times;
  assert.equal(slots.length, 35);
  for (const slot of slots) {
    const followingDay = slot < "04:00";
    const day = followingDay ? "2026-10-28" : "2026-10-27";
    const timestamp = Date.parse(`${day}T${slot}:00+07:00`);
    assert.deepEqual(dueAt(timestamp), { day: "2026-10-27", slot, reason: null });
  }
});

test("breaks, cutoff and rollover boundaries do not create extra sends", () => {
  const cases = [
    ["2026-10-27T07:59:59+07:00", null, "outside_window"],
    ["2026-10-27T16:55:00+07:00", "16:30", null],
    ["2026-10-27T16:55:01+07:00", null, "outside_window"],
    ["2026-10-27T18:59:59+07:00", null, "outside_window"],
    ["2026-10-28T03:30:00+07:00", "03:00", null],
    ["2026-10-28T03:30:01+07:00", null, "outside_window"],
    ["2026-10-28T04:00:00+07:00", null, "outside_window"],
  ];
  for (const [iso, slot, reason] of cases) {
    const due = dueAt(Date.parse(iso));
    assert.equal(due.slot, slot, iso);
    assert.equal(due.reason, reason, iso);
    assert.equal(due.day, iso.startsWith("2026-10-28T03:") ? "2026-10-27" : iso.slice(0, 10));
  }
});

test("night sessions use trading-day holidays and weekdays", () => {
  assert.deepEqual(dueAt(Date.parse("2026-12-10T01:00:00+07:00")),
    { day: "2026-12-09", slot: "01:00", reason: null }); // holiday morning
  assert.deepEqual(dueAt(Date.parse("2026-12-10T19:00:00+07:00")),
    { day: "2026-12-10", slot: null, reason: "bank_closed" });
  assert.deepEqual(dueAt(Date.parse("2026-10-31T03:00:00+07:00")),
    { day: "2026-10-30", slot: "03:00", reason: null }); // Friday session
  assert.deepEqual(dueAt(Date.parse("2026-11-01T03:00:00+07:00")),
    { day: "2026-10-31", slot: null, reason: "bank_closed" });
  assert.deepEqual(dueAt(Date.parse("2026-11-02T03:00:00+07:00")),
    { day: "2026-11-01", slot: null, reason: "bank_closed" });
});

test("policy effective date does not retroactively change the prior night", () => {
  assert.deepEqual(dueAt(Date.parse("2026-10-23T03:00:00+07:00")),
    { day: "2026-10-23", slot: null, reason: "bank_closed" });
  assert.deepEqual(dueAt(Date.parse("2026-10-22T21:30:00+07:00")),
    { day: "2026-10-22", slot: "21:00", reason: null });
  assert.deepEqual(dueAt(Date.parse("2026-10-22T22:00:00+07:00")),
    { day: "2026-10-22", slot: null, reason: "outside_window" });
  assert.deepEqual(dueAt(Date.parse("2026-10-24T03:00:00+07:00")),
    { day: "2026-10-24", slot: null, reason: "bank_closed" });
  assert.deepEqual(dueAt(Date.parse("2026-10-27T03:00:00+07:00")),
    { day: "2026-10-27", slot: null, reason: "outside_window" });
  assert.deepEqual(dueAt(Date.parse("2026-10-26T21:30:00+07:00")),
    { day: "2026-10-26", slot: "21:00", reason: null });
  assert.equal(dueAt(Date.parse("2026-10-26T22:00:00+07:00")).slot, null);
});

test("unconfigured calendar years fail closed by trading day", () => {
  assert.equal(dueAt(Date.parse("2028-01-01T03:00:00+07:00")).day, "2027-12-31");
  assert.throws(() => dueAt(Date.parse("2028-01-01T04:00:00+07:00")), /calendar/);
});

test("dispatches independently, then confirms Telegram acknowledgement without resending", async (t) => {
  const f = fixture(t);
  const first = await f.tick();
  assert.equal(first.status, "awaiting_confirmation");
  assert.equal(first.last_dispatch.source, "cron");
  assert.equal(first.last_confirmed, null);
  assert.deepEqual(JSON.parse(f.posts()[0].body), { ref: "main", inputs: { preview: false } });
  f.ledger.days["2026-10-20"] = {
    covered_through: "19:00",
    attempts: { "19:00": { status: "sent", message_id: 987, updated_at: "2026-10-20T19:00:30+07:00" } },
  };
  f.advance(60_000);
  const confirmed = await f.tick();
  assert.equal(confirmed.status, "confirmed");
  assert.equal(confirmed.last_confirmed.message_id, 987);
  assert.equal(confirmed.cron_ticks, 2);
  assert.equal(f.posts().length, 1);
  f.advance(30 * 60_000);
  assert.equal((await f.tick()).due_slot, "19:30");
  assert.equal(f.posts().length, 2);
});

test("already delivered by GitHub backup is not sent again", async (t) => {
  const f = fixture(t);
  f.ledger.days["2026-10-20"] = {
    covered_through: "19:00", attempts: {
      "16:15": { status: "sent", message_id: 1 }, "19:00": { status: "sent", message_id: 2 },
    },
  };
  assert.equal((await f.tick()).status, "confirmed");
  assert.equal(f.posts().length, 0);
});

test("midnight coverage and acknowledgement use trading-day slot order", async (t) => {
  const f = fixture(t);
  f.setTime("2026-10-28T00:30:00+07:00");
  f.ledger.days["2026-10-27"] = {
    covered_through: "00:30", attempts: {
      "23:30": { status: "sent", message_id: 1 },
      "00:30": { status: "sent", message_id: 2 },
    },
  };
  const confirmed = await f.tick();
  assert.equal(confirmed.status, "confirmed");
  assert.equal(confirmed.day, "2026-10-27");
  assert.equal(confirmed.last_confirmed.slot, "00:30");
  assert.equal(f.posts().length, 0);
  f.setTime("2026-10-28T01:00:00+07:00");
  assert.equal((await f.tick()).last_dispatch.key, "2026-10-27/01:00");
  assert.equal(f.posts().length, 1);
});

test("an evening acknowledgement cannot cover a later midnight slot", async (t) => {
  const f = fixture(t);
  f.setTime("2026-10-28T00:30:00+07:00");
  f.ledger.days["2026-10-27"] = {
    covered_through: "23:30", attempts: {
      "23:30": { status: "sent", message_id: 1 },
    },
  };
  assert.equal((await f.tick()).last_dispatch.key, "2026-10-27/00:30");
  assert.equal(f.posts().length, 1);
});

test("concurrent ticks and object restart respect persisted dispatch cooldown", async (t) => {
  const f = fixture(t);
  await Promise.all([f.tick(), f.tick()]);
  f.clock = new MacroClock(f.ctx, env);
  await f.tick();
  assert.equal(f.posts().length, 1);
  f.advance(5 * 60_000);
  await f.tick();
  assert.equal(f.posts().length, 2);
});

test("ambiguous dispatch is throttled and errors do not expose credentials", async (t) => {
  const f = fixture(t);
  f.postError = true;
  const first = await f.tick();
  assert.equal(first.status, "error");
  assert.ok(!JSON.stringify(first).includes("test-token"));
  await f.tick();
  assert.equal(f.posts().length, 1);
  for (let attempt = 0; attempt < 3; attempt++) {
    f.advance(5 * 60_000);
    await f.tick();
  }
  assert.equal(f.posts().length, 3);
  assert.equal((await f.tick()).status, "needs_review");
});

test("active GitHub jobs do not receive overlapping dispatches", async (t) => {
  const f = fixture(t);
  f.runs = [{ id: 15, status: "queued", created_at: new Date(baseTime).toISOString() }];
  assert.equal((await f.tick()).status, "workflow_pending");
  assert.equal(f.posts().length, 0);
  f.runs = [];
  assert.equal((await f.tick()).status, "awaiting_confirmation");
  assert.equal(f.posts().length, 1);
});

test("pause switch and missing ledger fail closed", async (t) => {
  const f = fixture(t);
  f.paused = true;
  assert.equal((await f.tick()).status, "paused");
  f.paused = false;
  f.ledgerError = true;
  assert.equal((await f.tick()).status, "error");
  assert.equal(f.posts().length, 0);
});

test("an unset pause variable requires proof of Variables read access", async (t) => {
  const f = fixture(t);
  f.variablesForbidden = true;
  const state = await f.tick();
  assert.equal(state.status, "error");
  assert.equal(f.posts().length, 0);
});

test("GitHub redirects are rejected rather than forwarding credentials", async (t) => {
  const f = fixture(t);
  f.ledgerRedirect = true;
  const state = await f.tick();
  assert.equal(state.status, "error");
  assert.equal(state.error, "GitHub API HTTP 302");
  assert.equal(f.posts().length, 0);
});

test("uncertain or failed delivery is not automatically replayed", async (t) => {
  const f = fixture(t);
  for (const status of ["uncertain", "failed"]) {
    f.ledger.days["2026-10-20"] = { covered_through: "", attempts: { "19:00": { status } } };
    assert.equal((await f.tick()).status, "needs_review");
  }
  assert.equal(f.posts().length, 0);
  f.advance(30 * 60_000);
  assert.equal((await f.tick()).status, "awaiting_confirmation");
});

test("sender leases and backoff are respected", async (t) => {
  const f = fixture(t);
  f.ledger.days["2026-10-20"] = {
    covered_through: "", attempts: { "19:00": { status: "preparing", lease_until: baseTime / 1000 + 300 } },
  };
  assert.equal((await f.tick()).status, "sender_busy");
  f.ledger.days["2026-10-20"].attempts["19:00"] = { status: "retry", retry_at: baseTime / 1000 + 60 };
  assert.equal((await f.tick()).status, "sender_backoff");
  assert.equal(f.posts().length, 0);
});

test("stale sending can be reviewed by the Python worker, not blocked forever", async (t) => {
  const f = fixture(t);
  f.ledger.days["2026-10-20"] = {
    covered_through: "", attempts: { "18:30": { status: "sending", sending_at: baseTime / 1000 - 300 } },
  };
  assert.equal((await f.tick()).status, "awaiting_confirmation");
  assert.equal(f.posts().length, 1);
  f.ledger.days["2026-10-20"].attempts["18:30"] = { status: "uncertain" };
  f.advance(5 * 60_000);
  assert.equal((await f.tick()).status, "awaiting_confirmation");
  assert.equal(f.posts().length, 2);
});

test("coverage without acknowledgement is reported as corrupt instead of success", async (t) => {
  const f = fixture(t);
  f.ledger.days["2026-10-20"] = { covered_through: "19:00", attempts: {} };
  assert.equal((await f.tick()).status, "error");
  assert.equal(f.posts().length, 0);
});

test("deployment check dispatches preview only even outside the sending window", async (t) => {
  const f = fixture(t);
  f.advance(-12 * 60 * 60_000); // 07:00 Thai
  const response = await f.clock.fetch(new Request("https://clock/check", { method: "POST" }));
  assert.equal((await response.json()).status, "preview_dispatched");
  assert.deepEqual(JSON.parse(f.posts()[0].body), { ref: "main", inputs: { preview: true } });
  assert.equal((await f.ctx.storage.get("status")).last_dispatch, undefined);
});

test("scheduler retries a stuck queue with bounded dispatch rather than blocking all later slots", async (t) => {
  const f = fixture(t);
  f.runs = [{ id: 15, status: "queued", created_at: new Date(baseTime - 11 * 60_000).toISOString() }];
  const state = await f.tick();
  assert.equal(state.status, "awaiting_confirmation");
  assert.equal(state.stalled_run_id, 15);
  assert.equal(f.posts().length, 1);
  await f.tick();
  assert.equal(f.posts().length, 1);
});

test("a fresh active run blocks dispatch even when an older run is stalled", async (t) => {
  const f = fixture(t);
  f.runs = [
    { id: 15, status: "queued", created_at: new Date(baseTime - 11 * 60_000).toISOString() },
    { id: 16, status: "in_progress", run_started_at: new Date(baseTime - 60_000).toISOString() },
  ];
  const state = await f.tick();
  assert.equal(state.status, "workflow_pending");
  assert.equal(state.active_run_id, 16);
  assert.equal(f.posts().length, 0);
});

test("an active run without a valid timestamp fails visibly", async (t) => {
  const f = fixture(t);
  f.runs = [{ id: 15, status: "queued" }];
  const state = await f.tick();
  assert.equal(state.status, "error");
  assert.equal(f.posts().length, 0);
});

test("cooldown is preserved across half-hour boundaries", async (t) => {
  const f = fixture(t);
  f.advance(29 * 60_000);
  await f.tick();
  f.advance(60_000);
  assert.equal((await f.tick()).status, "awaiting_confirmation");
  assert.equal(f.posts().length, 1);
  f.advance(4 * 60_000);
  assert.equal((await f.tick()).last_dispatch.key, "2026-10-20/19:30");
  assert.equal(f.posts().length, 2);
});

test("holidays never contact GitHub or send", async (t) => {
  const f = fixture(t);
  f.advance(3 * 24 * 60 * 60_000); // 23 October bank holiday
  assert.equal((await f.tick()).status, "bank_closed");
  assert.equal(f.calls.length, 0);
});

test("public health cannot trigger delivery and private controls require authentication", async () => {
  let calls = 0;
  const binding = { getByName() { return { async fetch() { calls++; return Response.json({ status: "ok" }); } }; } };
  const config = { ...env, CLOCK: binding };
  assert.equal((await worker.fetch(new Request("https://worker/health"), config)).status, 200);
  assert.equal((await worker.fetch(new Request("https://worker/tick", { method: "POST" }), config)).status, 404);
  assert.equal((await worker.fetch(new Request("https://worker/check", { method: "POST" }), config)).status, 404);
  assert.equal((await worker.fetch(new Request("https://worker/status"), config)).status, 404);
  assert.equal(calls, 0);
  const response = await worker.fetch(new Request("https://worker/status", {
    headers: { Authorization: `Bearer ${env.CONTROL_TOKEN}` },
  }), config);
  assert.equal(response.status, 200);
  assert.equal(calls, 1);
});
