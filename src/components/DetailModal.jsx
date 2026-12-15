"use client";

import { useMaintenance } from "@/lib/maintenance-client";

import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { motion, useReducedMotion } from "framer-motion";
import {
  X,
  Download,
  Copy,
  Check,
  Trash2,
  Box,
  Sparkles,
  Play,
  ImagePlus,
  Star,
  ChevronDown,
  ChevronUp,
  Clapperboard,
  Layers,
  RefreshCw,
  BadgeCheck,
  SkipForward,
  Flag,
  Music,
  Paintbrush,
  Maximize2,
} from "lucide-react";
import { GenerationFolderCue, GenerationTimestamp } from "./MediaCard";
import { ViewerMedia } from "./ViewerMedia";
import { ImageThread } from "./ImageThread";
import { GenerationResultDetails } from "./GenerationResultDetails";
import { LayerPicker } from "./LayeredImage";
import { generationPieces, layeredResultLabel, pieceDownload } from "@/lib/layered-generations";
import { isNavigable, viewerList } from "@/lib/viewer-navigation";
import { stepViewer } from "@/lib/viewer-step";
import { useViewerPreload } from "@/lib/viewer-media";
import { useStore } from "@/lib/store";
import { cn, thumbUrl, referenceDisplayUrl, inlineMediaUrl } from "@/lib/utils";
import { DEPTH_ENCODER_LABELS, IMAGE_BACKGROUND_LABELS, IMAGE_QUALITY_LABELS } from "@/lib/config";
import {
  supportsFirstFrameContinuation,
  supportsFirstLastFrame,
  supportsVideoReference,
  pickerModels,
  supportsMaskEditing,
  imageUpscaleModels,
} from "@/lib/config";
import { canFinalizeDraft } from "@/lib/seedance-finalization";
import { ConfirmActionDialog } from "./ConfirmActionDialog";
import { useConfirmedAction } from "./useConfirmedAction";
import { regenerateActionKind } from "@/lib/media-action-confirmation";
import { useModalFocus } from "./useModalFocus";
import {
  hasFullscreenMedia,
  settleFullscreenBeforeMediaMutation,
} from "@/lib/fullscreen-guard";

/** Prompt in the details sidebar: minimized by default, hover reveals an
 *  expand cue in the top-right corner (same pattern as the feed). Keyed by
 *  item id upstream so switching items re-collapses. */
function DetailPrompt({ text }) {
  const [expanded, setExpanded] = useState(false);
  const [collapsible, setCollapsible] = useState(
    text.length > 220 || text.split("\n").length > 3
  );
  const textRef = useRef(null);
  const contentId = useId();

  useEffect(() => {
    const element = textRef.current;
    if (!element) return;
    const measure = () => {
      const next = element.scrollHeight > 73;
      setCollapsible(next);
      if (!next) setExpanded(false);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [text]);

  return (
    <motion.div layout className="group/dprompt relative mb-5">
      <motion.div
        id={contentId}
        initial={false}
        animate={{ height: collapsible && !expanded ? "4.5rem" : "auto" }}
        transition={{ duration: 0.28, ease: [0.22, 1, 0.36, 1] }}
        className="overflow-hidden"
      >
        <p
          ref={textRef}
          className="whitespace-pre-wrap pr-8 text-sm leading-6 text-white/80"
        >
          {text}
        </p>
      </motion.div>
      {collapsible && (
        <button
          onClick={() => setExpanded((v) => !v)}
          className="absolute -top-1 right-0 flex items-center gap-1 rounded-md bg-ink-700/95 px-1.5 py-1 text-[10px] font-medium text-white/70 opacity-100 ring-1 ring-line backdrop-blur-sm transition-opacity hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30 sm:opacity-0 sm:group-hover/dprompt:opacity-100 sm:focus-visible:opacity-100"
          aria-expanded={expanded}
          aria-controls={contentId}
          aria-label={expanded ? "Collapse prompt" : "Expand prompt"}
          title={expanded ? "Collapse prompt" : "Show full prompt"}
        >
          {expanded ? (
            <>
              <ChevronUp className="h-3 w-3" /> Collapse
            </>
          ) : (
            <>
              <ChevronDown className="h-3 w-3" /> Expand
            </>
          )}
        </button>
      )}
    </motion.div>
  );
}

function CopyPromptButton({ text }) {
  const [copied, setCopied] = useState(false);

  return (
    <button
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1500);
        } catch {
          // clipboard permission denied or unavailable — no-op
        }
      }}
      className="flex items-center gap-1 rounded-md px-1.5 py-1 text-[10px] font-medium text-white/50 transition hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30"
      aria-label="Copy prompt"
      title="Copy prompt"
    >
      {copied ? (
        <>
          <Check className="h-3 w-3 text-emerald-400" /> Copied
        </>
      ) : (
        <>
          <Copy className="h-3 w-3" /> Copy
        </>
      )}
    </button>
  );
}

/** Original bytes: no `?w=` resize hint, same-origin so `download` is honoured. */
function referenceDownload(src, fallback) {
  const href = inlineMediaUrl(referenceDisplayUrl(src));
  const base = (href || "").split(/[?#]/)[0].split("/").pop() || "";
  let name = fallback;
  try { name = decodeURIComponent(base) || fallback; } catch { /* keep fallback */ }
  return { href, name };
}

function ReferenceDownload({ src, label }) {
  const { href, name } = referenceDownload(src, label);
  if (!href) return null;
  return (
    <a
      href={href}
      download={name}
      title={`Download original ${label.toLowerCase()}`}
      aria-label={`Download original ${label.toLowerCase()}`}
      className="absolute right-1.5 top-1.5 grid h-7 w-7 place-items-center rounded-full bg-black/60 text-white/90 backdrop-blur-sm transition hover:bg-black/80 hover:text-white"
    >
      <Download className="h-3.5 w-3.5" />
    </a>
  );
}

function ReferenceCollage({ images = [], videos: allVideos = [], audios: allAudios = [] }) {
  // asset:// refs with no resolvable URL have nothing to preview or download.
  const videos = allVideos.filter((src) => referenceDisplayUrl(src));
  const audios = allAudios.filter((src) => referenceDisplayUrl(src));
  // Every reference is shown — this panel scrolls (its parent carries
  // overflow-y-auto), so there's no layout reason to truncate. Video and audio
  // references are listed with the images: they were sent to the model too.
  const tile = "group relative overflow-hidden rounded-xl border border-line bg-ink-700 ring-1 ring-white/5 transition hover:border-brand/40 hover:ring-brand/20";
  const layoutClass = images.length === 1 ? "grid-cols-1" : "grid-cols-2";

  return (
    <div className="mb-5">
      {images.length > 0 && (
        <>
          <p className="mb-2 text-xs font-medium uppercase tracking-wide text-muted">Reference images</p>
          <div className={cn("grid gap-2", layoutClass)}>
            {images.map((src, i) => {
              const displaySrc = referenceDisplayUrl(src);
              return (
                <div key={i} className={cn(tile, images.length === 2 && "min-h-24")}>
                  <a href={displaySrc} target="_blank" rel="noreferrer" title="Open reference image" className="block h-full w-full">
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img
                      src={thumbUrl(displaySrc, 320)}
                      alt=""
                      className="h-full w-full object-cover"
                      onError={(e) => {
                        e.currentTarget.style.display = "none";
                      }}
                    />
                  </a>
                  <ReferenceDownload src={src} label={`Reference image ${i + 1}`} />
                </div>
              );
            })}
          </div>
        </>
      )}
      {videos.length > 0 && (
        <>
          <p className={cn("mb-2 text-xs font-medium uppercase tracking-wide text-muted", images.length > 0 && "mt-4")}>Reference videos</p>
          <div className="grid grid-cols-1 gap-2">
            {videos.map((src, i) => (
              <div key={i} data-reference-kind="video" className={tile}>
                <video
                  src={`${referenceDisplayUrl(src)}#t=0.001`}
                  controls
                  muted
                  playsInline
                  preload="metadata"
                  className="block max-h-56 w-full bg-black object-contain"
                />
                <ReferenceDownload src={src} label={`Reference video ${i + 1}`} />
              </div>
            ))}
          </div>
        </>
      )}
      {audios.length > 0 && (
        <>
          <p className={cn("mb-2 text-xs font-medium uppercase tracking-wide text-muted", (images.length > 0 || videos.length > 0) && "mt-4")}>Reference audio</p>
          <div className="grid grid-cols-1 gap-2">
            {audios.map((src, i) => {
              const { name } = referenceDownload(src, `Reference audio ${i + 1}`);
              const label = `Reference audio ${i + 1}`;
              return (
                <div key={i} data-reference-kind="audio" className={cn(tile, "p-2.5 pr-11")}>
                  <p className="mb-1.5 flex items-center gap-1.5 truncate text-xs text-white/70" title={name}>
                    <Music className="h-3.5 w-3.5 shrink-0 text-white/50" />
                    <span className="truncate">{label}</span>
                  </p>
                  <audio src={referenceDisplayUrl(src)} controls preload="metadata" className="h-8 w-full" />
                  <ReferenceDownload src={src} label={`Reference audio ${i + 1}`} />
                </div>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}

export function DetailModal() {
  const maintenance = useMaintenance((s) => s.enabled);
  const isAdmin = useStore((s) => s.currentUser?.role === "admin");
  const reducedMotion = useReducedMotion();
  const activeId = useStore((s) => s.activeId);
  const activeSource = useStore((s) => s.activeSource);
  const items = useStore((s) => s.items);
  const threadItems = useStore((s) => s.threadItems);
  const looseItems = useStore((s) => s.looseItems);
  const rightTab = useStore((s) => s.rightTab);
  const activeProjectId = useStore((s) => s.activeProjectId);
  // search and library filters are not read here: the feed arrives
  // already filtered and ordered by those, so re-deriving them would only
  // create a second, drifting definition of the same list.
  const setActiveId = useStore((s) => s.setActiveId);
  const cloneToComposer = useStore((s) => s.cloneToComposer);
  const regenerateWithSameSeed = useStore((s) => s.regenerateWithSameSeed);
  const continueShot = useStore((s) => s.continueShot);
  const finalizeDraft = useStore((s) => s.finalizeDraft);
  const addReferenceFromUrl = useStore((s) => s.addReferenceFromUrl);
  const addReferenceFromVideo = useStore((s) => s.addReferenceFromVideo);
  const addReferenceVideo = useStore((s) => s.addReferenceVideo);
  const setAsFirstFrame = useStore((s) => s.setAsFirstFrame);
  const setAsLastFrame = useStore((s) => s.setAsLastFrame);
  const setVideoFrameAsFirstFrame = useStore((s) => s.setVideoFrameAsFirstFrame);
  const setVideoFrameAsLastFrame = useStore((s) => s.setVideoFrameAsLastFrame);
  const model = useStore((s) => s.model);
  const availableModelIds = useStore((s) => s.availableModelIds);
  const setMode = useStore((s) => s.setMode);
  const openMaskEditor = useStore((s) => s.openMaskEditor);
  const setUpscalerImage = useStore((s) => s.setUpscalerImage);
  const setUpscalerMedia = useStore((s) => s.setUpscalerMedia);
  const removeItem = useStore((s) => s.removeItem);
  const toggleFavorite = useStore((s) => s.toggleFavorite);
  const toggleFlag = useStore((s) => s.toggleFlag);
  const confirmation = useConfirmedAction();
  const [closing, setClosing] = useState(false);
  const [unplayableUrl, setUnplayableUrl] = useState(null);
  const [pieceSelection, setPieceSelection] = useState(null);
  const portraitAssets = useStore((s) => s.portraits.items);
  const closingRef = useRef(false);
  const dialogRef = useRef(null);
  const openedIdRef = useRef(null);
  const suppressNextNativeFullscreenEscapeRef = useRef(false);
  const escapeCloseTimerRef = useRef(null);

  // `items` is the scope the grid is showing - server-filtered and in the same
  // order the grid renders. Keep the project guard here as a second line of
  // defence so a stale feed/cache response can never make the viewer jump into
  // another project.
  const item =
    (activeSource === "thread" ? threadItems : items).find((i) => i.id === activeId) ||
    items.find((i) => i.id === activeId) ||
    threadItems.find((i) => i.id === activeId) ||
    looseItems.find((i) => i.id === activeId) ||
    null;
  const pieces = generationPieces(item, portraitAssets);
  const selectedPiece = pieces.find((piece) =>
    pieceSelection?.id === item?.id && piece.key === pieceSelection.key
  ) || pieces[0];
  const selectedUrl = selectedPiece?.url || item?.url;
  const download = item ? pieceDownload(item, selectedPiece) : null;
  const actionPiece = selectedPiece ? ` ${selectedPiece.label.toLowerCase()}` : "";
  const navigableItems = useMemo(
    () =>
      items.filter(
        (candidate) =>
          isNavigable(candidate) &&
          (rightTab !== "project" ||
            !activeProjectId ||
            candidate.projectId === activeProjectId)
      ),
    [activeProjectId, items, rightTab]
  );

  // The viewer walks the list of the surface it was opened from, in the order
  // that surface shows it: the grid's own scope (folder, Unsorted, search,
  // filter...) or the chat thread. A grid opened viewer stops navigating if the
  // grid has since moved to another scope, rather than reaching into it.
  const viewerItems = useMemo(
    () => (activeSource === "feed" ? navigableItems : viewerList(activeSource, { threadItems })),
    [activeSource, navigableItems, threadItems]
  );
  // Direction of the last press decides which side gets its media warmed first.
  const stepRef = useRef({ busy: false, direction: 1 });
  useViewerPreload(viewerItems, item?.id ?? null, stepRef.current.direction);

  useEffect(() => {
    if (!activeId) return;
    if (escapeCloseTimerRef.current) {
      window.clearTimeout(escapeCloseTimerRef.current);
      escapeCloseTimerRef.current = null;
    }
    closingRef.current = false;
    setClosing(false);
    return () => {
      if (escapeCloseTimerRef.current) {
        window.clearTimeout(escapeCloseTimerRef.current);
        escapeCloseTimerRef.current = null;
      }
    };
  }, [activeId]);

  useEffect(() => {
    const video = document.querySelector("[data-detail-video]");
    if (!video) return undefined;
    const onBeginFullscreen = () => {
      suppressNextNativeFullscreenEscapeRef.current = true;
    };
    const onEndFullscreen = () => {
      // Safari can deliver the Escape key to the page after it has already
      // flipped webkitDisplayingFullscreen to false but before the native
      // transition has handed control back. The next page-level Escape is the
      // replay of that native action and is consumed exactly once below.
      suppressNextNativeFullscreenEscapeRef.current = true;
    };
    video.addEventListener("webkitbeginfullscreen", onBeginFullscreen);
    video.addEventListener("webkitendfullscreen", onEndFullscreen);
    return () => {
      suppressNextNativeFullscreenEscapeRef.current = false;
      video.removeEventListener("webkitbeginfullscreen", onBeginFullscreen);
      video.removeEventListener("webkitendfullscreen", onEndFullscreen);
    };
  }, [item?.id]);

  // Never unmount a native-fullscreen video until the browser has completed
  // its exit paints. The old workaround returned after exitFullscreen(), so
  // one Escape merely exited fullscreen and a close during that transition
  // could still leave Chrome's page hit-testing wedged until reload.
  const closeModal = useCallback(async () => {
    if (closingRef.current) return;
    closingRef.current = true;
    setClosing(true);
    try {
      await settleFullscreenBeforeMediaMutation();
      // Safari may pause React's queued work after returning from native video
      // fullscreen. The media is now conclusively out of fullscreen, so commit
      // this single teardown synchronously instead of leaving a dead viewer
      // mounted until some unrelated interaction wakes the scheduler.
      flushSync(() => setActiveId(null));
    } catch {
      // Keep the viewer mounted when the browser refuses to leave fullscreen;
      // removing the active media in this state is what wedges page input.
      closingRef.current = false;
      setClosing(false);
    }
  }, [setActiveId]);

  // Opening and closing are keyed on the viewer being open, not on which item
  // it shows; closing returns focus to the card of the item last viewed.
  if (item) openedIdRef.current = item.id;
  useModalFocus(dialogRef, {
    open: Boolean(item),
    returnFocusEl: () => document.querySelector(`[data-asset-card-id="${openedIdRef.current}"] [data-card-open]`),
  });

  useEffect(() => {
    if (!item) return;
    const onKeyDown = (event) => {
      if (confirmation.dialogProps.open) return;
      if (event.key === "Escape") {
        // Native fullscreen owns the first Escape. Starting closeModal while
        // Safari is still handing the video back to the page can freeze its
        // scheduled paint/timer work forever, leaving the viewer mounted with
        // pointer-events disabled. Once fullscreen has exited, a second Escape
        // (or the visible close button) performs the normal guarded teardown.
        if (hasFullscreenMedia()) return;
        if (suppressNextNativeFullscreenEscapeRef.current) {
          suppressNextNativeFullscreenEscapeRef.current = false;
          return;
        }
        if (item.kind === "video" || item.kind === "depth") {
          if (escapeCloseTimerRef.current) return;
          // Safari may already report native fullscreen as false while the
          // same Escape is still transferring control back to the page. Defer
          // video teardown until that handoff has finished, then recheck.
          escapeCloseTimerRef.current = window.setTimeout(() => {
            escapeCloseTimerRef.current = null;
            if (!hasFullscreenMedia()) {
              void closeModal();
            }
          }, 400);
          return;
        }
        void closeModal();
        return;
      }
      if (
        event.target instanceof HTMLInputElement ||
        event.target instanceof HTMLTextAreaElement ||
        event.target instanceof HTMLSelectElement
      ) {
        return;
      }

      const isVertical = event.key === "ArrowUp" || event.key === "ArrowDown";
      const isHorizontal = event.key === "ArrowLeft" || event.key === "ArrowRight";
      if (!isVertical && !isHorizontal) return;
      // While a video is fullscreen, arrow keys belong to its native controls.
      // Swapping the active item here would unmount the fullscreen element.
      if (hasFullscreenMedia()) return;
      const delta = event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1 : 1;

      if (useStore.getState().activeSource === "single") return;
      event.preventDefault();
      if (stepRef.current.busy) return;
      stepRef.current.busy = true;
      stepRef.current.direction = delta;
      void stepViewer(event.key).finally(() => {
        stepRef.current.busy = false;
      });
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [closeModal, confirmation.dialogProps.open, item]);

  return (
    <>
      {item && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          transition={{ duration: 0.2 }}
          className={cn(
            "fixed inset-0 z-[60] flex items-stretch justify-center bg-black/80 backdrop-blur-md",
            closing && "pointer-events-none"
          )}
          onClick={() => void closeModal()}
        >
          <motion.div
            initial={reducedMotion ? false : { opacity: 0, scale: 0.96, y: 12 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            transition={{ duration: reducedMotion ? 0 : 0.18 }}
            onClick={(e) => e.stopPropagation()}
            ref={dialogRef}
            role="dialog"
            aria-modal="true"
            aria-label={`Generation ${item.filename || String(item.prompt || "").slice(0, 80) || "viewer"}`}
            tabIndex={-1}
            className="relative flex h-full w-full flex-col outline-none lg:flex-row"
          >
            {/* media stage */}
            <div className="relative flex min-h-0 min-w-0 flex-1 items-center justify-center p-4 sm:p-8">
              <button
                onClick={() => void closeModal()}
                aria-label="Close viewer"
                className="absolute left-4 top-4 z-10 grid h-10 w-10 place-items-center rounded-full bg-white/10 text-white/90 backdrop-blur hover:bg-white/20"
              >
                <X className="h-5 w-5" />
              </button>

              <div className={cn("relative h-full min-h-0 w-full max-w-5xl overflow-hidden rounded-2xl bg-black ring-1 ring-white/10", pieces.length > 0 && "layer-checkerboard")}>
                <ViewerMedia
                  item={selectedPiece ? { ...item, url: selectedUrl, prompt: `${selectedPiece.label}: ${item.prompt}` } : item}
                  source={activeSource}
                  unplayableUrl={unplayableUrl}
                  onUnplayable={setUnplayableUrl}
                  transparent={Boolean(selectedPiece)}
                />
                {selectedPiece && <p className="pointer-events-none absolute bottom-3 left-3 rounded-lg bg-black/80 px-3 py-1 text-xs text-white">{selectedPiece.label}{selectedPiece.key === "source" ? " (original input)" : ""}</p>}
              </div>
            </div>

            {/* info panel */}
            <aside className="flex max-h-[52dvh] min-h-0 w-full shrink-0 flex-col overflow-hidden border-t border-line bg-ink-850 lg:max-h-none lg:w-[clamp(20rem,25vw,24rem)] lg:border-l lg:border-t-0">
              <div className="scroll-thin flex flex-1 flex-col overflow-y-auto p-5 pb-6">
              <div className="mb-4 flex items-center gap-2">
                <div className="grid h-8 w-8 place-items-center rounded-lg bg-gradient-to-br from-brand/30 to-accent/10 ring-1 ring-brand/30">
                  {item.kind === "image" ? (
                    <Sparkles className="h-4 w-4 text-brand" />
                  ) : item.kind === "depth" ? (
                    <Layers className="h-4 w-4 text-brand" />
                  ) : (
                    <Play className="h-4 w-4 text-brand" />
                  )}
                </div>
                <div>
                  <p className="text-sm font-semibold text-white">{item.model}</p>
                  <p className="text-xs capitalize text-white/45">{layeredResultLabel(pieces) || `${item.kind} generation`}</p>
                </div>
                <button
                  disabled={maintenance}
                  onClick={() => toggleFlag(item.id)}
                  className={cn(
                    "ml-auto grid h-8 w-8 place-items-center rounded-lg border transition",
                    item.flagged
                      ? "border-red-400/35 bg-red-500/15 text-red-300"
                      : "border-line bg-ink-700 text-white/55 hover:text-white"
                  )}
                  aria-label={
                    item.flagged
                      ? "Unflag this generation"
                      : "Flag this generation for quality review"
                  }
                  title={
                    item.flagged
                      ? item.flagReason
                        ? `Flagged: ${item.flagReason}`
                        : "Flagged — click to unflag"
                      : "Flag this generation for quality review"
                  }
                >
                  <Flag className={cn("h-4 w-4", item.flagged && "fill-current")} />
                </button>
                <button
                  disabled={maintenance}
                  onClick={() => toggleFavorite(item.id)}
                  className={cn(
                    "grid h-8 w-8 place-items-center rounded-lg border transition",
                    item.isFavorite
                      ? "border-amber-300/35 bg-amber-400/15 text-amber-300"
                      : "border-line bg-ink-700 text-white/55 hover:text-white"
                  )}
                  aria-label={
                    item.isFavorite ? "Remove from favourites" : "Add to favourites"
                  }
                  title={item.isFavorite ? "Remove from favourites" : "Add to favourites"}
                >
                  <Star
                    className={cn("h-4 w-4", item.isFavorite && "fill-current")}
                  />
                </button>
              </div>
              {item.flagged && (
                <div className="mb-5 rounded-lg border border-red-400/25 bg-red-500/10 px-3 py-2">
                  <p className="flex items-center gap-1.5 text-xs font-medium text-red-300">
                    <Flag className="h-3 w-3 fill-current" /> Flagged for review
                  </p>
                  {item.flagReason && (
                    <p className="mt-1 text-xs text-red-200/80">{item.flagReason}</p>
                  )}
                </div>
              )}

              <ImageThread key={`image-thread-${item.id}`} item={item} />
              <GenerationResultDetails item={item} />
              <p className="mb-2 text-xs font-medium uppercase tracking-wide text-muted">
                Parameters
              </p>
              <div className="mb-6 grid grid-cols-2 gap-2">
                <Param label="Aspect" value={item.aspectRatio} />
                {item.kind === "depth" ? (
                  <>
                    {item.resolution && (
                      <Param
                        label="Quality"
                        value={DEPTH_ENCODER_LABELS[item.resolution]?.label ?? item.resolution}
                      />
                    )}
                    {item.trackCharacters && (
                      <Param label="Character tracking" value="On" />
                    )}
                  </>
                ) : (
                  item.resolution && <Param label="Resolution" value={item.resolution} />
                )}
                {item.duration && <Param label="Duration" value={`${item.duration}s`} />}
                <Param label="Model" value={item.model} icon={<Box className="h-3.5 w-3.5" />} />
                {item.seed != null && <Param label="Seed" value={item.seed} />}
                {item.draftMode != null && (
                  <Param label="Render" value={item.draftMode ? "Draft" : "Final"} />
                )}
                {item.bitrateMode != null && (
                  <Param
                    label="Bitrate"
                    value={item.bitrateMode === "standard" ? "Low" : "High"}
                  />
                )}
                {IMAGE_QUALITY_LABELS[item.imageQuality] && (
                  <Param label="Quality" value={IMAGE_QUALITY_LABELS[item.imageQuality]} />
                )}
                {IMAGE_BACKGROUND_LABELS[item.imageBackground] && (
                  <Param label="Background" value={IMAGE_BACKGROUND_LABELS[item.imageBackground]} />
                )}
              </div>

              {pieces.length > 0 && (
                <LayerPicker pieces={pieces} selectedKey={selectedPiece.key}
                  onSelect={(key) => setPieceSelection({ id: item.id, key })} />
              )}

              {(item.referenceImages?.length > 0 || item.referenceVideos?.length > 0 || item.referenceAudios?.length > 0) && (
                <ReferenceCollage images={item.referenceImages} videos={item.referenceVideos} audios={item.referenceAudios} />
              )}

              <div className="mb-1 flex items-center justify-between">
                <p className="text-xs font-medium uppercase tracking-wide text-muted">
                  Prompt
                </p>
                <CopyPromptButton text={item.prompt} />
              </div>
              <GenerationFolderCue item={item} /><GenerationTimestamp timestamp={item.createdAt} />
              <DetailPrompt key={item.id} text={item.prompt} />
              </div>

              {/* sticky bottom actions */}
              <div className="flex flex-col gap-2 p-5 pt-2 border-t border-white/5 bg-ink-850/95 backdrop-blur z-10 shadow-[0_-10px_20px_rgba(0,0,0,0.2)]">
                {selectedPiece && <p className="text-center text-xs text-white/60">Actions use: {selectedPiece.label}{selectedPiece.key === "source" ? " (original input)" : ""}</p>}
                {canFinalizeDraft(item) && (
                  <>
                  <button disabled={maintenance}
                    onClick={() => {
                      confirmation.ask("finalizeDraft", async () => {
                        const result = await finalizeDraft(item.id);
                        if (result === false || result?.ok === false) return result;
                        setActiveId(null);
                        return true;
                      });
                    }}
                    className="flex items-center justify-center gap-2 rounded-xl border border-emerald-400/40 bg-emerald-400/15 py-2.5 text-sm font-semibold text-emerald-300 hover:bg-emerald-400/25"
                  >
                    <BadgeCheck className="h-4 w-4" /> Generate 1080p final
                  </button>
                  <button disabled={maintenance}
                    onClick={() => confirmation.ask("finalizeDraft4k", async () => {
                      const result = await finalizeDraft(item.id, "4k");
                      if (result === false || result?.ok === false) return result;
                      setActiveId(null);
                      return true;
                    })}
                    className="flex items-center justify-center gap-2 rounded-xl border border-emerald-400/40 py-2.5 text-sm font-semibold text-emerald-300 hover:bg-emerald-400/15"
                  >
                    <BadgeCheck className="h-4 w-4" /> Generate 4K final
                  </button>
                  </>
                )}
                {item.kind === "image" && item.url && (
                  <>
                    <button
                      onClick={() => {
                        addReferenceFromUrl(selectedUrl);
                        setMode("image");
                        setActiveId(null);
                      }}
                      className="flex items-center justify-center gap-2 rounded-xl border border-brand/40 bg-brand/15 py-2.5 text-sm font-semibold text-brand hover:bg-brand/25"
                      title={`Add this${actionPiece || " image"} as a reference`}
                    >
                      <ImagePlus className="h-4 w-4" /> Use{actionPiece} as reference
                    </button>
                    {(pickerModels(availableModelIds, "image").some((m) => supportsMaskEditing(m.name)) || imageUpscaleModels(availableModelIds).length > 0) && (
                      <div className="grid grid-cols-2 gap-2">
                        {pickerModels(availableModelIds, "image").some((m) => supportsMaskEditing(m.name)) && (
                          <button
                            disabled={maintenance}
                            onClick={() => openMaskEditor({ url: selectedUrl, onApplied: () => setActiveId(null) })}
                            className="flex items-center justify-center gap-1.5 rounded-xl border border-line bg-white/[0.06] py-2 text-xs font-semibold text-white/85 hover:bg-white/[0.1]"
                            title={`Paint or upload an edit mask on this${actionPiece || " image"}`}
                          >
                            <Paintbrush className="h-3.5 w-3.5 text-brand" /> Edit with mask
                          </button>
                        )}
                        {imageUpscaleModels(availableModelIds).length > 0 && (
                          <button
                            disabled={maintenance}
                            onClick={() => {
                              setUpscalerMedia("image");
                              setUpscalerImage({
                                url: selectedUrl,
                                name: item.prompt ? item.prompt.slice(0, 50) : "Upscale source",
                                aspectRatio: item.aspectRatio,
                              });
                              setMode("upscale");
                              setActiveId(null);
                            }}
                            className="flex items-center justify-center gap-1.5 rounded-xl border border-line bg-white/[0.06] py-2 text-xs font-semibold text-white/85 hover:bg-white/[0.1]"
                            title={`Upscale this${actionPiece || " image"}`}
                          >
                            <Maximize2 className="h-3.5 w-3.5 text-brand" /> Upscale
                          </button>
                        )}
                      </div>
                    )}
                    <div className="grid grid-cols-2 gap-2">
                      <button
                        onClick={async () => {
                          await setAsFirstFrame(selectedUrl);
                          setActiveId(null);
                        }}
                        className="flex items-center justify-center gap-1.5 rounded-xl border border-line bg-white/[0.06] py-2 text-xs font-semibold text-white/85 hover:bg-white/[0.1]"
                        title={`Set this${actionPiece || " image"} as the first frame for video generation`}
                      >
                        <Play className="h-3.5 w-3.5 text-brand" /> Use as first frame
                      </button>
                      <button
                        onClick={async () => {
                          await setAsLastFrame(selectedUrl);
                          setActiveId(null);
                        }}
                        className="flex items-center justify-center gap-1.5 rounded-xl border border-line bg-white/[0.06] py-2 text-xs font-semibold text-white/85 hover:bg-white/[0.1]"
                        title={`Set this${actionPiece || " image"} as the optional last frame for video generation`}
                      >
                        <Flag className="h-3.5 w-3.5 text-amber-400" /> Use as last frame
                      </button>
                    </div>
                  </>
                )}
                {/* Videos get the same affordance via a still frame. No
                    provider here accepts a video as input, but the frame the
                    user is currently paused on is an ordinary image reference,
                    which every model does accept — so this is how a clip feeds
                    back into the next generation. */}
                {item.kind === "video" && item.url && (
                  <>
                    <button disabled={maintenance}
                      onClick={() => {
                        const video = document.querySelector(
                          "[data-detail-video]"
                        );
                        // Take the frame the user is actually looking at; fall
                        // back to the library default if the element is gone.
                        addReferenceFromVideo(item.url, video?.currentTime);
                        setActiveId(null);
                      }}
                      className="flex items-center justify-center gap-2 rounded-xl border border-brand/40 bg-brand/15 py-2.5 text-sm font-semibold text-brand hover:bg-brand/25"
                      title="Grab the current frame and add it to the composer as a reference image"
                    >
                      <ImagePlus className="h-4 w-4" /> Use this frame as reference
                    </button>
                    {(supportsFirstLastFrame(item.model) || supportsFirstLastFrame(model)) && (
                      <div className="grid grid-cols-2 gap-2">
                        <button
                          onClick={async () => {
                            const video = document.querySelector("[data-detail-video]");
                            await setVideoFrameAsFirstFrame(item.url, video?.currentTime);
                            setActiveId(null);
                          }}
                          className="flex items-center justify-center gap-1.5 rounded-xl border border-line bg-white/[0.06] py-2 text-xs font-semibold text-white/85 hover:bg-white/[0.1]"
                          title="Use the current paused video frame as the first frame for video generation"
                        >
                          <Play className="h-3.5 w-3.5 text-brand" /> First frame
                        </button>
                        <button
                          onClick={async () => {
                            const video = document.querySelector("[data-detail-video]");
                            await setVideoFrameAsLastFrame(item.url, video?.currentTime);
                            setActiveId(null);
                          }}
                          className="flex items-center justify-center gap-1.5 rounded-xl border border-line bg-white/[0.06] py-2 text-xs font-semibold text-white/85 hover:bg-white/[0.1]"
                          title="Use the current paused video frame as the last frame for video generation"
                        >
                          <Flag className="h-3.5 w-3.5 text-amber-400" /> Last frame
                        </button>
                      </div>
                    )}
                  </>
                )}
                {/* Multi-shot chaining (Phase 3.3) — extracts the LAST frame
                    (not "the frame you're paused on", unlike the button
                    above) and submits it as the next generation's starting
                    frame, so a sequence of shots can flow continuously.
                    Gated on the ITEM's own model, not the composer's current
                    one — continueShot switches the composer to item.model
                    itself, so the button's availability should track what
                    the source clip can actually continue from. */}
                {item.kind === "video" &&
                  item.url &&
                  supportsFirstFrameContinuation(item.model) && (
                    <button
                      onClick={() => {
                        confirmation.ask("continueShot", async () => {
                          const result = await continueShot(item.id);
                          if (result === false || result?.ok === false) return result;
                          setActiveId(null);
                          return true;
                        });
                      }}
                      className="flex items-center justify-center gap-2 rounded-xl border border-brand/40 bg-brand/15 py-2.5 text-sm font-semibold text-brand hover:bg-brand/25"
                      title="Start a new video from this clip's last frame — write what happens next"
                    >
                      <SkipForward className="h-4 w-4" /> Continue this shot
                    </button>
                  )}
                {/* True video-to-video, BytePlus only. Gated on the model the
                    composer is set to, because it is the only one with a
                    reference_video field — offering it otherwise would attach a
                    clip that the provider silently ignores. */}
                {item.kind === "video" && item.url && supportsVideoReference(model) && (
                  <button
                    onClick={() => {
                      addReferenceVideo(item.url);
                      setMode("video");
                      setActiveId(null);
                    }}
                    className="flex items-center justify-center gap-2 rounded-xl border border-line bg-white/[0.06] py-2.5 text-sm font-semibold text-white/85 hover:bg-white/[0.1]"
                    title="Use this whole clip as a video reference (Seedance 2.0 video-to-video)"
                  >
                    <Clapperboard className="h-4 w-4" /> Use clip as video reference
                  </button>
                )}
                <button
                  onClick={() => {
                    confirmation.ask("cloneToComposer", async () => {
                      const result = await cloneToComposer(item.id);
                      if (result === false || result?.ok === false) return result;
                      setActiveId(null);
                      return true;
                    });
                  }}
                  className="flex items-center justify-center gap-2 rounded-xl bg-gradient-to-r from-brand to-accent py-2.5 text-sm font-semibold text-ink-900 shadow-glow hover:brightness-110"
                >
                  <Copy className="h-4 w-4" /> Clone &amp; try
                </button>
                {/* Only offered when this row actually carries a seed —
                    config.supportsSeed models only (Nano Banana Pro, native
                    BytePlus Seedance), and only rows generated after Phase
                    3.1 shipped. Distinct from Clone & try: this pins the
                    ORIGINAL seed rather than starting a fresh render, so the
                    two buttons produce deliberately different results. */}
                {item.seed != null && (
                  <button disabled={maintenance}
                    onClick={() => {
                      confirmation.ask(regenerateActionKind(item, "regenerateWithSameSeed"), async () => {
                        const result = await regenerateWithSameSeed(item.id);
                        if (result === false || result?.ok === false) return result;
                        setActiveId(null);
                        return true;
                      });
                    }}
                    className="flex items-center justify-center gap-2 rounded-xl border border-line bg-white/[0.06] py-2.5 text-sm font-semibold text-white/85 hover:bg-white/[0.1]"
                    title={`Regenerate using the same seed (${item.seed}) for a reproducible result`}
                  >
                    <RefreshCw className="h-4 w-4" /> Regenerate (same seed)
                  </button>
                )}
                <div className="flex gap-2">
                  {item.url && (
                    <a
                      href={download.url}
                      download={download.filename}
                      title={selectedPiece ? `Download original ${selectedPiece.label.toLowerCase()}` : item.filename ? `Download ${item.filename}` : "Download"}
                      className="flex flex-1 items-center justify-center gap-2 rounded-xl border border-line bg-ink-700 py-2.5 text-sm text-white/80 hover:text-white"
                    >
                      <Download className="h-4 w-4" /> Download{actionPiece}
                    </a>
                  )}
                  {isAdmin && (
                  <button
                    disabled={maintenance || item.status === "queued" || item.status === "running"}
                    title={item.status === "queued" || item.status === "running" ? "Still rendering — delete after it finishes" : "Delete"}
                    onClick={() => {
                      confirmation.ask("deleteGeneration", async () => {
                        const result = await removeItem(item.id);
                        if (result === false || result?.ok === false) return result;
                        setActiveId(null);
                        return true;
                      });
                    }}
                    className="flex items-center justify-center gap-2 rounded-xl border border-line bg-ink-700 px-4 py-2.5 text-sm text-red-300/80 hover:bg-red-500/10 hover:text-red-300 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                  )}
                </div>
              </div>
            </aside>
          </motion.div>
        </motion.div>
      )}
      <ConfirmActionDialog {...confirmation.dialogProps} />
    </>
  );
}

function Param({
  label,
  value,
  icon,
}

) {
  return (
    <div className="rounded-lg border border-line bg-ink-800 px-3 py-2">
      <p className="text-[10px] uppercase tracking-wide text-muted">{label}</p>
      <p className="mt-0.5 flex items-start gap-1.5 text-sm text-white/85">
        {icon && <span className="flex h-5 shrink-0 items-center">{icon}</span>}
        <span className="min-w-0 break-words">{value}</span>
      </p>
    </div>
  );
}
