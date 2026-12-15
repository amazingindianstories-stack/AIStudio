"use client";
import { useMaintenance } from "@/lib/maintenance-client";

import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "framer-motion";
import {
  Play,
  AlertCircle,
  ChevronsDown,
  ChevronDown,
  ChevronUp,
  Sparkles,
  Layers,
  Maximize2,
  Copy,
  Star,
  Download,
  RefreshCw,
  Pencil,
  Video,
} from "lucide-react";
import { useStore } from "@/lib/store";
import { ChatScopeBar } from "./ChatScopeBar";
import { ConfirmActionDialog } from "./ConfirmActionDialog";
import { GenerationFolderCue, GenerationName, GenerationTimestamp, MissingMediaTile } from "./MediaCard";
import { GenerationStatus, waitingNote } from "./GenerationStatus";
import { VideoFallback } from "./VideoFallback";
import { useConfirmedAction } from "./useConfirmedAction";
import { regenerateActionKind } from "@/lib/media-action-confirmation";
import { aspectMaxWidth, aspectToPadding, cn, thumbUrl, generationDownloadUrl } from "@/lib/utils";
import { LayeredCardPreview } from "./LayeredImage";
import { generationPieces } from "@/lib/layered-generations";
import { setAssetDragData } from "@/lib/asset-drag-contract";
import { useNearViewport } from "@/lib/use-near-viewport";

// Feed images render inside a max-w-3xl (768px) column; cap requests well
// under typical multi-megapixel originals while staying sharp at ~2x DPR.
const FEED_THUMB_WIDTH = 1200;

export function ConversationPanel() {
  // The thread has its own server-scoped pool rather than filtering the right
  // panel's feed. It used to read the shared `items` window, which meant the
  // chat for an older project rendered empty until the user had scrolled the
  // asset panel far enough back to page those rows in — and browsing to another
  // project's assets emptied the conversation you were in the middle of.
  const threadItems = useStore((s) => s.threadItems);
  const loading = useStore((s) => s.threadLoading);
  const mode = useStore((s) => s.mode);
  const activeProjectId = useStore((s) => s.activeProjectId);
  const activeFolderId = useStore((s) => s.activeFolderId);
  const scrollRef = useRef(null);
  const [showJump, setShowJump] = useState(false);

  // The store fetches the open folder's thread. Chronological, newest at the bottom.
  const feed = useMemo(() => [...threadItems].reverse(), [threadItems]);

  const scrollToBottom = useCallback((smooth = true) => {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
  }, []);

  useEffect(() => {
    scrollToBottom(false);
  }, [loading, scrollToBottom]);

  const newestId = threadItems[0]?.id;
  useEffect(() => {
    scrollToBottom(true);
  }, [newestId, activeProjectId, activeFolderId, scrollToBottom]);

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    setShowJump(dist > 240);
  };

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      {/* Renders only while the assets panel is collapsed — see ChatScopeBar. */}
      <ChatScopeBar />
      <div
        ref={scrollRef}
        onScroll={onScroll}
        className="scroll-thin flex-1 overflow-y-auto px-4 py-6 sm:px-8"
      >
        {!loading && feed.length === 0 ? (
          <EmptyFeed mode={mode} />
        ) : (
          <div className="mx-auto flex max-w-3xl flex-col gap-12">
            <AnimatePresence initial={false}>
              {feed.map((item, i) => (
                <FeedBlock key={item.id} item={item} index={i + 1} />
              ))}
            </AnimatePresence>
          </div>
        )}
      </div>

      <AnimatePresence>
        {showJump && (
          <motion.button
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 8 }}
            onClick={() => scrollToBottom(true)}
            className="absolute bottom-4 left-1/2 z-20 flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-line bg-ink-700/90 px-3.5 py-1.5 text-xs text-white/80 shadow-pop backdrop-blur-md hover:text-white"
          >
            Back to Bottom <ChevronsDown className="h-3.5 w-3.5" />
          </motion.button>
        )}
      </AnimatePresence>
    </div>
  );
}

/** Sent prompts render minimized (2 lines); hovering reveals an expand cue in
 *  the top-right corner. Short single-line prompts skip the machinery. */
function PromptText({ text }) {
  const [expanded, setExpanded] = useState(false);
  const [collapsible, setCollapsible] = useState(
    text.length > 180 || text.includes("\n")
  );
  const textRef = useRef(null);
  const contentId = useId();

  useEffect(() => {
    const element = textRef.current;
    if (!element) return;
    const measure = () => {
      const next = element.scrollHeight > 49;
      setCollapsible(next);
      if (!next) setExpanded(false);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [text]);

  return (
    <motion.div layout className="group/prompt relative max-w-3xl">
      <motion.div
        id={contentId}
        initial={false}
        animate={{ height: collapsible && !expanded ? "3rem" : "auto" }}
        transition={{ duration: 0.28, ease: [0.22, 1, 0.36, 1] }}
        className="overflow-hidden"
      >
        <p
          ref={textRef}
          className="whitespace-pre-wrap pr-8 text-[15px] leading-6 text-white/85"
        >
          {text}
        </p>
      </motion.div>
      {collapsible && (
        <button
          onClick={() => setExpanded((v) => !v)}
          className="absolute -top-1 right-0 flex items-center gap-1 rounded-md bg-ink-700/95 px-1.5 py-1 text-[10px] font-medium text-white/70 opacity-100 ring-1 ring-line backdrop-blur-sm transition-opacity hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30 sm:opacity-0 sm:group-hover/prompt:opacity-100 sm:focus-visible:opacity-100"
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

export function FeedBlock({ item, index }) {
  const layered = generationPieces(item).length > 0;
  const maintenance = useMaintenance((s) => s.enabled);
  const setActiveId = useStore((s) => s.setActiveId);
  const cloneToComposer = useStore((s) => s.cloneToComposer);
  const toggleFavorite = useStore((s) => s.toggleFavorite);
  const regenerate = useStore((s) => s.regenerate);
  const confirmation = useConfirmedAction();
  const [undecodable, setUndecodable] = useState(false);
  const isUpscale = item.model?.toLowerCase().includes("magnific") || item.model?.toLowerCase().includes("upscaler");
  const label = isUpscale ? "Upscale" : item.kind === "image" ? "Image" : "Video";
  const pending = item.status === "running" || item.status === "queued";
  const succeeded = item.status === "succeeded";
  const missing = succeeded && Boolean(item.mediaMissingAt);
  const done = succeeded && !missing;
  // A video with a stored poster paints it and fetches nothing until played. One without (not backfilled yet)
  // loads metadata only, so the browser paints its first frame, and only near the viewport: a thread can hold
  // dozens of clips and each mounted <video> holds a connection and a decoder.
  const frameRef = useRef(null);
  const nearViewport = useNearViewport(frameRef);
  // Latched: unmounting a clip the artist is watching would stop playback and lose its position.
  const [wasNearViewport, setWasNearViewport] = useState(false);
  if (nearViewport && !wasNearViewport) setWasNearViewport(true);
  const hasPoster = Boolean(item.poster);

  return (
    <>
    <motion.div
      data-generation-id={item.id}
      initial={{ opacity: 0, y: 18 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ type: "spring", stiffness: 240, damping: 26 }}
      className="flex flex-col gap-3"
    >
      <span className="inline-flex w-fit items-center gap-1.5 rounded-md bg-ink-700 px-2 py-1 text-xs font-medium text-white/70 ring-1 ring-line">
        {item.kind === "image" ? (
          <Sparkles className="h-3.5 w-3.5 text-brand" />
        ) : (
          <Play className="h-3.5 w-3.5 text-brand" />
        )}
        {label} {index}
      </span>

      <div className="flex min-w-0 items-center justify-between gap-2">
        <GenerationFolderCue item={item} />
        <GenerationTimestamp timestamp={item.createdAt} />
      </div>
      <PromptText text={item.prompt} />

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted">
        <Meta icon={<Layers className="h-3.5 w-3.5" />}>{item.model}</Meta>
        <Meta>Proportion {item.aspectRatio}</Meta>
        {item.resolution && <Meta>Resolution {item.resolution}</Meta>}
        {item.duration && <Meta>Duration {item.duration}s</Meta>}
      </div>

      <div
        onClick={() => done && setActiveId(item.id, "thread")}
        draggable={done && Boolean(item.url)}
        onDragStart={(e) => {
          setAssetDragData(e.dataTransfer, [item], item);
          e.dataTransfer.setData("text/itemId", item.id);
          e.dataTransfer.setData("text/plain", item.url || "");
          e.dataTransfer.effectAllowed = "copy";
          useStore.getState().setDraggedAssets({ items: [item], ids: [item.id], primaryItem: item });
        }}
        onDragEnd={() => {
          useStore.getState().clearDraggedAssets();
        }}
        // Without the cap, a 9:16 result is 177% of the column's width — around
        // 1370px tall in a ~770px column — so the thread showed a slice of the
        // image and the user had to scroll a screen and a half past every one.
        // Capping the width bounds the height at every ratio without cropping;
        // the frame now hugs the image instead of the column, hence mx-auto.
        style={{ maxWidth: aspectMaxWidth(item.aspectRatio) }}
        className={cn(
          "chat-media group/media relative mx-auto w-full overflow-hidden rounded-2xl bg-ink-800 ring-1 ring-line shadow-xl transition-shadow duration-300 hover:ring-white/20 hover:shadow-[0_0_40px_rgba(255,255,255,0.05)] focus-within:ring-white/25",
          done && "cursor-pointer cursor-grab active:cursor-grabbing"
        )}
      >
        <div ref={frameRef} style={{ paddingBottom: aspectToPadding(item.aspectRatio) }} className="relative w-full">
          <GenerationName item={item} numberOnly={false} className="generation-name-overlay chat-generation-name z-20" />
          {done && layered && <LayeredCardPreview item={item} />}
          {done && item.kind === "image" && item.url && !layered && (
            <img
              src={thumbUrl(item.url, FEED_THUMB_WIDTH)}
              alt={item.prompt}
              loading="lazy"
              decoding="async"
              className="absolute inset-0 h-full w-full object-cover"
            />
          )}
          {done && item.kind === "video" && (
            undecodable ? (
              <VideoFallback
                href={generationDownloadUrl(item.id)}
                filename={item.filename}
                className="absolute inset-0 bg-ink-800"
              />
            ) : (
              <>
                {!hasPoster && (
                  // Stays visible until the first frame decodes, and for good if it never does.
                  <div data-video-placeholder className="absolute inset-0 grid place-items-center bg-ink-800">
                    <Video className="h-6 w-6 text-white/20" />
                  </div>
                )}
                {(hasPoster || wasNearViewport) && (
                  <video
                    // #t makes browsers that stop at metadata (iOS Safari) still decode and paint the first frame.
                    src={hasPoster ? item.url : `${item.url}#t=0.001`}
                    poster={thumbUrl(item.poster, FEED_THUMB_WIDTH)}
                    controls
                    playsInline
                    preload={hasPoster ? "none" : "metadata"}
                    // A MOV master this browser cannot decode would otherwise stay
                    // a dead black player; the original remains the download.
                    onError={() => setUndecodable(true)}
                    className={cn("absolute inset-0 h-full w-full object-contain", hasPoster && "bg-black")}
                  />
                )}
              </>
            )
          )}

          {missing && <MissingMediaTile item={item} />}

          {pending && (
            <GenerationStatus status={item.status} note={waitingNote(item)} className="absolute inset-0" />
          )}

          {["failed", "cancelled"].includes(item.status) && (
            <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 bg-red-950/30 p-6 text-center">
              <AlertCircle className="h-7 w-7 text-red-400" />
              <span className="text-sm text-red-200/80">{item.status === "cancelled" ? "Cancelled" : item.error}</span>
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  confirmation.ask("cloneToComposer", () => cloneToComposer(item.id));
                }}
                className="mt-1 flex items-center gap-1.5 rounded-lg bg-brand/20 px-3 py-1.5 text-xs font-semibold text-brand transition hover:bg-brand/30"
                title="Restore this prompt, settings and references into the composer"
              >
                <Copy className="h-3.5 w-3.5" /> Clone &amp; try
              </button>
            </div>
          )}

          {succeeded && (
            <div className="chat-generation-actions absolute right-2.5 top-2.5 z-20 flex gap-1.5 opacity-0 transition group-hover/media:opacity-100 group-focus-within/media:opacity-100">
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  toggleFavorite(item.id);
                }}
                className={cn(
                  "grid h-8 w-8 place-items-center rounded-lg bg-black/55 text-white/85 backdrop-blur-sm transition hover:bg-white/15 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/35",
                  item.isFavorite && "text-amber-300 hover:text-amber-200"
                )}
                disabled={maintenance}
                aria-label={
                  item.isFavorite ? "Remove from favourites" : "Add to favourites"
                }
                title={item.isFavorite ? "Remove from favourites" : "Add to favourites"}
              >
                <Star
                  className={cn("h-4 w-4", item.isFavorite && "fill-current")}
                />
              </button>
              {/* Retry: same prompt and settings, straight back into the queue.
                  Edit: same, but stops in the composer so the prompt can be
                  changed first. Both were only reachable from the detail modal,
                  which is a long way round for the two most common follow-ups
                  to looking at a result. */}
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  confirmation.ask(regenerateActionKind(item), () => regenerate(item.id));
                }}
                className="grid h-8 w-8 place-items-center rounded-lg bg-black/55 text-white/85 backdrop-blur-sm transition hover:bg-white/15 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/35"
                disabled={maintenance}
                aria-label="Generate again"
                title="Generate again with the same prompt and settings"
              >
                <RefreshCw className="h-4 w-4" />
              </button>
              <button
                onClick={(e) => {
                  e.stopPropagation();
                  confirmation.ask("cloneToComposer", () => cloneToComposer(item.id));
                }}
                className="grid h-8 w-8 place-items-center rounded-lg bg-black/55 text-white/85 backdrop-blur-sm transition hover:bg-white/15 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/35"
                aria-label="Edit in composer"
                title="Load this prompt, settings and references into the composer"
              >
                <Pencil className="h-4 w-4" />
              </button>
              {done && item.url && (
                <a
                  href={generationDownloadUrl(item.id)}
                  download={item.filename || true}
                  onClick={(e) => e.stopPropagation()}
                  className="grid h-8 w-8 place-items-center rounded-lg bg-black/55 text-white/85 backdrop-blur-sm transition hover:bg-white/15 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/35"
                  aria-label={layered ? "Download background" : item.filename ? `Download ${item.filename}` : "Download"}
                  title={layered ? "Download background; open details to choose a layer" : item.filename ? `Download ${item.filename}` : "Download"}
                >
                  <Download className="h-4 w-4" />
                </a>
              )}
              {done && (
                <span className="pointer-events-none grid h-8 w-8 place-items-center rounded-lg bg-black/55 text-white/85 backdrop-blur-sm">
                  <Maximize2 className="h-4 w-4" />
                </span>
              )}
            </div>
          )}
        </div>
      </div>
    </motion.div>
      <ConfirmActionDialog {...confirmation.dialogProps} />
    </>
  );
}

function Meta({ icon, children }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      {icon}
      {children}
    </span>
  );
}

const VIDEO_EXAMPLES = [
  "Cinematic close-up of a woman at a vanity mirror, warm bulbs glowing, 35mm film",
  "A high-energy 3D cell-shaded downhill skating race in bright sunlight",
  "Neon-lit Tokyo alley in the rain, reflections, slow dolly forward",
];
const IMAGE_EXAMPLES = [
  "Studio portrait of a woman at a vanity mirror, warm bulbs glowing, 35mm film grain",
  "Bright sunlit downhill skating race, 3D cell-shaded illustration, wide angle",
  "Neon-lit Tokyo alley in the rain, reflections on wet asphalt, cinematic still",
];

// Upscale and depth have their own composers and none of the hero's prompt
// suggestions apply there, so they get a one-line hint instead of the hero.
export function EmptyFeed({ mode }) {
  if (mode === "upscale" || mode === "depth") {
    return (
      <p className="mx-auto flex h-full max-w-xl items-center justify-center text-center text-sm text-white/50">
        {mode === "upscale" ? "Upscaled results appear here" : "Depth maps appear here"}
      </p>
    );
  }
  return <Welcome mode={mode} />;
}

function Welcome({ mode }) {
  const setPrompt = useStore((s) => s.setPrompt);
  const examples = mode === "image" ? IMAGE_EXAMPLES : VIDEO_EXAMPLES;
  return (
    <motion.div
      initial={{ opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      className="mx-auto flex h-full max-w-xl flex-col items-center justify-center gap-6 text-center"
    >
      <div className="space-y-1.5">
        <h1 className="text-2xl font-semibold text-white">
          Create with <span className="brand-text">Veevee.ai</span>
        </h1>
        <p className="text-sm text-white/55">
          Generate images with Nano Banana Pro and videos with Seedance.
        </p>
      </div>
      <div className="flex flex-col gap-2">
        {examples.map((ex) => (
          <button
            key={ex}
            onClick={() => setPrompt(ex)}
            className="rounded-xl border border-line bg-ink-800 px-4 py-2.5 text-left text-sm text-white/65 transition-colors hover:border-white/30 hover:text-white"
          >
            {ex}
          </button>
        ))}
      </div>
    </motion.div>
  );
}
