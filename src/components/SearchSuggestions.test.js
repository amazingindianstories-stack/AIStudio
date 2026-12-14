import assert from "node:assert/strict";
import test from "node:test";
import React, { act } from "react";
import { JSDOM } from "jsdom";
import { createRoot } from "react-dom/client";
import { SearchSuggestions } from "./SearchSuggestions.jsx";

test("Google Search suggestions render only inside a sandboxed iframe, never in the app DOM", async () => {
  const dom = new JSDOM("<div id='root'></div>", { url: "http://localhost" });
  const keys = ["window", "document", "React", "IS_REACT_ACT_ENVIRONMENT"];
  const before = Object.fromEntries(keys.map((key) => [key, globalThis[key]]));
  Object.assign(globalThis, { window: dom.window, document: dom.window.document, React, IS_REACT_ACT_ENVIRONMENT: true });
  const html = "<style>.chip{color:red}</style><a id='provider-chip' class='chip' href='https://www.google.com/search?q=teapot'>teapot</a><script>parent.document.title='x'</script>";
  const root = createRoot(document.querySelector("#root"));
  try {
    await act(async () => root.render(React.createElement(SearchSuggestions, { html })));
    const frames = document.querySelectorAll("iframe");
    assert.equal(frames.length, 1);
    const frame = frames[0];
    assert.equal(frame.getAttribute("sandbox"), "allow-popups");
    assert.ok(frame.getAttribute("srcdoc").endsWith(html));
    assert.match(frame.getAttribute("srcdoc"), /<base target="_blank">/);
    assert.equal(document.querySelector("#provider-chip"), null);
    assert.equal(document.querySelector("script"), null);
    await act(async () => root.render(React.createElement(SearchSuggestions, { html: "" })));
    assert.equal(document.querySelector("iframe"), null);
  } finally {
    await act(async () => root.unmount());
    Object.assign(globalThis, before);
    dom.window.close();
  }
});
