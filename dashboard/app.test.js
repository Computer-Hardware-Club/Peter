const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "app.js"), "utf8");

function element() {
  const children = new Map();
  return {
    classList: { toggle() {}, remove() {} }, dataset: {}, options: [], children: [],
    addEventListener() {}, append() {}, focus() {}, setAttribute() {}, replaceChildren() {},
    insertBefore() {}, showModal() { this.open = true; }, close() { this.open = false; },
    querySelector(key) {
      if (!children.has(key)) children.set(key, element());
      return children.get(key);
    },
    content: { firstElementChild: { cloneNode: element } },
  };
}

function setup() {
  const dom = element();
  const get = (id) => dom.querySelector(id);
  const team = { slot: 1, username: "demo-aaaaaaaa-team-1", ready: true, active: false, screenGeneration: null };
  const state = { event: { teams: [team] }, templates: [] };
  const requests = [];
  let now = 0;
  const context = vm.createContext({
    document: { getElementById: get, createElement: element },
    AbortSignal, URLSearchParams, performance: { now: () => now },
    ScreenMirror: class {
      apply() {}
      destroy() {}
      mount() {}
    },
    fetch(path) {
      return new Promise((resolve) => requests.push({
        path, reply: (data, status = 200) => resolve({ ok: status === 200, status, json: async () => data }),
      }));
    },
  });
  vm.runInContext(source, context);
  const app = vm.runInContext("({ model, openCredentials, renderState, refreshScreen, sendAction, signInScreen })", context);
  // Keep the initial page load pending while simulating the officer's active session.
  requests.shift();
  Object.assign(app.model, { mode: "dashboard", state, selected: 1, stateRequest: null });
  return { ...app, get, team, state, requests, advance(ms) { now += ms; } };
}

for (const loading of [false, true]) {
  test(`reset invalidates ${loading ? "in-flight" : "visible"} credentials even when the slot and login stay the same`, async () => {
    const { openCredentials, get, model, requests, renderState, state, team } = setup();
    const pending = openCredentials(1);
    requests.shift().reply({ team: team.username, generation: null, username: "1", password: "old password" });
    if (!loading) {
      await pending;
      assert.equal(get("team-password").textContent, "old password");
    }
    state.event.teams = [{ ...team, screenGeneration: "bbbbbbbbbbbb" }];
    renderState();
    await pending;
    assert.equal(model.credentials, null);
    assert.equal(get("team-password").textContent, "");
    assert.equal(get("credentials-content").hidden, true);
  });
}

test("a recording generation mismatch marks output stale until the roster catches up", async () => {
  const { refreshScreen, requests, get, team, model } = setup();
  team.active = true;
  const pending = refreshScreen(team);
  model.screens.get(team.username).mirror.hasFrame = true;
  requests.shift().reply({ team: team.username, generation: "bbbbbbbbbbbb" });
  await pending;
  assert.equal(get("team-terminal").querySelector(".terminal-status").textContent, "Stale");
});

test("idle screens poll less often, but activity and pending chunks resume polling immediately", async () => {
  const { refreshScreen, requests, advance, team } = setup();
  async function poll() {
    const pending = refreshScreen(team);
    assert.equal(requests.length, 1);
    requests.shift().reply({ team: team.username, generation: null, more: false });
    await pending;
  }
  await poll();
  advance(850);
  const idle = refreshScreen(team);
  assert.equal(requests.length, 0);
  await idle;
  advance(5000);
  await poll();
  team.active = true;
  await poll();
  team.active = false;
  const draining = refreshScreen(team);
  requests.shift().reply({ team: team.username, generation: null, more: true });
  await new Promise(setImmediate);
  requests.shift().reply({ team: team.username, generation: null, more: false });
  await draining;
});

test("a delayed action error cannot sign out a newer officer session", async () => {
  const { sendAction, signInScreen, requests, model } = setup();
  const pending = sendAction({ action: "add" });
  signInScreen();
  Object.assign(model, { mode: "dashboard", csrf: "new session", submitting: true });
  requests.shift().reply({}, 401);
  await pending;
  assert.equal(model.csrf, "new session");
  assert.equal(model.submitting, true);
});

test("credentials from a newer VM stay hidden while the roster is out of date", async () => {
  const { openCredentials, requests, team, model, get } = setup();
  const pending = openCredentials(1);
  requests.shift().reply({ team: team.username, generation: "bbbbbbbbbbbb", username: "1", password: "new password" });
  await pending;
  assert.equal(model.credentials, null);
  assert.equal(get("team-password").textContent, "");
});
