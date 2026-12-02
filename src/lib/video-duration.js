import { formatAudioSeconds as formatSeconds, measureMediaDuration, withDurations } from "./audio-duration";
import { referenceVideoLimits } from "./config";

// BytePlus enforces Seedance 2.5's 30 s reference-video total as "<= 30.2"; match what it really accepts.
// Mirrors VIDEO_LIMIT_SLACK_SECONDS in backend/apps/generation/services/enqueue.py.
export const VIDEO_LIMIT_SLACK_SECONDS = 0.2;

/** Seconds of video in a File/Blob or URL, or null when the browser cannot tell. */
export function measureVideoDuration(source, options) {
  const create = typeof document === "undefined" ? null : () => document.createElement("video");
  return measureMediaDuration(create, source, options);
}

/**
 * Indexes of the clips a submission sends: the @vidN tags the prompt names,
 * or every clip when it names none. Mirrors resolve_references(prompt, uploads,
 * "vid") in backend/apps/generation/references.py.
 */
export function sentVideoIndexes(prompt, count) {
  const named = new Set();
  for (const match of String(prompt || "").matchAll(/@vid([1-9][0-9]*)(?![a-z0-9_-])/gi)) {
    if (Number(match[1]) <= count) named.add(Number(match[1]) - 1);
  }
  return named.size ? [...named].sort((a, b) => a - b) : [...Array(count).keys()];
}

/**
 * Whether the staged clips the model receives are longer in total than it
 * accepts. Unknown lengths count as zero and are left to the server check, so
 * this only reports a total the measured clips already pass. Returns null when
 * they fit.
 */
export function referenceVideoProblem(model, notes = [], prompt = "") {
  const limits = referenceVideoLimits(model);
  if (!limits || !notes.length) return null;
  const sent = sentVideoIndexes(prompt, notes.length);
  const durations = sent.map((index) => notes[index]?.duration).filter((seconds) => typeof seconds === "number");
  const total = durations.reduce((sum, seconds) => sum + seconds, 0);
  if (total <= limits.totalMax + VIDEO_LIMIT_SLACK_SECONDS) return null;
  const atLeast = durations.length < sent.length ? " or more" : "";
  return { message: `The reference videos add up to ${formatSeconds(total)}${atLeast}. ${model} accepts at most ${limits.totalMax}s of reference video in total. Trim or remove a clip.` };
}

/** Fill in missing clip lengths without touching measured notes. */
export function withVideoDurations(notes = [], measure = measureVideoDuration) {
  return withDurations(notes, measure);
}
