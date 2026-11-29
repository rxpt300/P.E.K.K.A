// Run: node --test tests/control_auth.test.cjs
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");
const key = "isolated-test-key-".repeat(4);

function authClient(window, loadNative) {
  const source = fs.readFileSync(path.join(__dirname, "../lib/controlAuth.js"), "utf8")
    .replace(/^export /gm, "")
    .replace('await import("@tauri-apps/api/core")', "await loadNative()");
  const context = { window, loadNative, module: { exports: {} } };
  vm.runInNewContext(`${source}\nmodule.exports = { getControlHeaders };`, context);
  return context.module.exports;
}

function speechClient(auth) {
  const source = fs.readFileSync(path.join(__dirname, "../lib/speechApi.js"), "utf8")
    .replace(/^import[\s\S]*?;\s*/gm, "").replace(/^export /gm, "");
  const requests = [];
  const context = {
    module: { exports: {} }, URL, process: { env: {} },
    window: { setTimeout, clearTimeout }, AbortController, FormData,
    getControlHeaders: auth,
    fetch: async (url, options) => {
      requests.push({ url, options });
      return { ok: true, json: async () => ({ enabled: true, ready: true, transcript: "test", permission: {}, tool_result: { ok: true } }) };
    },
  };
  vm.runInNewContext(`${source}\nmodule.exports = { getVoiceStatus, startVoiceListener, checkBackendHealth, runVoiceAgentBlob, transcribeAudioBlob, getSpeechApiBaseUrl };`, context);
  return { api: context.module.exports, requests, env: context.process.env };
}

test("desktop receives its key from the native command without prompting", async () => {
  let calls = 0;
  const client = authClient({ __TAURI_INTERNALS__: {}, prompt: () => { throw new Error("must not prompt"); } }, async () => ({
    invoke: async (name) => { assert.equal(name, "control_token"); calls++; return key; },
  }));
  const [first, second] = await Promise.all([client.getControlHeaders(), client.getControlHeaders()]);
  assert.equal(first.Authorization, `Bearer ${key}`);
  assert.equal(second.Authorization, first.Authorization);
  assert.equal(calls, 1);
});

test("browser development asks once and keeps the key only in memory", async () => {
  let prompts = 0;
  const client = authClient({ prompt: () => { prompts++; return key; } });
  await client.getControlHeaders();
  await client.getControlHeaders();
  assert.equal(prompts, 1);
});

test("cancelled or invalid pairing never sends a key or repeats a background prompt", async () => {
  for (const value of [null, "", "short", `${key} `, `${key}\n`]) {
    let prompts = 0;
    const client = authClient({ prompt: () => { prompts++; return value; } });
    await assert.rejects(client.getControlHeaders(), /Authentication required/);
    await assert.rejects(client.getControlHeaders(), /Authentication required/);
    assert.equal(prompts, 1);
  }
});

test("all speech API requests send authentication except public health", async () => {
  const { api, requests } = speechClient(async () => ({ Authorization: `Bearer ${key}` }));
  await api.getVoiceStatus();
  await api.startVoiceListener();
  await api.checkBackendHealth();
  await api.runVoiceAgentBlob(new Blob(["audio"], { type: "audio/webm" }));
  await api.transcribeAudioBlob(new Blob(["audio"], { type: "audio/webm" }));
  assert.equal(requests.length, 5);
  for (const request of requests) {
    assert.equal(request.options.headers?.Authorization, request.url.endsWith("/health") ? undefined : `Bearer ${key}`);
  }
});

test("a failed authentication setup cannot upload audio", async () => {
  const { api, requests } = speechClient(async () => { throw new Error("Authentication required"); });
  await assert.rejects(api.runVoiceAgentBlob(new Blob(["audio"])), /Authentication required/);
  assert.equal(requests.length, 0);
});

test("a configured remote URL cannot receive the control key", () => {
  const { api, env } = speechClient(async () => ({ Authorization: `Bearer ${key}` }));
  for (const url of ["https://example.com", "http://192.168.1.5:8000", "http://localhost:8000/other", "http://user:password@localhost:8000"]) {
    env.NEXT_PUBLIC_SPEECH_API_URL = url;
    assert.throws(() => api.getSpeechApiBaseUrl(), /loopback/);
  }
  env.NEXT_PUBLIC_SPEECH_API_URL = "http://127.0.0.1:8000/";
  assert.equal(api.getSpeechApiBaseUrl(), "http://127.0.0.1:8000");
});
