import { inlineMediaUrl } from "./utils";
import { fetchRetryBusy } from "./api";

/** Helpers for the Portrait Gallery: ordering, paging, upload ordering, copy and download. */

export const PORTRAIT_MAX_BYTES = 30 * 1024 * 1024;
export const PORTRAIT_VIDEO_MAX_BYTES = 200 * 1024 * 1024;
export const PORTRAIT_VIDEO_MIN_SECONDS = 2;
export const PORTRAIT_VIDEO_MAX_SECONDS = 30;
export const PORTRAIT_VIDEO_MIN_PIXELS = 407696;
export const PORTRAIT_VIDEO_MAX_PIXELS = 8295044;
export const PORTRAIT_BATCH_LIMIT = 50;
export const PORTRAIT_MIN_SIDE = 300;
export const PORTRAIT_MAX_SIDE = 6000;
export const PORTRAIT_MIN_RATIO = 0.4;
export const PORTRAIT_MAX_RATIO = 2.5;
export const PORTRAIT_UPLOAD_CONCURRENCY = 3;
export const PORTRAIT_POLL_FIRST_MS = 3000;
export const PORTRAIT_POLL_MAX_MS = 15000;

/** Newest first, ties broken by id: the order the server pages in. */
export function comparePortraits(a, b) {
  if (a.createdAt !== b.createdAt) return b.createdAt - a.createdAt;
  return a.id < b.id ? 1 : a.id > b.id ? -1 : 0;
}

export function sortPortraits(items) {
  return [...items].sort(comparePortraits);
}

/** Portraits still moving through the server-side queue. */
export function isPortraitPending(item) {
  return item?.state === "preparing" || item?.state === "waiting";
}

/** A Gallery portrait is a still image or a short video clip. */
export function isVideoPortrait(item) {
  return item?.kind === "video";
}

/** The file itself: the image, or the video clip. */
export function portraitMediaUrl(item) {
  return (isVideoPortrait(item) ? item?.videoUrl : item?.imageUrl) || null;
}

/** What a card or a loading player shows first: the image, or the clip's first frame. */
export function portraitPosterUrl(item) {
  return (isVideoPortrait(item) ? item?.posterUrl : item?.imageUrl) || null;
}

/** A portrait can be put in a prompt unless the server marked it unusable. */
export function portraitAttachable(item) {
  return Boolean(portraitMediaUrl(item)) && item.state !== "unusable";
}

const VIDEO_FILE = /\.(mp4|mov)$/i;

/** True for a file the Gallery would take as a video portrait (MP4 or MOV). */
export function isPortraitVideoFile(file) {
  const type = String(file?.type || "");
  return type === "video/mp4" || type === "video/quicktime" || (!type && VIDEO_FILE.test(String(file?.name || "")));
}

/** Delay before the next status poll: 3 s, easing out to 15 s while nothing changes. */
export function portraitPollDelay(attempt) {
  return Math.min(PORTRAIT_POLL_MAX_MS, Math.round(PORTRAIT_POLL_FIRST_MS * 1.5 ** Math.max(0, attempt)));
}

/**
 * Folds a freshly fetched first page into the list already on screen. Items
 * inside the range that page covers are replaced by it (so removed ones drop
 * out); items older than the page's last entry came from later pages and stay,
 * and then the cursor already held for those pages stays valid (`keepNext`).
 */
export function mergePortraitPage(current, page, next) {
  const incoming = sortPortraits(page);
  const boundary = next && incoming.length ? incoming[incoming.length - 1] : null;
  const known = new Set(incoming.map((item) => item.id));
  const older = boundary
    ? current.filter((item) => !known.has(item.id) && comparePortraits(boundary, item) < 0)
    : [];
  return { items: [...incoming, ...older], keepNext: older.length > 0 };
}

/** Appends a further page, never duplicating an item that moved between pages. */
export function appendPortraitPage(current, page) {
  const known = new Set(current.map((item) => item.id));
  return [...current, ...page.filter((item) => !known.has(item.id))];
}

export function portraitNameFromFile(file) {
  const base = String(file?.name || "").replace(/\.[^.]+$/, "").trim();
  return (base || "Portrait").slice(0, 120);
}

/** Client-side refusal for a file before any bytes are sent; null when acceptable. */
export function portraitFileProblem(file) {
  const type = String(file?.type || "");
  const video = isPortraitVideoFile(file);
  if (!video && type && !type.startsWith("image/")) return type.startsWith("video/") ? "Only MP4 and MOV videos can be portraits." : "Only images and MP4 or MOV videos can be portraits.";
  if (!video && !type && !/\.(jpe?g|png|webp|gif|heic|heif|avif|bmp|tiff?)$/i.test(String(file?.name || ""))) return "Only images and MP4 or MOV videos can be portraits.";
  if (!file?.size) return "This file is empty.";
  if (video && file.size > PORTRAIT_VIDEO_MAX_BYTES) return "This video is larger than 200 MB. Use a smaller file.";
  if (!video && file.size > PORTRAIT_MAX_BYTES) return "This image is larger than 30 MB. Use a smaller version.";
  return null;
}

/**
 * Registers uploads in the order the person gave them even though the bytes
 * finish out of order. `settle(index, entry)` is called once per file (entry is
 * null when the upload failed); every contiguous run of settled files starting
 * at the first unregistered one is sent, in order and at most 50 at a time, and
 * the sends are serialized so the server stamps them in that same order.
 *
 * Order also holds across drops: pass the previous drop's `finished` as `after`
 * and none of this drop's files are sent until every file of that earlier drop
 * has been registered, refused or failed. Order is strict within a drop; a
 * failed or refused file never blocks anything, and a slow upload only holds
 * back later drops until it settles. `finished` resolves once all `total`
 * files have settled and their sends are done.
 */
export function createOrderedRegistrar(total, register, after = Promise.resolve()) {
  const settled = new Array(total).fill(undefined);
  const gate = Promise.resolve(after).catch(() => {});
  let next = 0;
  let remaining = total;
  let chain = Promise.resolve();
  let allSettled;
  const everyone = new Promise((resolve) => { allSettled = resolve; });
  if (!total) allSettled();
  return {
    settle(index, entry) {
      if (settled[index] === undefined) remaining -= 1;
      settled[index] = entry ?? null;
      const batch = [];
      while (next < total && settled[next] !== undefined) {
        if (settled[next]) batch.push({ index: next, ...settled[next] });
        next += 1;
      }
      for (let at = 0; at < batch.length; at += PORTRAIT_BATCH_LIMIT) {
        const chunk = batch.slice(at, at + PORTRAIT_BATCH_LIMIT);
        chain = chain.then(() => gate).then(() => register(chunk));
      }
      if (remaining === 0) allSettled();
      return chain;
    },
    done: () => chain,
    finished: everyone.then(() => chain).catch(() => {}),
  };
}

/** Runs `worker(item, index)` over `items` with bounded concurrency. */
export async function runPool(items, concurrency, worker) {
  let cursor = 0;
  const lane = async () => {
    while (cursor < items.length) {
      const index = cursor;
      cursor += 1;
      await worker(items[index], index);
    }
  };
  await Promise.all(Array.from({ length: Math.min(concurrency, items.length) }, lane));
}

/** Library items dragged in: only finished images with a URL become portraits. */
export function portraitDropImages(items) {
  return (Array.isArray(items) ? items : []).filter((item) => item?.kind === "image" && item.url);
}

export const REFERENCE_LOOKUP_MAX = 50;
export const REFERENCE_LOOKUP_REFRESH_MS = 30000;

/** A prompt reference the server can judge by its bytes: stored media, not an asset:// link, inline data or a local preview. */
export function lookupableReference(ref) {
  return typeof ref === "string" && ref.length > 0 && ref.length <= 2048 && !/^(asset|data|blob):/i.test(ref);
}

/** GET /api/portraits/references query for these references (deduplicated, at most REFERENCE_LOOKUP_MAX). */
export function referenceLookupQuery(refs) {
  const wanted = [...new Set((Array.isArray(refs) ? refs : []).filter(lookupableReference))].slice(0, REFERENCE_LOOKUP_MAX);
  return wanted.length ? wanted.map((ref) => `ref=${encodeURIComponent(ref)}`).join("&") : "";
}

/** Whether the server's answer may still change by itself: known but not judged yet, or a portrait still being prepared.
 * An image the server cannot know by its bytes ("untracked") is settled: there is nothing to wait for. */
export function referenceLookupUnsettled(status) {
  return !status || status.state === "unknown" || (status.state === "portrait" && isPortraitPending(status.portrait));
}

/** User copy for the state chip on a portrait card; null when ready. */
export function portraitStateLabel(item) {
  if (item.state === "preparing") return "Preparing";
  if (item.state === "waiting") return "Waiting for space";
  if (item.state === "unusable") return "Can't be used";
  return null;
}

const EXTENSION_BY_TYPE = { "video/mp4": "mp4", "video/quicktime": "mov", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif", "image/avif": "avif" };

/** Saves the original image under the portrait's name. */
export async function downloadPortrait(portrait) {
  const source = portraitMediaUrl(portrait);
  if (!source) return;
  try {
    const res = await fetchRetryBusy(inlineMediaUrl(source));
    if (!res.ok) throw new Error("Download failed");
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `${(portrait.name || "portrait").replace(/\s+/g, "-")}.${EXTENSION_BY_TYPE[blob.type] || (isVideoPortrait(portrait) ? "mp4" : "png")}`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  } catch {
    window.open(source, "_blank");
  }
}

/** Short copy for an image whose size the portrait store would refuse (the tile shows the file name); null when it fits. */
export function portraitDimensionProblem(width, height) {
  if (!(width > 0) || !(height > 0)) return null;
  const size = `${width} x ${height} px`;
  if (Math.min(width, height) < PORTRAIT_MIN_SIDE) return `Too small (${size}). Use at least ${PORTRAIT_MIN_SIDE} px on each side.`;
  if (Math.max(width, height) > PORTRAIT_MAX_SIDE) return `Too large (${size}). Use at most ${PORTRAIT_MAX_SIDE} px on each side.`;
  const ratio = width / height;
  if (ratio > PORTRAIT_MAX_RATIO) return `Too wide (${size}). Crop it closer to the face.`;
  if (ratio < PORTRAIT_MIN_RATIO) return `Too tall (${size}). Crop it closer to the face.`;
  return null;
}

/** Reads the file's pixel size in the browser; null when it cannot be decoded here (the server then decides). */
export async function readPortraitDimensions(file) {
  if (typeof createImageBitmap === "function") {
    try {
      const bitmap = await createImageBitmap(file);
      const size = { width: bitmap.width, height: bitmap.height };
      bitmap.close?.();
      return size;
    } catch {
      /* fall through to an <img> decode */
    }
  }
  if (typeof Image === "function" && typeof URL?.createObjectURL === "function") {
    const url = URL.createObjectURL(file);
    try {
      return await new Promise((resolve, reject) => {
        const image = new Image();
        image.onload = () => resolve({ width: image.naturalWidth, height: image.naturalHeight });
        image.onerror = reject;
        image.src = url;
      });
    } catch {
      /* undecodable here, for example HEIC: let the server judge it */
    } finally {
      URL.revokeObjectURL(url);
    }
  }
  return null;
}

/** Short copy for a clip the asset library would refuse (duration, size, shape); null when it fits. Frame rate is judged by the server. */
export function portraitVideoProblem(info) {
  if (!info) return null;
  const { seconds, width, height } = info;
  if (seconds > 0 && seconds < PORTRAIT_VIDEO_MIN_SECONDS) return `Too short (${seconds.toFixed(1)} s). Use a clip of ${PORTRAIT_VIDEO_MIN_SECONDS} to ${PORTRAIT_VIDEO_MAX_SECONDS} seconds.`;
  if (seconds > PORTRAIT_VIDEO_MAX_SECONDS) return `Too long (${Math.round(seconds)} s). Use a clip of ${PORTRAIT_VIDEO_MIN_SECONDS} to ${PORTRAIT_VIDEO_MAX_SECONDS} seconds.`;
  if (!(width > 0) || !(height > 0)) return null;
  const size = `${width} x ${height} px`;
  if (Math.min(width, height) < PORTRAIT_MIN_SIDE) return `Too small (${size}). Use at least ${PORTRAIT_MIN_SIDE} px on each side.`;
  if (width * height < PORTRAIT_VIDEO_MIN_PIXELS) return `Too small (${size}). Use at least 640 x 640 px.`;
  if (Math.max(width, height) > PORTRAIT_MAX_SIDE || width * height > PORTRAIT_VIDEO_MAX_PIXELS) return `Too large (${size}). Use 4K or smaller.`;
  const ratio = width / height;
  if (ratio > PORTRAIT_MAX_RATIO) return `Too wide (${size}). Crop it closer to the face.`;
  if (ratio < PORTRAIT_MIN_RATIO) return `Too tall (${size}). Crop it closer to the face.`;
  return null;
}

/** Reads a clip's duration and size from its metadata in the browser; null when it cannot be read here (the server then decides). */
export async function readPortraitVideoInfo(file) {
  if (typeof document === "undefined" || typeof URL?.createObjectURL !== "function") return null;
  const url = URL.createObjectURL(file);
  try {
    return await new Promise((resolve) => {
      const video = document.createElement("video");
      const timer = setTimeout(() => resolve(null), 8000);
      video.preload = "metadata";
      video.muted = true;
      video.onloadedmetadata = () => {
        clearTimeout(timer);
        resolve(Number.isFinite(video.duration) ? { seconds: video.duration, width: video.videoWidth, height: video.videoHeight } : null);
      };
      video.onerror = () => { clearTimeout(timer); resolve(null); };
      video.src = url;
    });
  } finally {
    URL.revokeObjectURL(url);
  }
}
