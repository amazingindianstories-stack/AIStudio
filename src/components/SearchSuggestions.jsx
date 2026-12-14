"use client";

export function SearchSuggestions({ html }) {
  if (typeof html !== "string" || !html) return null;
  return (
    <iframe
      title="Google Search suggestions"
      sandbox="allow-popups"
      referrerPolicy="no-referrer"
      srcDoc={`<!doctype html><base target="_blank">${html}`}
      className="mb-2 h-24 w-full rounded-lg border-0 bg-transparent"
    />
  );
}
