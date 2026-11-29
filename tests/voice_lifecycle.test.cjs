// Run: node --test tests/voice_lifecycle.test.cjs
// Isolated hook/resource tests; not a substitute for React/browser or Windows audio tests.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

const root = path.resolve(__dirname, "..");
const flush = async () => { for (let n = 0; n < 12; n++) await Promise.resolve(); };
const deferred = () => {
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
};

function clock() {
  let id = 0;
  const timeouts = new Map(), intervals = new Map();
  return {
    timeouts, intervals,
    setTimeout(fn, delay) { const key = ++id; timeouts.set(key, { fn, delay }); return key; },
    clearTimeout(key) { timeouts.delete(key); },
    setInterval(fn) { const key = ++id; intervals.set(key, fn); return key; },
    clearInterval(key) { intervals.delete(key); },
    fire(delay) {
      for (const [key, timer] of [...timeouts]) {
        if (timer.delay === delay) { timeouts.delete(key); timer.fn(); }
      }
    },
  };
}

function hookRuntime() {
  const slots = [];
  let cursor = 0, pending = [];
  const same = (a, b) => a && b && a.length === b.length && a.every((v, n) => Object.is(v, b[n]));
  return {
    useRef(value) { const n = cursor++; return slots[n] ||= { current: value }; },
    useState(value) {
      const n = cursor++;
      if (!(n in slots)) slots[n] = typeof value === "function" ? value() : value;
      return [slots[n], (next) => { slots[n] = typeof next === "function" ? next(slots[n]) : next; }];
    },
    useReducer(reducer, value) {
      const n = cursor++;
      if (!(n in slots)) slots[n] = value;
      return [slots[n], (action) => { slots[n] = reducer(slots[n], action); }];
    },
    useCallback(fn, deps) {
      const n = cursor++;
      if (!same(slots[n]?.deps, deps)) slots[n] = { deps, fn };
      return slots[n].fn;
    },
    useEffect(fn, deps) {
      const n = cursor++;
      if (!same(slots[n]?.deps, deps)) pending.push(() => {
        slots[n]?.cleanup?.();
        slots[n] = { deps, cleanup: fn() };
      });
    },
    render(fn) {
      cursor = 0;
      const result = fn();
      const effects = pending; pending = [];
      effects.forEach((effect) => effect());
      return result;
    },
    unmount() { slots.forEach((slot) => slot?.cleanup?.()); },
  };
}

function load(relative, names, globals = {}) {
  const source = fs.readFileSync(path.join(root, relative), "utf8")
    .replace(/^import[\s\S]*?;\s*/gm, "")
    .replace(/^export /gm, "");
  const context = { module: { exports: {} }, process, console, AbortController, Error, TypeError,
    Blob, FormData, URL, getControlHeaders: async () => ({ Authorization: "Bearer isolated-test-placeholder-not-a-real-key" }), ...globals };
  vm.runInNewContext(`${source}\nmodule.exports = { ${names.join(",")} };`, context, { filename: relative });
  return context.module.exports;
}

async function stateFixture(enabled = false, overrides = {}) {
  const hooks = hookRuntime(), timers = clock();
  const calls = { start: 0, stop: 0, record: 0, cleanup: 0, agent: 0 };
  const listener = { enabled, thread_alive: false, state: "listening", event: { id: 0, phase: "idle" } };
  const live = { active: false };
  const deps = {
    checkBackendHealth: async () => ({ ready: true, reachable: true }),
    getVoiceStatus: async () => ({ listener: { ...listener }, live: { ...live } }),
    startVoiceListener: async () => { calls.start++; listener.enabled = true; return listener; },
    stopVoiceListener: async () => { calls.stop++; listener.enabled = false; return listener; },
    runVoiceAgentBlob: async () => { calls.agent++; return { text: "hello", responseText: "Done" }; },
    useVoiceRecorder: () => ({ audioLevels: [],
      startRecording: async () => { calls.record++; return true; },
      stopRecording: async () => new Blob(["pcm"]),
      cleanupAudioResources: () => { calls.cleanup++; },
    }), ...overrides,
  };
  const { usePekkaState } = load("hooks/usePekkaState.js", ["usePekkaState"], {
    ...hooks, ...deps, window: timers,
  });
  let current;
  const render = () => (current = hooks.render(() => usePekkaState()));
  render(); await flush(); render();
  return { calls, timers, listener, live, render, get current() { return current; },
    async poll() { for (const fn of timers.intervals.values()) await fn(); render(); },
  };
}

for (const enabled of [false, true]) {
  test(`success resumes only a previously enabled listener (${enabled})`, async () => {
    const f = await stateFixture(enabled);
    await f.current.activate(); f.render();
    await f.current.stopAndTranscribe(); f.render();
    assert.equal(f.current.status, "SUCCESS");
    f.timers.fire(2400); await flush(); f.render();
    assert.equal(f.current.status, "SLEEPING");
    assert.equal(f.calls.start, enabled ? 1 : 0);
    assert.equal(f.calls.agent, 1);
  });
  test(`cancel does not opt into background listening (${enabled})`, async () => {
    const f = await stateFixture(enabled);
    f.current.cancel(); await flush();
    assert.equal(f.calls.start, 0);
    await f.current.activate(); f.render();
    f.current.cancel(); await flush(); f.render();
    assert.equal(f.current.status, "SLEEPING");
    assert.equal(f.calls.start, enabled ? 1 : 0);
    assert.equal(f.calls.agent, 0);
  });
}

test("cancel during listener stop waits for release before restoring", async () => {
  const stopped = deferred();
  const f = await stateFixture(true, { stopVoiceListener: () => stopped.promise });
  const activation = f.current.activate(); await flush(); f.render();
  f.current.cancel();
  assert.equal(f.calls.start, 0);
  f.listener.enabled = false;
  stopped.resolve({ enabled: false }); await activation; await flush(); f.render();
  assert.equal(f.calls.start, 1);
  assert.equal(f.calls.record, 0);
  assert.equal(f.current.status, "SLEEPING");
});

test("listener handoff errors are shown without recording or action retry", async () => {
  const f = await stateFixture(false, { stopVoiceListener: async () => { throw new Error("Listener timed out"); } });
  await f.current.activate(); f.render();
  assert.equal(f.current.status, "ERROR");
  assert.equal(f.current.errorMessage, "Listener timed out");
  assert.equal(f.calls.record, 0);
  assert.equal(f.calls.agent, 0);
});

test("listener preflight preserves authentication errors and never acquires the microphone", async () => {
  const f = await stateFixture(false, {
    getVoiceStatus: async (options) => {
      assert.equal(options?.strict, true);
      throw new Error("Backend authentication is not configured. Restart with run.bat.");
    },
  });
  await f.current.activate(); f.render();
  assert.equal(f.current.status, "ERROR");
  assert.match(f.current.errorMessage, /Backend authentication is not configured/);
  assert.equal(f.calls.record, 0);
  assert.equal(f.calls.stop, 0);
  assert.equal(f.calls.agent, 0);
});

test("listener silence and errors leave pill interaction available", async () => {
  const f = await stateFixture(true);
  await f.poll();
  f.listener.state = "listening_utterance";
  f.listener.event = { id: 1, phase: "listening" }; await f.poll();
  assert.equal(f.current.status, "LISTENING");
  f.listener.state = "listening";
  f.listener.event = { id: 2, phase: "idle" }; await f.poll();
  assert.equal(f.current.status, "SLEEPING");
  f.listener.event = { id: 3, phase: "error", error: "Unplugged" }; await f.poll();
  assert.equal(f.current.status, "ERROR");
  f.current.handlePillClick(); f.render();
  assert.equal(f.current.status, "SLEEPING");
  assert.equal(f.calls.start, 0);
});

test("stale listener events cannot replace a manual turn", async () => {
  const f = await stateFixture(false);
  await f.poll();
  await f.current.activate(); f.render();
  f.listener.event = { id: 1, phase: "processing", transcript: "old command" }; await f.poll();
  assert.equal(f.current.status, "LISTENING");
  await f.current.stopAndTranscribe(); f.render();
  assert.equal(f.current.status, "SUCCESS");
  assert.equal(f.calls.agent, 1);
});

function recorderFixture(getUserMedia) {
  const hooks = hookRuntime(), timers = clock();
  let recorders = 0;
  const instances = [];
  class Recorder {
    constructor() { recorders++; instances.push(this); this.state = "inactive"; }
    start() { this.state = "recording"; }
    stop() { this.state = "inactive"; }
  }
  const api = load("hooks/useVoiceRecorder.js", ["useVoiceRecorder", "requestMicWithTimeout"], {
    ...hooks, window: timers, navigator: { mediaDevices: { getUserMedia } }, MediaRecorder: Recorder,
  });
  const current = hooks.render(() => api.useVoiceRecorder());
  return { ...api, current, hooks, timers, instances, get recorders() { return recorders; } };
}

const streamFixture = () => {
  let stopped = 0;
  return { stream: { getTracks: () => [{ stop: () => stopped++ }] }, get stopped() { return stopped; } };
};

test("timed-out microphone request disposes a late permission grant", async () => {
  const granted = deferred(), stream = streamFixture();
  const f = recorderFixture(() => granted.promise);
  const requested = f.requestMicWithTimeout();
  f.timers.fire(10000);
  await assert.rejects(requested, /Microphone request timed out/);
  granted.resolve(stream.stream); await flush();
  assert.equal(stream.stopped, 1);
  assert.equal(f.timers.timeouts.size, 0);
});

for (const unmount of [false, true]) {
  test(`cancelled/unmounted acquisition never starts recording (${unmount})`, async () => {
    const granted = deferred(), stream = streamFixture();
    const f = recorderFixture(() => granted.promise);
    const recording = f.current.startRecording();
    if (unmount) f.hooks.unmount(); else f.current.cleanupAudioResources();
    granted.resolve(stream.stream);
    assert.equal(await recording, false);
    assert.equal(stream.stopped, 1);
    assert.equal(f.recorders, 0);
  });
}

test("old acquisition cannot tear down a newer recording", async () => {
  const old = deferred(), oldStream = streamFixture(), newStream = streamFixture();
  let calls = 0;
  const f = recorderFixture(() => ++calls === 1 ? old.promise : Promise.resolve(newStream.stream));
  const oldStart = f.current.startRecording();
  f.current.cleanupAudioResources();
  assert.equal(await f.current.startRecording(), true);
  old.resolve(oldStream.stream);
  assert.equal(await oldStart, false);
  assert.equal(f.recorders, 1);
  assert.equal(oldStream.stopped, 1);
  assert.equal(newStream.stopped, 0);
  f.current.cleanupAudioResources();
});

test("late recorder completion cannot stop or contaminate a newer recording", async () => {
  const first = streamFixture(), second = streamFixture();
  let calls = 0;
  const f = recorderFixture(async () => ++calls === 1 ? first.stream : second.stream);
  await f.current.startRecording();
  const oldRecorder = f.instances[0];
  const stopped = f.current.stopRecording();
  f.current.cleanupAudioResources();
  await f.current.startRecording();
  oldRecorder.ondataavailable({ data: new Blob(["stale audio"]) });
  oldRecorder.onstop();
  assert.equal(await stopped, null);
  assert.equal(second.stopped, 0);
  const finished = f.current.stopRecording();
  f.instances[1].onstop();
  assert.equal(await finished, null); // Old audio never entered the new blob.
});

test("listener HTTP timeout is bounded, displayed, and never retried", async () => {
  const timers = clock(); let requests = 0;
  const api = load("lib/speechApi.js", ["startVoiceListener"], { window: timers,
    fetch: (_, { signal }) => {
      requests++;
      return new Promise((_, reject) => signal.addEventListener("abort", () => {
        const error = new Error("aborted"); error.name = "AbortError"; reject(error);
      }));
    },
  });
  const pending = api.startVoiceListener(); await flush(); timers.fire(2500);
  await assert.rejects(pending, /Microphone listener request timed out or was cancelled/);
  assert.equal(requests, 1);
  assert.equal(timers.timeouts.size, 0);
});

test("listener HTTP details and incomplete handoffs surface as errors", async () => {
  for (const [ok, payload, expected] of [
    [false, { detail: "Audio input unavailable" }, /Audio input unavailable/],
    [true, { enabled: false, thread_alive: true }, /still stopping/],
  ]) {
    const timers = clock();
    const api = load("lib/speechApi.js", ["stopVoiceListener"], { window: timers,
      fetch: async () => ({ ok, json: async () => payload }),
    });
    await assert.rejects(api.stopVoiceListener(), expected);
    assert.equal(timers.timeouts.size, 0);
  }
});

test("Live listening stays active instead of being normalized to local idle", async () => {
  const f = await stateFixture(false);
  await f.poll();
  f.live.active = true;
  f.listener.state = "idle";
  f.listener.event = { id: 1, phase: "listening", transcript: "Live listening" };
  await f.poll();
  assert.equal(f.current.status, "LISTENING");
  assert.equal(f.current.transcript, "Live listening");
  f.current.handlePillClick(); await flush();
  assert.equal(f.calls.record, 0);
  assert.equal(f.calls.stop, 0);
});

test("manual acquisition refuses a Live microphone owner", async () => {
  const f = await stateFixture(false);
  f.live.active = true;
  await f.current.activate(); f.render();
  assert.equal(f.current.status, "ERROR");
  assert.match(f.current.errorMessage, /Gemini Live owns the microphone/);
  assert.equal(f.calls.record, 0);
  assert.equal(f.calls.stop, 0);
});

test("manual acquisition rechecks Live and released thread after local stop", async () => {
  for (const owner of ["live", "thread", "unknown"]) {
    const f = await stateFixture(false, { stopVoiceListener: async () => {
      if (owner === "live") f.live.active = true;
      if (owner === "thread") f.listener.thread_alive = true;
      if (owner === "unknown") delete f.listener.thread_alive;
    } });
    await f.current.activate(); f.render();
    assert.equal(f.current.status, "ERROR");
    assert.match(f.current.errorMessage, /ownership is not released/);
    assert.equal(f.calls.record, 0);
  }
});

test("incomplete stop preserves opt-in until polling verifies microphone release", async () => {
  const f = await stateFixture(true, { stopVoiceListener: async () => {
    f.listener.enabled = false;
    f.listener.thread_alive = true;
    const error = new Error("still stopping");
    error.listenerState = { ...f.listener };
    throw error;
  } });
  await f.current.activate(); f.render();
  assert.equal(f.current.status, "ERROR");
  assert.equal(f.calls.record, 0);
  f.current.cancel(); await flush(); f.render();
  await f.poll(); await flush();
  assert.equal(f.calls.start, 0);
  f.listener.thread_alive = false;
  await f.poll(); await flush();
  assert.equal(f.calls.start, 1);
  assert.equal(f.calls.record, 0);
});

test("a subsequent manual turn cannot overwrite an incomplete-stop opt-in", async () => {
  let attempts = 0;
  const f = await stateFixture(true, { stopVoiceListener: async () => {
    f.listener.enabled = false;
    if (++attempts === 1) {
      f.listener.thread_alive = true;
      throw new Error("still stopping");
    }
    f.listener.thread_alive = false;
  } });
  await f.current.activate(); f.render();
  f.current.cancel(); await flush(); f.render();
  assert.equal(f.calls.start, 0);
  // Reconcile and acquire directly rather than waiting for the next status poll.
  await f.current.activate(); f.render();
  assert.equal(f.current.status, "LISTENING");
  f.current.cancel(); await flush(); f.render();
  assert.equal(f.calls.start, 1);
  assert.equal(f.calls.record, 1);
});

test("restoration waits while Live owns the microphone", async () => {
  const f = await stateFixture(true);
  await f.current.activate(); f.render();
  f.live.active = true;
  f.current.cancel(); await flush(); f.render();
  await f.poll(); await flush();
  assert.equal(f.calls.start, 0);
  f.live.active = false;
  await f.poll(); await flush();
  assert.equal(f.calls.start, 1);
});

const semanticCases = [
  ["tool failure", { tool_result: { ok: false }, response_text: "Target not found." }, false],
  ["blocked", { permission: { blocked: true }, response_text: "That action is blocked." }, false],
  ["partial", { tool_result: { ok: false, result: { steps: [{ success: true }] } }, response_text: "Stopped after the first step." }, false],
  ["pending", { permission: { needs_approval: true }, tool_result: { ok: false, needs_approval: true }, response_text: "Say yes to confirm." }, true],
];

for (const [name, payload, success] of semanticCases) {
  test(`HTTP 200 ${name} maps to the correct manual state without replay`, async () => {
    const timers = clock(); let requests = 0;
    const api = load("lib/speechApi.js", ["runVoiceAgentBlob"], { window: timers,
      fetch: async () => { requests++; return { ok: true, json: async () => payload }; },
    });
    const f = await stateFixture(false, { runVoiceAgentBlob: api.runVoiceAgentBlob });
    await f.current.activate(); f.render();
    await f.current.stopAndTranscribe(); f.render();
    assert.equal(f.current.status, success ? "SUCCESS" : "ERROR");
    assert.equal(success ? f.current.transcript : f.current.errorMessage, payload.response_text);
    assert.equal(f.current.hasRetryBlob, false);
    await f.current.retry();
    assert.equal(requests, 1);
    if (!success) {
      f.current.handlePillClick(); f.render();
      assert.equal(f.current.status, "SLEEPING");
      assert.equal(requests, 1);
    }
  });
}

test("ambiguous transport failure cannot replay a possibly executed action", async () => {
  let requests = 0;
  const f = await stateFixture(false, { runVoiceAgentBlob: async () => {
    requests++; throw new Error("Response lost after execution may have begun");
  } });
  await f.current.activate(); f.render();
  await f.current.stopAndTranscribe(); f.render();
  assert.equal(f.current.status, "ERROR");
  assert.equal(f.current.hasRetryBlob, false);
  await f.current.retry();
  assert.equal(requests, 1);
});
