import assert from "node:assert/strict";
import test from "node:test";
import React, { act } from "react";
import { JSDOM } from "jsdom";
import { createRoot } from "react-dom/client";
import { GenerationResultDetails } from "./GenerationResultDetails.jsx";

test("result details load from the single-item detail read only for an opened image with generation options", async () => {
  const dom = new JSDOM("<div id='root'></div>", { url: "http://localhost" });
  const keys = ["window", "document", "React", "IS_REACT_ACT_ENVIRONMENT", "fetch"];
  const before = Object.fromEntries(keys.map((key) => [key, globalThis[key]]));
  const requests = [];
  const detail = { id: "g1", generatedText: "Here is your teapot.", searchEntryPoint: "<a id='chip' href='https://www.google.com/'>teapot</a>",
    groundingSources: [{ chunkIndex: 0, url: "https://example.org/page", title: "Example" }] };
  Object.assign(globalThis, {
    window: dom.window, document: dom.window.document, React, IS_REACT_ACT_ENVIRONMENT: true,
    fetch: async (url) => { requests.push(url); return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ items: [detail] }) }; },
  });
  const root = createRoot(document.querySelector("#root"));
  const item = { id: "g1", kind: "image", status: "succeeded", imageGenerationOptions: { search: "web" } };
  try {
    await act(async () => root.render(React.createElement(GenerationResultDetails, { item: { ...item, imageGenerationOptions: undefined } })));
    await act(async () => root.render(React.createElement(GenerationResultDetails, { item: { ...item, status: "running" } })));
    assert.deepEqual(requests, []);
    await act(async () => root.render(React.createElement(GenerationResultDetails, { item })));
    assert.deepEqual(requests, ["/api/history?ids=g1&detail=1"]);
    assert.ok(document.body.textContent.includes("Here is your teapot."));
    assert.equal(document.querySelector("a[href='https://example.org/page']").textContent, "Example");
    assert.equal(document.querySelector("iframe").getAttribute("sandbox"), "allow-popups");
    assert.equal(document.querySelector("#chip"), null);
  } finally {
    await act(async () => root.unmount());
    Object.assign(globalThis, before);
    dom.window.close();
  }
});
