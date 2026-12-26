import assert from "node:assert/strict";
import { test } from "node:test";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";

test("real worker cleans markers on resident revocation, release and disconnect", async () => {
  const event = () => {
    const listeners = new Set();
    return { addListener(fn) { listeners.add(fn); }, removeListener(fn) { listeners.delete(fn); },
      emit(...args) { for (const fn of listeners) fn(...args); } };
  };
  const native = { onMessage: event(), onDisconnect: event(), postMessage(message) { replies.push(message); } };
  const replies = [];
  const tabs = new Map();
  const groups = new Map();
  const attached = new Set();
  const markers = new Map();
  const commands = [];
  const storage = {};
  let next = 1;
  let releaseHeld;
  let heldStarted = false;
  let holdQuads = false;
  let releaseQuads;
  let presses = 0;
  let failDetach = false;
  let holdLookup = false;
  let releaseLookup;
  let holdAttach = false;
  let releaseAttach;
  let failAttach = false;
  let failPageEnable = false;
  let holdPageEnable = false;
  let releasePageEnable;
  let declineDialog = false;
  let failFocusEmulation = false;
  let failFocusReset = false;
  let focusReflowTab = null;
  let focusTargetX = 0;
  let focusTargetClicks = 0;
  let handledDialogs = 0;
  let dialogDuringDetach = null;
  let reportAbsent = false;
  const detachAttempts = new Map();
  let delayAttachEffect = false;
  let rejectAbsentDetaches = false;
  const heldAttachments = new Map();
  let holdMarkerRelease = false;
  let holdDialogHandling = false;
  let releaseDialogHandling;
  let releaseMarker;
  const inserted = [];
  const originalInterval = globalThis.setInterval;
  const originalClearInterval = globalThis.clearInterval;
  const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const intervals = new Map();
  let nextInterval = 1;
  globalThis.setInterval = (fn) => { intervals.set(nextInterval, fn); return nextInterval++; };
  globalThis.clearInterval = (interval) => { intervals.delete(interval); };
  Object.defineProperty(globalThis, "navigator", { value: { userAgent: "fixture" }, configurable: true });
  globalThis.chrome = {
    action: { setBadgeText() {}, setBadgeBackgroundColor() {}, setTitle() {} },
    runtime: { id: "fixture-extension", getManifest: () => ({ version: "fixture" }), connectNative: () => native,
      onStartup: event(), onInstalled: event(), onConnect: event() },
    alarms: { create() {}, onAlarm: event() },
    storage: { local: { async get() { return storage; },
      async set(value) { Object.assign(storage, structuredClone(value)); },
      async remove(key) { delete storage[key]; } } },
    windows: { async getAll() { return [{ id: 1, incognito: false }]; } },
    tabs: {
      onCreated: event(), onUpdated: event(), onRemoved: event(),
      async query() { return [...tabs.values()]; },
      async get(id) { if (holdLookup) return new Promise(resolve => { releaseLookup = () => resolve(tabs.get(id)); }); return tabs.get(id); },
      async create({ url, active = true }) { const tab = { id: next++, url, active, windowId: 1, groupId: -1, status: "complete" };
        tabs.set(tab.id, tab); return tab; },
      async update(id, changes) { Object.assign(tabs.get(id), changes); return tabs.get(id); },
      async group({ groupId, tabIds }) {
        const id = groupId ?? next++;
        if (!groups.has(id)) groups.set(id, { id });
        for (const tabId of tabIds) tabs.get(tabId).groupId = id;
        return id;
      },
      async ungroup(ids) { for (const id of ids) tabs.get(id).groupId = -1; },
    },
    tabGroups: { async get(id) { return groups.get(id); }, async update(id, value) { Object.assign(groups.get(id), value); } },
    debugger: {
      onEvent: event(), onDetach: event(),
      async attach({ tabId }) {
        if (failAttach) throw new Error("Fixture attach refusal");
        assert.ok(!attached.has(tabId));
        const delayed = delayAttachEffect;
        if (!delayed) attached.add(tabId);
        if (holdAttach) await new Promise(resolve => {
          releaseAttach = () => { if (delayed) attached.add(tabId); heldAttachments.delete(tabId); resolve(); };
          heldAttachments.set(tabId, releaseAttach);
        });
        else if (delayed) attached.add(tabId);
      },
      async detach({ tabId }) {
        detachAttempts.set(tabId, (detachAttempts.get(tabId) || 0) + 1);
        if (dialogDuringDetach === tabId) {
          dialogDuringDetach = null;
          chrome.debugger.onEvent.emit({ tabId }, "Page.javascriptDialogOpening", { type:"beforeunload" });
        }
        if (reportAbsent || (rejectAbsentDetaches && !attached.has(tabId))) {
          attached.delete(tabId); throw new Error("Debugger is not attached to the tab with id: " + tabId);
        }
        if (failDetach) throw new Error("Fixture unconfirmed detach");
        attached.delete(tabId); chrome.debugger.onDetach.emit({ tabId });
      },
      async sendCommand({ tabId }, method, params) {
        commands.push({tabId, method, params});
        assert.ok(attached.has(tabId));
        if (method === "Emulation.setFocusEmulationEnabled" && failFocusEmulation) throw new Error("Fixture focus emulation refusal");
        if (method === "Emulation.setFocusEmulationEnabled" && params.enabled === false && failFocusReset) throw new Error("Fixture focus reset refusal");
        if (method === "Emulation.setFocusEmulationEnabled" && params.enabled === true && tabId === focusReflowTab)
          focusTargetX = 100; // The page moves its button when it becomes focused/visible.
        if (method === "Page.enable" && failPageEnable) throw new Error("Fixture Page refusal");
        if (method === "Page.enable" && holdPageEnable) return new Promise(resolve => { releasePageEnable = resolve; });
        if (method === "Page.handleJavaScriptDialog" && holdDialogHandling)
          return new Promise(resolve => { releaseDialogHandling = () => resolve({}); });
        if (method === "Page.handleJavaScriptDialog") {
          handledDialogs++;
          if (declineDialog) throw new Error("No dialog is showing");
          if (releasePageEnable) releasePageEnable({});
        }
        if (method === "Accessibility.getFullAXTree") return { nodes: [
          { backendDOMNodeId: 7, role: { value: "button" }, name: { value: "Fixture" } },
        ] };
        if (method === "DOM.getContentQuads") {
          const x = tabId === focusReflowTab ? focusTargetX : 0;
          const result = { quads: [[x, 0, x + 20, 0, x + 20, 20, x, 20]] };
          if (holdQuads) return new Promise((resolve) => { releaseQuads = () => resolve(result); });
          return result;
        }
        if (method === "Input.dispatchMouseEvent" && params.type === "mousePressed") presses++;
        if (method === "Input.dispatchMouseEvent" && params.type === "mousePressed" && tabId === focusReflowTab &&
            params.x >= focusTargetX && params.x <= focusTargetX + 20 && params.y >= 0 && params.y <= 20)
          focusTargetClicks++;
        if (method === "Input.insertText") inserted.push(params.text);
        if (method === "Runtime.fixturePending") {
          heldStarted = true;
          return new Promise((resolve) => { releaseHeld = resolve; });
        }
        if (method === "Page.getFrameTree") return { frameTree: { frame: { id: String(tabId) } } };
        if (method === "Page.createIsolatedWorld") return { executionContextId: tabId };
        if (method === "Runtime.callFunctionOn") {
          if (holdMarkerRelease && params.arguments[0].value === null) return new Promise(resolve => {
            releaseMarker = () => { markers.set(tabId, false); resolve({ result: { value: { visible: false } } }); };
          });
          markers.set(tabId, params.arguments[0].value !== null);
          return { result: { value: { visible: markers.get(tabId) } } };
        }
        return {};
      },
    },
  };
  const tick = () => new Promise((resolve) => setImmediate(resolve));
  async function wait(fn) {
    for (let i = 0; i < 500; i++) { const value = fn(); if (value) return value; await new Promise(resolve => setTimeout(resolve, 10)); }
    throw new Error("Worker did not settle");
  }
  let id = 0;
  async function request(operation, params = {}) {
    const current = ++id;
    native.onMessage.emit({ type: "request", id: current, operation, params });
    return wait(() => replies.find((reply) => reply.type === "response" && reply.id === current));
  }
  try {
    await import("../../providers/chrome-extension/service_worker.js");
    await wait(() => replies.some((message) => message.type === "hello"));
    native.onMessage.emit({ type: "grant", browser: true, devtools: false, grantGeneration: "first" });
    const created = await request("browser.navigate", { newTab: true, url: "about:blank" });
    assert.equal(created.ok, true);
    const tab = created.data.tab.tabId;
    assert.equal(tabs.get(tab).active, false, "ordinary new tabs must not replace the user's selected tab");
    assert.equal(markers.get(tab), true);
    const identity = (await request("browser.tabs")).data.providerInfo;
    const workerSource = await readFile(new URL("../../providers/chrome-extension/service_worker.js", import.meta.url), "utf8");
    const operationsStart = workerSource.indexOf("function createOperations(context) {");
    assert.ok(operationsStart >= 0, "operations function must be present");
    const operationsEnding = /\r?\nreturn \{ perform, prepare \};\r?\n\}/.exec(workerSource.slice(operationsStart));
    assert.ok(operationsEnding, "operations function ending must be present");
    const operationsEnd = operationsStart + operationsEnding.index + operationsEnding[0].length;
    assert.deepEqual(identity, {schema:"machine-control-browser-provider/v0", extensionId:"fixture-extension",
      extensionVersion:"fixture", protocolVersion:1,
      operationsSha256:createHash("sha256").update(workerSource.slice(operationsStart, operationsEnd)).digest("hex")});
    // The side panel receives read-only state from its own extension only.
    const panelPort = (id) => {
      const states = [];
      return { states, name: "panel", sender: { id }, onDisconnect: event(), onMessage: event(),
        postMessage(message) { states.push(message); } };
    };
    const panel = panelPort("fixture-extension");
    const foreign = panelPort("other-extension");
    chrome.runtime.onConnect.emit(panel);
    chrome.runtime.onConnect.emit(foreign);
    assert.equal(foreign.states.length, 0);
    assert.equal(panel.states.at(-1).connected, true);
    assert.equal(panel.states.at(-1).granted, true);
    assert.deepEqual(panel.states.at(-1).controlledTabs, [tab]);
    await request("browser.type", { tabId: tab, text: "private words" });
    await new Promise((resolve) => setTimeout(resolve, 80));
    const [typed] = panel.states.at(-1).activity;
    assert.equal(typed.operation, "browser.type");
    assert.equal(typed.detail, "13 characters");
    assert.equal(JSON.stringify(panel.states).includes("private words"), false);
    assert.deepEqual((await request("browser.tabs")).data.providerInfo, identity,
      "live implementation identity is independent of request text and browser state");
    native.onMessage.emit({ type: "session.open", id: "browser-only", tabId: tab });
    await wait(() => replies.find((reply) => reply.type === "session.failed" && reply.id === "browser-only"));
    const oldReference = (await request("browser.snapshot", { tabId: tab })).data.elements[0].reference;
    // Same scopes with a new resident grant must clear prior control state.
    native.onMessage.emit({ type: "grant", browser: true, devtools: true, grantGeneration: "second" });
    await request("browser.tabs");
    assert.equal(markers.get(tab), false);
    assert.equal(tabs.get(tab).groupId, -1);
    assert.equal((await request("browser.click", { reference: oldReference })).errorCode, "stale_reference");
    const freshReference = (await request("browser.snapshot", { tabId: tab })).data.elements[0].reference;
    assert.equal((await request("browser.click", { reference: oldReference })).errorCode, "stale_reference");
    assert.equal((await request("browser.click", { reference: freshReference })).ok, true);
    assert.equal(presses, 1);
    assert.ok(commands.some(command => command.method === "Emulation.setFocusEmulationEnabled" && command.params.enabled === true));
    failFocusEmulation = true;
    assert.equal((await request("browser.click", {reference:freshReference})).errorCode, "background_input_unavailable");
    assert.equal(presses, 1, "unavailable background input must refuse instead of activating Chrome");
    failFocusEmulation = false;
    const beforeForeground = commands.filter(command => command.method === "Page.bringToFront").length;
    assert.equal((await request("browser.cdp", {tabId:tab, method:"Page.bringToFront"})).errorCode, "foreground_required");
    assert.equal(commands.filter(command => command.method === "Page.bringToFront").length, beforeForeground);
    assert.equal((await request("browser.cdp", {tabId:tab, method:"Page.bringToFront", allowForeground:true})).ok, true);
    assert.equal((await request("browser.cdp", {tabId:tab, method:"Page.bringToFront"})).errorCode, "foreground_required",
      "one-shot foreground opt-in must not leak to the next request");
    // Revoke while geometry is pending. Neither the in-flight click nor a
    // request queued under its old grant may resume with fresh authority.
    holdQuads = true;
    const pendingClick = request("browser.click", { reference: freshReference });
    await wait(() => releaseQuads);
    const queuedType = request("browser.type", { tabId: tab, text: "old grant" });
    native.onMessage.emit({ type: "grant", browser: true, devtools: true, grantGeneration: "third" });
    releaseQuads();
    assert.equal((await pendingClick).errorCode, "approval_required");
    assert.equal((await queuedType).errorCode, "approval_required");
    assert.ok(commands.some(command => command.method === "Emulation.setFocusEmulationEnabled" && command.params.enabled === false),
      "grant cleanup explicitly resets virtual focus before detaching");
    assert.equal(presses, 1, "revoked click must not press after its geometry reply");
    assert.equal(inserted.includes("old grant"), false, "queued old-grant text must not be inserted");
    holdQuads = false;
    assert.equal((await request("browser.capture", { tabId: tab })).ok, true);
    // A hung ordinary command occupies only its tab. Recovery and another tab
    // must progress, and a dialog must cancel old queued input before delivery.
    const hung = request("browser.cdp", { tabId:tab, method:"Runtime.fixturePending" });
    await wait(() => heldStarted);
    const secondTab = (await request("browser.navigate", { newTab:true, url:"about:blank" })).data.tab.tabId;
    assert.equal((await request("browser.type", { tabId:secondTab, text:"other tab" })).ok, true);
    assert.equal((await request("browser.tabs")).data.tabs.length, 2);
    const staleText = request("browser.type", { tabId:tab, text:"abandoned dialog text" });
    await tick(); await tick();
    chrome.debugger.onEvent.emit({ tabId:tab }, "Page.javascriptDialogOpening", { type:"beforeunload" });
    const interrupted = await hung;
    assert.equal(interrupted.errorCode, "dialog_open");
    assert.equal(interrupted.delivery, "unknown");
    assert.equal((await staleText).delivery, "refused");
    const dialog = (await request("browser.dialog", { tabId:tab })).data.dialog;
    assert.equal(dialog.type, "beforeunload");
    assert.equal((await request("browser.tabs")).data.tabs.find(item => item.tabId === tab).observedDialog.id, dialog.id);
    assert.equal((await request("browser.release")).errorCode, "dialog_open",
      "release must not abandon a dialog that Chrome will not give to a new session");
    assert.equal((await request("browser.dialog", { tabId:tab })).data.dialog.id, dialog.id);
    assert.equal((await request("browser.type", { tabId:secondTab, text:"dialog recovery remains independent" })).ok, true);
    holdLookup = true;
    const cancelledRecovery = request("browser.dialog", { tabId:tab, action:"dismiss", dialogId:dialog.id });
    const cancelledId = id;
    await wait(() => releaseLookup);
    native.onMessage.emit({ type:"cancel", id:cancelledId });
    holdLookup = false;
    releaseLookup();
    assert.equal((await cancelledRecovery).delivery, "refused");
    assert.equal((await request("browser.dialog", { tabId:tab })).data.dialog.id, dialog.id);
    assert.equal((await request("browser.dialog", { tabId:tab, action:"dismiss", dialogId:"old" })).errorCode, "stale_dialog");
    assert.equal((await request("browser.dialog", { tabId:tab, action:"dismiss", dialogId:dialog.id })).ok, true);
    releaseHeld({});
    await tick(); await tick();
    assert.equal(inserted.includes("abandoned dialog text"), false);
    heldStarted = false;
    native.onMessage.emit({ type: "session.open", id: "raw", tabId: tab });
    await wait(() => replies.find((reply) => reply.type === "session.opened" && reply.id === "raw"));
    native.onMessage.emit({ type:"session.command", id:"raw", cmdId:46, method:"Page.disable" });
    await wait(() => replies.find((reply) => reply.type === "session.result" && reply.cmdId === 46 && reply.error));
    native.onMessage.emit({ type: "session.command", id: "raw", cmdId: 42, method: "Runtime.enable", params: {} });
    await wait(() => replies.find((reply) => reply.type === "session.result" && reply.cmdId === 42 && reply.result));
    chrome.debugger.onEvent.emit({ tabId: tab }, "Runtime.consoleAPICalled", { type: "log" });
    assert.ok(replies.find((reply) => reply.type === "session.event" && reply.id === "raw" && reply.method === "Runtime.consoleAPICalled"));
    native.onMessage.emit({ type: "session.command", id: "raw", cmdId: 44, method: "Runtime.fixturePending" });
    await wait(() => heldStarted);
    native.onMessage.emit({ type: "session.command", id: "raw", cmdId: 45, method: "Runtime.enable" });
    await wait(() => replies.find((reply) => reply.type === "session.result" && reply.cmdId === 45));
    native.onMessage.emit({ type: "session.close", id: "raw" });
    await wait(() => replies.find((reply) => reply.type === "session.closed" && reply.id === "raw"));
    releaseHeld({ privateLateResult: true });
    await tick(); await tick();
    assert.equal(replies.some((reply) => reply.type === "session.result" && reply.cmdId === 44), false);
    assert.equal((await request("browser.capture", { tabId: tab })).ok, true);
    assert.equal(markers.get(tab), true);
    assert.equal(tabs.get(tab).groupId, -1);
    native.onMessage.emit({ type: "grant", browser: false, devtools: false });
    native.onMessage.emit({ type: "session.command", id: "raw", cmdId: 43, method: "Runtime.enable" });
    await wait(() => replies.find((reply) => reply.type === "session.result" && reply.cmdId === 43 && reply.error));
    await wait(() => markers.get(tab) === false && !attached.has(tab));
    assert.equal(tabs.get(tab).groupId, -1);
    // A following grant/request must wait for the preceding cleanup.
    native.onMessage.emit({ type: "grant", browser: true, devtools: true });
    assert.equal((await request("browser.capture", { tabId: tab })).ok, true);
    assert.equal(markers.get(tab), true);
    assert.equal((await request("browser.release")).ok, true);
    assert.equal(markers.get(tab), false);
    assert.equal((await request("browser.capture", { tabId: tab })).ok, true);
    assert.equal(markers.get(tab), true);
    // Linux-style false/true grant publication and an explicit release share
    // one ordered cleanup barrier. New work cannot race an older detach.
    native.onMessage.emit({ type:"grant", browser:false, devtools:false, grantGeneration:"paired" });
    native.onMessage.emit({ type:"grant", browser:true, devtools:true, grantGeneration:"paired" });
    assert.equal((await request("browser.capture", { tabId:tab })).ok, true);
    chrome.debugger.onEvent.emit({ tabId:tab }, "Page.javascriptDialogOpening", { type:"alert", message:"Fixture alert" });
    assert.equal((await request("browser.dialog", { tabId:tab })).data.dialog.message, "Fixture alert");
    await chrome.debugger.detach({ tabId:tab });
    assert.equal((await request("browser.dialog", { tabId:tab })).data.dialog, null);
    assert.equal((await request("browser.capture", { tabId:tab })).ok, true);
    failDetach = true;
    const incompleteRelease = await request("browser.release");
    assert.equal(incompleteRelease.ok, true);
    assert.ok(incompleteRelease.health.blockedTabs > 0);
    assert.equal(incompleteRelease.data.released, false);
    assert.equal((await request("browser.capture", { tabId:tab })).errorCode, "browser_recovery_pending");
    failDetach = false;
    assert.equal((await request("browser.release")).ok, true);
    assert.equal((await request("browser.capture", { tabId:tab })).ok, true);
    const streamOnlyTab = await chrome.tabs.create({ url:"about:blank" });
    native.onMessage.emit({ type:"session.open", id:"modal-stream", tabId:streamOnlyTab.id });
    await wait(() => replies.find(reply => reply.type === "session.opened" && reply.id === "modal-stream"));
    chrome.debugger.onEvent.emit({ tabId:streamOnlyTab.id }, "Page.javascriptDialogOpening", { type:"alert" });
    const streamDialog = (await request("browser.tabs")).data.tabs.find(item => item.tabId === streamOnlyTab.id).observedDialog;
    native.onMessage.emit({ type:"session.close", id:"modal-stream" });
    await wait(() => replies.find(reply => reply.type === "session.closed" && reply.id === "modal-stream"));
    await new Promise(resolve => setTimeout(resolve, 50));
    assert.equal(attached.has(streamOnlyTab.id), true, "stream close must retain an observed dialog for explicit handling");
    assert.equal(detachAttempts.has(streamOnlyTab.id), false);
    assert.equal((await request("browser.dialog", { tabId:streamOnlyTab.id, action:"dismiss", dialogId:streamDialog.id })).ok, true);
    assert.equal((await request("browser.release")).ok, true);
    const uncertainTab = await chrome.tabs.create({ url:"about:blank" });
    native.onMessage.emit({ type:"session.open", id:"uncertain-stream", tabId:uncertainTab.id });
    await wait(() => replies.find(reply => reply.type === "session.opened" && reply.id === "uncertain-stream"));
    failDetach = true; dialogDuringDetach = uncertainTab.id;
    native.onMessage.emit({ type:"session.close", id:"uncertain-stream" });
    await wait(() => detachAttempts.has(uncertainTab.id)); await tick();
    assert.equal((await request("browser.dialog", { tabId:uncertainTab.id })).errorCode, "browser_recovery_pending");
    failDetach = false;
    const abandoned = await request("browser.release");
    assert.equal(abandoned.ok, true);
    assert.equal(abandoned.data.released, true);
    assert.deepEqual(abandoned.data.abandonedDialogs, [uncertainTab.id]);
    assert.equal(attached.has(uncertainTab.id), false, "uncertain detach and a dialog must not form a release cycle");
    const absentTab = await chrome.tabs.create({ url:"about:blank" });
    assert.equal((await request("browser.capture", { tabId:absentTab.id })).ok, true);
    reportAbsent = true;
    assert.equal((await request("browser.release")).data.released, true);
    reportAbsent = false;
    assert.equal((await request("browser.capture", { tabId:absentTab.id })).ok, true, "definite debugger absence completes recovery even without an event");
    const refusedTab = await chrome.tabs.create({ url:"about:blank" });
    failAttach = true;
    assert.equal((await request("browser.capture", { tabId:refusedTab.id })).errorCode, "debugger_attach_failed");
    failAttach = false;
    failPageEnable = true;
    assert.equal((await request("browser.capture", { tabId:refusedTab.id })).errorCode, "browser_observer_unavailable");
    failPageEnable = false;
    assert.equal((await request("browser.type", { tabId:refusedTab.id, text:"unobserved" })).ok, false);
    assert.equal(inserted.includes("unobserved"), false);
    assert.equal((await request("browser.release")).ok, true);
    assert.equal((await request("browser.capture", { tabId:refusedTab.id })).ok, true);
    const modalTab = await chrome.tabs.create({ url:"about:blank" });
    holdPageEnable = true;
    const unobserved = await request("browser.dialog", { tabId:modalTab.id });
    assert.equal(unobserved.ok, true);
    assert.equal(unobserved.data.observerState, "pending");
    assert.equal(unobserved.data.state, "not_observed");
    assert.ok(unobserved.health.blockedTabs > 0, "pending event readiness must appear in sanitized route health");
    assert.equal((await request("browser.type", { tabId:modalTab.id, text:"blocked modal" })).errorCode, "browser_observer_unavailable");
    assert.equal(inserted.includes("blocked modal"), false);
    holdPageEnable = false;
    assert.equal((await request("browser.cdp", { tabId:modalTab.id, method:"Page.handleJavaScriptDialog", params:{accept:false} })).ok, true,
      "explicit modal recovery must not wait for the Page.enable command it unblocks");
    assert.equal((await request("browser.capture", { tabId:modalTab.id })).ok, true);
    const inaccessibleModal = await chrome.tabs.create({ url:"about:blank" });
    holdPageEnable = true;
    const beforeHandling = handledDialogs;
    assert.equal((await request("browser.dialog", { tabId:inaccessibleModal.id })).data.observerState, "pending");
    assert.equal(handledDialogs, beforeHandling, "dialog discovery never accepts or dismisses implicitly");
    declineDialog = true;
    assert.equal((await request("browser.cdp", { tabId:inaccessibleModal.id, method:"Page.handleJavaScriptDialog", params:{accept:false} })).errorCode, "stale_dialog");
    assert.equal((await request("browser.dialog", { tabId:inaccessibleModal.id })).data.observerState, "pending");
    assert.equal((await request("browser.navigate", { tabId:inaccessibleModal.id, url:"https://example.invalid" })).errorCode, "browser_observer_unavailable");
    assert.equal(tabs.get(inaccessibleModal.id).url, "about:blank", "unobserved route must refuse navigation before the effect");
    assert.equal(handledDialogs, beforeHandling + 1, "only the explicit handling request is dispatched");
    assert.equal((await request("browser.release")).ok, true);
    holdPageEnable = false; declineDialog = false;
    const lateObserverTab = await chrome.tabs.create({ url:"about:blank" });
    holdPageEnable = true;
    assert.equal((await request("browser.dialog", { tabId:lateObserverTab.id })).data.observerState, "pending");
    const releaseOldObserver = releasePageEnable;
    assert.equal((await request("browser.release")).ok, true);
    holdPageEnable = false;
    assert.equal((await request("browser.capture", { tabId:lateObserverTab.id })).ok, true);
    releaseOldObserver({}); await tick(); await tick();
    assert.equal((await request("browser.dialog", { tabId:lateObserverTab.id })).data.observerState, "ready");
    const attachingTab = await chrome.tabs.create({ url:"about:blank" });
    holdAttach = true;
    const oldAttach = request("browser.capture", { tabId:attachingTab.id });
    await wait(() => releaseAttach);
    assert.equal((await request("browser.release")).ok, true);
    assert.equal((await oldAttach).ok, false);
    holdAttach = false;
    assert.equal((await request("browser.capture", { tabId:attachingTab.id })).errorCode, "browser_recovery_pending");
    releaseAttach();
    await new Promise(resolve => setTimeout(resolve, 30));
    assert.equal((await request("browser.capture", { tabId:attachingTab.id })).ok, true);
    assert.equal(attached.has(attachingTab.id), true, "a fresh route waits until every old attachment callback is retired");
    assert.equal(markers.get(attachingTab.id), true);
    const delayedTabs = await Promise.all(Array.from({length:8}, () => chrome.tabs.create({url:"about:blank"})));
    holdAttach = true; delayAttachEffect = true; rejectAbsentDetaches = true;
    const delayedResults = await Promise.all(delayedTabs.map(item => request("browser.capture", {tabId:item.id})));
    assert.equal(delayedResults.every(reply => !reply.ok), true);
    const releaseBeforeEffect = await request("browser.release");
    assert.equal(releaseBeforeEffect.data.released, false);
    assert.equal(releaseBeforeEffect.data.pendingAttachments.length, 8,
      "not-attached is not final while the raw attach can still take effect");
    assert.equal((await request("browser.capture", {tabId:delayedTabs[0].id})).errorCode, "browser_recovery_pending");
    const capacityTab = await chrome.tabs.create({url:"about:blank"});
    assert.equal((await request("browser.capture", {tabId:capacityTab.id})).errorCode, "browser_busy");
    holdAttach = false; delayAttachEffect = false;
    for (const resolve of [...heldAttachments.values()]) resolve();
    await new Promise(resolve => setTimeout(resolve, 40));
    assert.equal(delayedTabs.every(item => !attached.has(item.id)), true, "late attachment effects must be detached before permitting new work");
    assert.equal((await request("browser.capture", {tabId:capacityTab.id})).ok, true);
    assert.equal((await request("browser.type", {tabId:capacityTab.id, text:"virtual focus cleanup"})).ok, true);
    failFocusReset = true;
    const uncertainReset = await request("browser.release");
    assert.equal(uncertainReset.data.released, true, "failed optional focus reset cannot block debugger release");
    assert.ok(uncertainReset.data.virtualFocusResetUnconfirmed.includes(capacityTab.id));
    assert.equal((await request("browser.tabs")).data.tabs.find(item => item.tabId === capacityTab.id).virtualFocus, "reset_unconfirmed");
    failFocusReset = false;
    assert.equal((await request("browser.capture", {tabId:capacityTab.id})).ok, true);
    assert.equal((await request("browser.release")).data.virtualFocusResetUnconfirmed, undefined,
      "a successful explicit reset on the next attachment clears uncertainty");
    focusReflowTab = (await request("browser.navigate", {newTab:true, url:"about:blank"})).data.tab.tabId;
    const movedReference = (await request("browser.snapshot", {tabId:focusReflowTab})).data.elements[0].reference;
    const pressesBeforeReflow = presses;
    const foregroundBeforeReflow = commands.filter(command => command.method === "Page.bringToFront").length;
    assert.equal((await request("browser.click", {reference:movedReference})).ok, true);
    assert.equal(focusTargetClicks, 1, "the click must hit the button after focus changes its layout");
    assert.equal(presses, pressesBeforeReflow + 1, "layout preparation must not replay a click");
    assert.equal(tabs.get(focusReflowTab).active, false);
    assert.equal(commands.filter(command => command.method === "Page.bringToFront").length, foregroundBeforeReflow);
    focusReflowTab = null;
    assert.equal((await request("browser.capture", {tabId:attachingTab.id})).ok, true);
    chrome.debugger.onEvent.emit({ tabId:attachingTab.id }, "Page.javascriptDialogOpening", { type:"beforeunload" });
    native.onMessage.emit({ type:"grant", browser:false, devtools:false, grantGeneration:"stopped" });
    await wait(() => !attached.has(attachingTab.id));
    assert.equal(attached.has(attachingTab.id), false, "authority loss detaches even with an observed dialog");
    native.onMessage.emit({ type:"grant", browser:true, devtools:true, grantGeneration:"private-exclusion" });
    native.onMessage.emit({ type:"profile.accepted", protocolVersion:1 });
    assert.equal((await request("browser.tabs")).errorCode, "approval_required", "a fresh profile defaults unavailable");
    panel.onMessage.emit({type:"profile.configure", name:"Fixture profile", enabled:true});
    await wait(() => replies.findLast(reply => reply.type === "profile.update")?.profile.enabled === true);
    assert.equal((await request("browser.tabs")).errorCode, "approval_required", "enabling availability cannot grant access");
    native.onMessage.emit({type:"grant",browser:true,devtools:true,grantGeneration:"profile-approved"});
    assert.equal((await request("browser.tabs")).ok, true);
    panel.onMessage.emit({type:"profile.configure",name:"Fixture profile",enabled:false});
    await wait(() => replies.findLast(reply => reply.type === "profile.update")?.profile.enabled === false);
    native.onMessage.emit({type:"grant",browser:true,devtools:true,grantGeneration:"disabled-must-refuse"});
    assert.equal((await request("browser.tabs")).errorCode,"approval_required");
    panel.onMessage.emit({type:"profile.configure",name:"Fixture profile",enabled:true});
    await wait(() => replies.findLast(reply => reply.type === "profile.update")?.profile.enabled === true);
    assert.equal((await request("browser.tabs")).errorCode,"approval_required");
    native.onMessage.emit({type:"grant",browser:true,devtools:true,grantGeneration:"fresh-profile-approval"});
    const privateTab = await chrome.tabs.create({url:"about:blank"});
    privateTab.incognito = true;
    assert.ok(!(await request("browser.tabs")).data.tabs.some(item => item.tabId === privateTab.id));
    assert.equal((await request("browser.capture", {tabId:privateTab.id})).errorCode, "private_tab_not_permitted");
    assert.equal(attached.has(privateTab.id), false);
    // Claim ownership: a tab follows the claim of its latest attaching
    // request. A scoped release or an expired lease detaches only that claim.
    const claimA = `c-${"a".repeat(24)}`, claimB = `c-${"b".repeat(24)}`, claimC = `c-${"c".repeat(24)}`;
    const ownedA = await chrome.tabs.create({ url:"about:blank" });
    const ownedB = await chrome.tabs.create({ url:"about:blank" });
    const unowned = await chrome.tabs.create({ url:"about:blank" });
    assert.equal((await request("browser.capture", { tabId:ownedA.id,
      owner:{ claimId:claimA, leaseSeconds:600, sessionRef:"agent-a" } })).ok, true);
    assert.equal((await request("browser.capture", { tabId:ownedB.id, owner:{ claimId:claimB, leaseSeconds:60 } })).ok, true);
    assert.equal((await request("browser.capture", { tabId:unowned.id })).ok, true);
    const listed = (await request("browser.tabs")).data.tabs;
    const ownerOf = tabId => listed.find(item => item.tabId === tabId).controlOwner;
    assert.equal(ownerOf(ownedA.id).claimId, claimA);
    assert.equal(ownerOf(ownedA.id).sessionRef, "agent-a");
    assert.ok(ownerOf(ownedA.id).leaseRemainingSeconds > 590);
    assert.equal(ownerOf(ownedB.id).sessionRef, null);
    assert.equal(ownerOf(unowned.id), null, "a request without a claim keeps today's unowned lifetime");
    await new Promise(resolve => setTimeout(resolve, 80));
    assert.equal(panel.states.at(-1).tabOwners[ownedA.id].claimId, claimA);
    assert.equal(panel.states.at(-1).tabOwners[ownedA.id].sessionRef, "agent-a");
    assert.equal(panel.states.at(-1).tabOwners[unowned.id], undefined);
    assert.equal((await request("browser.capture", { tabId:ownedA.id, owner:{ claimId:"c-short", leaseSeconds:60 } })).errorCode, "invalid_request");
    assert.equal((await request("browser.capture", { tabId:ownedA.id, owner:{ claimId:claimA, leaseSeconds:0 } })).errorCode, "invalid_request");
    assert.equal((await request("browser.tabs", { ownerClaimId:claimA })).errorCode, "invalid_request");
    // The claim has ended, so an observed dialog on its tab is abandoned
    // and reported rather than keeping the debugger attached.
    chrome.debugger.onEvent.emit({ tabId:ownedA.id }, "Page.javascriptDialogOpening", { type:"alert" });
    const scoped = await request("browser.release", { ownerClaimId:claimA });
    assert.equal(scoped.ok, true);
    assert.equal(scoped.data.released, true);
    assert.equal(scoped.data.scope, "claim");
    assert.deepEqual(scoped.data.releasedTabs, [ownedA.id]);
    assert.deepEqual(scoped.data.abandonedDialogs, [ownedA.id]);
    assert.equal(attached.has(ownedA.id), false);
    assert.equal(markers.get(ownedA.id), false);
    assert.ok(attached.has(ownedB.id) && attached.has(unowned.id), "other claims and unowned tabs stay attached");
    await new Promise(resolve => setTimeout(resolve, 80));
    assert.match(panel.states.at(-1).activity[0].detail, /^of ended claim c-a{24}$/);
    const realNow = Date.now;
    const sweep = async (offset) => {
      Date.now = () => realNow() + offset;
      try { for (const interval of [...intervals.values()]) interval(); await new Promise(resolve => setTimeout(resolve, 40)); }
      finally { Date.now = realNow; }
    };
    await sweep(61000);
    assert.equal(attached.has(ownedB.id), true, "an expired lease keeps its tab through the grace period");
    await sweep(95000);
    await wait(() => !attached.has(ownedB.id));
    assert.equal(markers.get(ownedB.id), false);
    assert.equal(attached.has(unowned.id), true, "expiry never touches an unowned tab");
    await new Promise(resolve => setTimeout(resolve, 80));
    assert.match(panel.states.at(-1).activity[0].detail, /^of expired claim c-b{24}$/);
    // Any later request from a renewed claim extends all of its tabs. An
    // expired claim cannot be renewed, so this uses a different claim.
    const claimR = `c-${"1".repeat(24)}`;
    const renewed = await chrome.tabs.create({ url:"about:blank" });
    assert.equal((await request("browser.capture", { tabId:renewed.id, owner:{ claimId:claimR, leaseSeconds:30 } })).ok, true);
    assert.equal((await request("browser.tabs", { owner:{ claimId:claimR, leaseSeconds:900 } })).ok, true);
    await sweep(120000);
    assert.equal(attached.has(renewed.id), true, "the renewed lease keeps the tab");
    assert.equal((await request("browser.capture", { tabId:renewed.id })).ok, true);
    assert.equal((await request("browser.tabs")).data.tabs.find(item => item.tabId === renewed.id).controlOwner, null,
      "an unowned request that reuses a tab clears its owner");
    // A live DevTools stream keeps its tab; once idle, the next sweep releases
    // it because its claim has ended, not when the old lease would lapse.
    const streamed = await chrome.tabs.create({ url:"about:blank" });
    assert.equal((await request("browser.capture", { tabId:streamed.id, owner:{ claimId:claimC, leaseSeconds:1800 } })).ok, true);
    native.onMessage.emit({ type:"session.open", id:"claim-stream", tabId:streamed.id });
    await wait(() => replies.find(reply => reply.type === "session.opened" && reply.id === "claim-stream"));
    const retained = await request("browser.release", { ownerClaimId:claimC });
    assert.equal(retained.data.released, false);
    assert.deepEqual(retained.data.retainedTabs, [streamed.id]);
    assert.equal(attached.has(streamed.id), true);
    assert.equal((await request("browser.tabs")).data.tabs.find(item => item.tabId === streamed.id).controlOwner.claimEnded, true);
    native.onMessage.emit({ type:"session.close", id:"claim-stream" });
    await wait(() => replies.find(reply => reply.type === "session.closed" && reply.id === "claim-stream"));
    await sweep(0);
    await wait(() => !attached.has(streamed.id));
    assert.equal(attached.has(unowned.id) && attached.has(renewed.id), true);
    // Requests already sent when their claim ends, one mid-attach and one
    // still queued behind it, attach new tabs afterwards. Those late tabs join
    // the ended claim and are released; the queued request cannot revive it.
    const claimD = `c-${"d".repeat(24)}`;
    releaseAttach = undefined; holdAttach = true;
    const lateNavigation = request("browser.navigate", { newTab:true, url:"about:blank", owner:{ claimId:claimD, leaseSeconds:1800 } });
    await wait(() => releaseAttach);
    const queuedNavigation = request("browser.navigate", { newTab:true, url:"about:blank", owner:{ claimId:claimD, leaseSeconds:1800 } });
    await tick(); await tick();
    const early = await request("browser.release", { ownerClaimId:claimD });
    assert.deepEqual(early.data.releasedTabs, []);
    holdAttach = false; releaseAttach();
    const lateTabs = [(await lateNavigation).data.tab.tabId, (await queuedNavigation).data.tab.tabId];
    assert.ok(lateTabs.every(tabId => attached.has(tabId)));
    const lateOwners = (await request("browser.tabs")).data.tabs.filter(item => lateTabs.includes(item.tabId));
    assert.ok(lateOwners.every(item => item.controlOwner.claimEnded), "a request sent before its claim ended cannot revive it");
    await sweep(0);
    await wait(() => lateTabs.every(tabId => !attached.has(tabId)));
    // While a claim's tab is being released, another request for that tab is
    // refused before dispatch instead of being detached underneath it.
    const claimE = `c-${"e".repeat(24)}`;
    const releasing = await chrome.tabs.create({ url:"about:blank" });
    assert.equal((await request("browser.capture", { tabId:releasing.id, owner:{ claimId:claimE, leaseSeconds:600 } })).ok, true);
    releaseMarker = undefined; holdMarkerRelease = true;
    const scopedRelease = request("browser.release", { ownerClaimId:claimE });
    await wait(() => releaseMarker);
    const raced = await request("browser.capture", { tabId:releasing.id });
    assert.equal(raced.errorCode, "browser_tab_releasing");
    assert.equal(raced.delivery, "refused");
    holdMarkerRelease = false; releaseMarker();
    assert.deepEqual((await scopedRelease).data.releasedTabs, [releasing.id]);
    assert.equal(attached.has(releasing.id), false);
    assert.equal((await request("browser.capture", { tabId:releasing.id })).ok, true, "the tab is usable once released");
    // An in-flight dialog recovery keeps its tab until it finishes.
    const claimG = `c-${"2".repeat(24)}`;
    const recovering = await chrome.tabs.create({ url:"about:blank" });
    assert.equal((await request("browser.capture", { tabId:recovering.id, owner:{ claimId:claimG, leaseSeconds:600 } })).ok, true);
    chrome.debugger.onEvent.emit({ tabId:recovering.id }, "Page.javascriptDialogOpening", { type:"alert" });
    holdDialogHandling = true; releaseDialogHandling = undefined;
    const handling = request("browser.cdp", { tabId:recovering.id, method:"Page.handleJavaScriptDialog", params:{ accept:true },
      owner:{ claimId:claimG, leaseSeconds:600 } });
    await wait(() => releaseDialogHandling);
    assert.deepEqual((await request("browser.release", { ownerClaimId:claimG })).data.retainedTabs, [recovering.id]);
    holdDialogHandling = false; releaseDialogHandling();
    assert.equal((await handling).ok, true);
    await sweep(0);
    await wait(() => !attached.has(recovering.id));
    // Only a request refused before it runs leaves its claim's lease alone;
    // null means no owner.
    const claimF = `c-${"f".repeat(24)}`;
    const leased = await chrome.tabs.create({ url:"about:blank" });
    assert.equal((await request("browser.capture", { tabId:leased.id, owner:{ claimId:claimF, leaseSeconds:60 } })).ok, true);
    assert.equal((await request("browser.capture", { tabId:999999, owner:{ claimId:claimF, leaseSeconds:900 } })).errorCode, "tab_not_found");
    assert.ok((await request("browser.tabs")).data.tabs.find(item => item.tabId === leased.id).controlOwner.leaseRemainingSeconds <= 60);
    assert.equal((await request("browser.capture", { tabId:leased.id, owner:null, ownerClaimId:null })).ok, true);
    assert.equal((await request("browser.tabs")).data.tabs.find(item => item.tabId === leased.id).controlOwner, null);
    native.onDisconnect.emit();
    await wait(() => markers.get(tab) === false && !attached.has(tab));
    assert.equal(intervals.size, 0, "a disconnected worker keeps no repeating timer");
    await wait(() => replies.filter(message => message.type === "hello").length === 2);
  } finally {
    globalThis.setInterval = originalInterval;
    globalThis.clearInterval = originalClearInterval;
    if (originalNavigator) Object.defineProperty(globalThis, "navigator", originalNavigator);
    else delete globalThis.navigator;
  }
});

// A worker on a controlled clock. Every timer the worker holds is visible in
// clock.timers, so a test can prove that an idle worker holds none.
let workers = 0;
async function idleFixture(t) {
  const saved = Object.fromEntries(["setTimeout", "clearTimeout", "setInterval", "clearInterval", "navigator", "chrome"]
    .map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]));
  const realNow = Date.now;
  let now = realNow(), nextTimer = 1;
  const timers = new Map();
  const flush = async () => { for (let i = 0; i < 20; i++) await new Promise(resolve => setImmediate(resolve)); };
  const clock = { timers, flush, ticks: 0, now: () => now,
    repeating: () => [...timers.values()].filter(timer => timer.every).length,
    async advance(milliseconds) {
      const end = now + milliseconds;
      for (;;) {
        const [id, timer] = [...timers].filter(([, item]) => item.at <= end).sort((a, b) => a[1].at - b[1].at)[0] || [];
        if (!timer) break;
        now = Math.max(now, timer.at);
        if (timer.every) { clock.ticks++; timer.at = now + timer.every; } else timers.delete(id);
        timer.fn();
        await flush();
      }
      now = end;
    } };
  const define = (name, value) => Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  define("setTimeout", (fn, delay = 0) => { timers.set(nextTimer, { fn, at: now + delay }); return nextTimer++; });
  define("setInterval", (fn, every) => { timers.set(nextTimer, { fn, at: now + every, every }); return nextTimer++; });
  define("clearTimeout", id => { timers.delete(id); });
  define("clearInterval", id => { timers.delete(id); });
  define("navigator", { userAgent: "fixture" });
  Date.now = () => now;
  t.after(() => {
    Date.now = realNow;
    for (const [name, descriptor] of Object.entries(saved)) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor); else delete globalThis[name];
    }
  });

  const event = () => {
    const listeners = new Set();
    return { addListener(fn) { listeners.add(fn); }, removeListener(fn) { listeners.delete(fn); },
      emit(...args) { for (const fn of [...listeners]) fn(...args); } };
  };
  const realSetTimeout = saved.setTimeout?.value ?? globalThis.setTimeout;
  const replies = [], renders = [];
  const pendingReplies = new Map();
  const tabs = new Map(), attached = new Set(), storage = {};
  const native = {
    onMessage: event(),
    onDisconnect: event(),
    postMessage(message) {
      replies.push(message);
      if (message?.type === "response" && pendingReplies.has(message.id)) {
        const resolve = pendingReplies.get(message.id);
        pendingReplies.delete(message.id);
        resolve(message);
      }
    },
  };
  let duringDetach = null;
  define("chrome", {
    action: { setBadgeText() {}, setBadgeBackgroundColor() {}, setTitle() {} },
    runtime: { id: "fixture-extension", getManifest: () => ({ version: "fixture" }), connectNative: () => native,
      onStartup: event(), onInstalled: event(), onConnect: event() },
    alarms: { create() {}, onAlarm: event() },
    storage: { local: { async get() { return storage; }, async set(value) { Object.assign(storage, structuredClone(value)); },
      async remove(key) { delete storage[key]; } } },
    tabs: { onCreated: event(), onUpdated: event(), onRemoved: event(),
      async query() { return [...tabs.values()]; }, async get(id) { return tabs.get(id); } },
    debugger: { onEvent: event(), onDetach: event(),
      async attach({ tabId }) { attached.add(tabId); },
      // Chrome does not report a detach that the extension itself requested.
      async detach({ tabId }) {
        duringDetach?.(tabId);
        // Let the worker handle events raised while the detach is in flight.
        for (let i = 0; i < 3; i++) await new Promise(resolve => setImmediate(resolve));
        attached.delete(tabId);
      },
      async sendCommand({ tabId }, method, params) {
        if (!attached.has(tabId)) throw new Error("Debugger is not attached");
        if (method === "Page.getFrameTree") return { frameTree: { frame: { id: String(tabId) } } };
        if (method === "Page.createIsolatedWorld") return { executionContextId: tabId };
        if (method !== "Runtime.callFunctionOn") return {};
        const visible = params.arguments[0].value !== null;
        renders.push({ tabId, visible });
        return { result: { value: { visible } } };
      } },
  });
  await import(`../../providers/chrome-extension/service_worker.js?idle=${++workers}`);
  await flush();
  assert.equal(replies[0]?.type, "hello");
  let requestId = 0;
  const f = { clock, native, attached, replies,
    onDetach(fn) { duringDetach = fn; },
    addTab(id) { tabs.set(id, { id, url: "about:blank", windowId: 1, groupId: -1, status: "complete" }); return id; },
    async grant(browser, grantGeneration) {
      native.onMessage.emit({ type: "grant", browser, devtools: false, grantGeneration });
      await flush();
    },
    async request(operation, params = {}) {
      const id = ++requestId;
      // Operations such as browser.tabs await Web Crypto hashing off-thread, so
      // wait for the actual response message rather than a fixed microtask count.
      const settled = new Promise((resolve, reject) => {
        pendingReplies.set(id, resolve);
        const timer = realSetTimeout(() => {
          if (pendingReplies.delete(id)) reject(new assert.AssertionError({ message: `${operation} did not settle` }));
        }, 5000);
        timer.unref?.();
      });
      native.onMessage.emit({ type: "request", id, operation, params });
      const reply = await settled;
      await flush();
      return reply;
    },
    heartbeats(tabId) { return renders.splice(0).filter(render => render.tabId === tabId && render.visible).length; } };
  await f.grant(true, "first");
  return f;
}
const claimOwner = (letter, leaseSeconds) => ({ claimId: `c-${letter.repeat(24)}`, leaseSeconds });

test("an idle connected and granted worker holds no timer", async (t) => {
  const f = await idleFixture(t);
  assert.equal(f.clock.timers.size, 0);
  assert.equal((await f.request("browser.tabs")).ok, true);
  await f.clock.advance(60000);
  assert.equal(f.clock.ticks, 0);
  assert.equal(f.clock.timers.size, 0);
});

test("indicator heartbeats run every 3 s only while a tab is tracked", async (t) => {
  const f = await idleFixture(t);
  const first = f.addTab(1), second = f.addTab(2);
  assert.equal((await f.request("browser.capture", { tabId: first })).ok, true);
  assert.equal((await f.request("browser.capture", { tabId: second })).ok, true);
  assert.equal(f.clock.repeating(), 1);
  f.heartbeats(first);
  await f.clock.advance(9000);
  assert.equal(f.clock.ticks, 3);
  assert.equal(f.heartbeats(first), 3);
  // Repeated requests must not postpone the heartbeat past the page expiry.
  for (let i = 0; i < 6; i++) {
    await f.clock.advance(1000);
    await f.request("browser.capture", { tabId: first });
  }
  assert.equal(f.clock.ticks, 5);
  chrome.tabs.onRemoved.emit(first);
  await f.clock.flush();
  assert.equal(f.clock.repeating(), 1, "the other tab still needs its heartbeat");
  assert.equal((await f.request("browser.release")).data.released, true);
  assert.equal(f.clock.timers.size, 0);
  await f.clock.advance(30000);
  assert.equal(f.clock.ticks, 5);
  assert.equal((await f.request("browser.capture", { tabId: second })).ok, true);
  assert.equal(f.clock.repeating(), 1, "a new attachment starts the heartbeat again");
});

test("a page load during a claim release leaves no heartbeat behind", async (t) => {
  const f = await idleFixture(t);
  const tab = f.addTab(1), owner = claimOwner("a", 60);
  assert.equal((await f.request("browser.capture", { tabId: tab, owner })).ok, true);
  f.onDetach(tabId => chrome.tabs.onUpdated.emit(tabId, { status: "complete" }));
  assert.equal((await f.request("browser.release", { ownerClaimId: owner.claimId })).data.released, true);
  await f.clock.flush();
  assert.equal(f.attached.has(tab), false);
  assert.equal(f.clock.repeating(), 0);
});

test("claims expire on schedule and retained records do not tick", async (t) => {
  const f = await idleFixture(t);
  const tab = f.addTab(1), owner = claimOwner("a", 60);
  assert.equal((await f.request("browser.capture", { tabId: tab, owner })).ok, true);
  await f.clock.advance(87000);
  assert.equal(f.attached.has(tab), true, "the tab is kept through the grace period");
  await f.clock.advance(6000);
  assert.equal(f.attached.has(tab), false);
  // The ended record is kept for five minutes on one timer, not on ticks.
  const ticks = f.clock.ticks;
  assert.equal(f.clock.repeating(), 0);
  assert.equal(f.clock.timers.size, 1);
  const [record] = f.clock.timers.values();
  assert.ok(record.at - f.clock.now() > 290000 && record.at - f.clock.now() <= 300001);
  await f.clock.advance(290000);
  assert.equal(f.clock.timers.size, 1);
  assert.equal([...f.clock.timers.values()][0], record, "the one timer is neither fired nor replaced");
  await f.clock.advance(10001);
  assert.equal(f.clock.timers.size, 0, "pruning the last record leaves no timer");
  assert.equal(f.clock.ticks, ticks);
});

test("claims without tabs use one timer for the earliest deadline", async (t) => {
  const f = await idleFixture(t);
  const long = claimOwner("a", 600), short = claimOwner("b", 60);
  const delay = () => {
    assert.equal(f.clock.timers.size, 1);
    return Math.round(([...f.clock.timers.values()][0].at - f.clock.now()) / 1000);
  };
  await f.request("browser.tabs", { owner: long });
  assert.equal(delay(), 630);
  await f.request("browser.tabs", { owner: short });
  assert.equal(delay(), 90);
  await f.request("browser.tabs", { owner: { ...short, leaseSeconds: 120 } });
  assert.equal(delay(), 150, "a renewal moves the deadline");
  await f.clock.advance(151000);
  assert.equal(delay(), 479, "the later claim's deadline follows");
  // An attachment needs ticks; its release returns to the single timer.
  const tab = f.addTab(1);
  await f.request("browser.capture", { tabId: tab, owner: long });
  assert.equal(f.clock.timers.size, 1);
  assert.equal(f.clock.repeating(), 1);
  await f.request("browser.release", { ownerClaimId: long.claimId });
  assert.equal(f.clock.repeating(), 0);
  assert.equal(delay(), 630);
  await f.clock.advance(631000);
  assert.equal(f.clock.timers.size, 0);
  assert.equal(f.clock.ticks, 0);
});

test("revocation and disconnect stop maintenance", async (t) => {
  const f = await idleFixture(t);
  const tab = f.addTab(1), owner = claimOwner("a", 600);
  await f.request("browser.capture", { tabId: tab, owner });
  assert.equal(f.clock.repeating(), 1);
  f.native.onMessage.emit({ type: "grant", browser: false, devtools: false, grantGeneration: "ended" });
  assert.equal(f.clock.repeating(), 0, "revocation stops the tick before cleanup finishes");
  await f.clock.flush();
  assert.equal(f.attached.has(tab), false);
  assert.equal(f.clock.timers.size, 0);

  await f.grant(true, "second");
  await f.request("browser.tabs", { owner });
  assert.equal(f.clock.timers.size, 1);
  await f.grant(false, "ended again");
  assert.equal(f.clock.timers.size, 0, "revocation drops the claim record's timer");

  await f.grant(true, "third");
  await f.request("browser.capture", { tabId: tab, owner });
  assert.equal(f.clock.repeating(), 1);
  f.native.onDisconnect.emit();
  assert.equal(f.clock.repeating(), 0);
  await f.clock.flush();
  assert.equal(f.attached.has(tab), false);
  assert.equal(f.clock.timers.size, 1, "only the reconnect is pending");
  await f.clock.advance(1000);
  assert.equal(f.replies.filter(message => message.type === "hello").length, 2);
  assert.equal(f.clock.timers.size, 0);
  assert.equal(f.clock.ticks, 0);
});
