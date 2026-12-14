import assert from "node:assert/strict";
import test from "node:test";
import React, { act } from "react";
import { JSDOM } from "jsdom";
import { ImageThread } from "./ImageThread.jsx";
import { useStore } from "../lib/store.js";

test("image thread quotes a separate follow-up, submits its parent and renders the accepted turn", async () => {
  const dom = new JSDOM("<div id='root'></div>", { url: "http://localhost" });
  const keys = ["window", "document", "React", "IS_REACT_ACT_ENVIRONMENT", "fetch"];
  const before = Object.fromEntries(keys.map((key) => [key, globalThis[key]]));
  const store = useStore.getState();
  const calls = [];
  const item = { id: "first", imageThreadId: "first", userId: "owner", status: "succeeded", prompt: "A teapot", priceCents: 6,
    interactionExpiresAt: Date.now() + 86400000, url: "/api/media/first.png" };
  Object.assign(globalThis, {
    window: dom.window, document: dom.window.document, React, IS_REACT_ACT_ENVIRONMENT: true,
    fetch: async (url, options) => {
      calls.push([url, options]);
      const second = { id: "second", imageThreadId: "first", imageParentId: "first", status: "queued", prompt: "Make it blue", priceCents: 6 };
      const followed = calls.some(([called]) => called.endsWith("/follow-up"));
      const value = url.includes("/quote") ? { priceCents: 6 } : url.includes("/follow-up") ? second :
        { items: followed ? [item, second] : [item], parentId: "first", canContinue: true };
      return { ok: true, status: 200, headers: { get: () => null }, json: async () => value };
    },
  });
  useStore.setState({ currentUser: { id: "owner", role: "member" }, loadFeed: async () => {}, loadCounts: async () => {} });
  const { createRoot } = await import("react-dom/client");
  const root = createRoot(document.querySelector("#root"));
  try {
    await act(async () => root.render(React.createElement(ImageThread, { item })));
    assert.ok(document.body.textContent.includes("Turn 1"));
    assert.ok(!document.body.textContent.includes("Delete thread"));
    const textarea = document.querySelector("textarea");
    await act(async () => {
      Object.getOwnPropertyDescriptor(dom.window.HTMLTextAreaElement.prototype, "value").set.call(textarea, "Make it blue");
      textarea.dispatchEvent(new dom.window.Event("input", { bubbles: true }));
      textarea.dispatchEvent(new dom.window.Event("change", { bubbles: true }));
    });
    await act(async () => new Promise((resolve) => setTimeout(resolve, 350)));
    assert.equal(document.querySelector("button[type='submit']").textContent, "Refine image · $0.06");
    await act(async () => document.querySelector("form").dispatchEvent(new dom.window.Event("submit", { bubbles: true, cancelable: true })));
    const submitted = calls.find(([url]) => url.endsWith("/follow-up"));
    assert.deepEqual(JSON.parse(submitted[1].body), { parentId: "first", prompt: "Make it blue" });
    assert.ok(submitted[1].headers["Idempotency-Key"]);
    assert.ok(document.body.textContent.includes("Turn 2 · queued · $0.06"));
    assert.equal(document.querySelector("textarea").disabled, true);
  } finally {
    await act(async () => root.unmount());
    useStore.setState({ currentUser: store.currentUser, loadFeed: store.loadFeed, loadCounts: store.loadCounts });
    Object.assign(globalThis, before);
    dom.window.close();
  }
});

test("image thread stays hidden and never fetches for a viewer who neither owns the image nor administers", async () => {
  const dom = new JSDOM("<div id='root'></div>", { url: "http://localhost" });
  const keys = ["window", "document", "React", "IS_REACT_ACT_ENVIRONMENT", "fetch"];
  const before = Object.fromEntries(keys.map((key) => [key, globalThis[key]]));
  const store = useStore.getState();
  const calls = [];
  Object.assign(globalThis, {
    window: dom.window, document: dom.window.document, React, IS_REACT_ACT_ENVIRONMENT: true,
    fetch: async (url) => { calls.push(url); return { ok: false, status: 404, headers: { get: () => null }, json: async () => ({}) }; },
  });
  useStore.setState({ currentUser: { id: "viewer", role: "member" } });
  const { createRoot } = await import("react-dom/client");
  const root = createRoot(document.querySelector("#root"));
  try {
    await act(async () => root.render(React.createElement(ImageThread, {
      item: { id: "first", imageThreadId: "first", userId: "owner", status: "succeeded", prompt: "A teapot" } })));
    assert.equal(document.querySelector("section"), null);
    assert.deepEqual(calls, []);
  } finally {
    await act(async () => root.unmount());
    useStore.setState({ currentUser: store.currentUser });
    Object.assign(globalThis, before);
    dom.window.close();
  }
});
