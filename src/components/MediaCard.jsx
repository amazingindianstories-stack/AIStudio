"use client";

import { memo, useCallback, useEffect, useRef, useState } from "react";
import { motion, useReducedMotion } from "framer-motion";
import {
  AlertCircle,
  BadgeCheck,
  CheckSquare,
  Download,
  FolderOpen,
  ImageIcon,
  Layers,
  Maximize2,
  MoreHorizontal,
  Music,
  Pencil,
  RefreshCw,
  ShieldAlert,
  Square,
  Star,
  Trash2,
  Video,
  Wand2,
  Check,
} from "lucide-react";

import { useMaintenance } from "@/lib/maintenance-client";
import { MAINTENANCE_MESSAGE } from "@/lib/maintenance";
import { UNSORTED } from "@/lib/feed-scope";
import { VideoFallback } from "./VideoFallback";
import { useStore } from "@/lib/store";
import { useDirectMediaUrl } from "@/lib/media-resolver";
import { aspectToPadding, cn, generationDownloadUrl } from "@/lib/utils";
import { useNearViewport } from "@/lib/use-near-viewport";
import { validateDraftForFinalization } from "@/lib/seedance-finalization";
import { CardContextMenu } from "./CardContextMenu";
import { ConfirmActionDialog } from "./ConfirmActionDialog";
import { CreatorAvatar, GenerationDetails } from "./GenerationDetails";
import { useConfirmedAction } from "./useConfirmedAction";
import { regenerateActionKind } from "@/lib/media-action-confirmation";
import { LayeredCardPreview } from "./LayeredImage";
import { generationPieces } from "@/lib/layered-generations";
import { ProgressiveImage } from "./ProgressiveImage";
import { GenerationStatus, waitingNote } from "./GenerationStatus";
import { setAssetDragData } from "@/lib/asset-drag-contract";

// Grid cards render at ~160–320 CSS px; request a modest fixed width
// (covers up to ~2x device pixel ratio at the larger end) instead of the
// full-resolution original.
const CARD_THUMB_WIDTH = 480;
const MISSING_THUMB_WIDTH = 512;

// The 512 WebP derivative can outlive a missing master; its key is fixed by the master key, so the tile asks for it directly.
export function missingThumbUrl(url) {
  if (typeof url !== "string" || !url.startsWith("/api/media/")) return null;
  const key = url.slice("/api/media/".length).split(/[?#]/)[0];
  return key && !key.startsWith("thumbs/") ? `/api/media/thumbs/${MISSING_THUMB_WIDTH}/${key}.webp` : null;
}

export function MissingMediaTile({ item }) {
  const thumb = item.kind === "image" ? missingThumbUrl(item.url) : null;
  const [thumbFailed, setThumbFailed] = useState(false);
  return (
    <div data-testid="media-missing-tile" className="absolute inset-0 overflow-hidden bg-ink-800">
      {thumb && !thumbFailed && (
        // eslint-disable-next-line @next/next/no-img-element
        <img
          src={thumb}
          alt={item.prompt || ""}
          loading="lazy"
          decoding="async"
          onError={() => setThumbFailed(true)}
          className="absolute inset-0 h-full w-full object-cover opacity-60 grayscale"
        />
      )}
      <div className="absolute inset-0 grid place-items-center">
        <span className="rounded-full bg-black/60 px-2.5 py-1 text-xs font-medium text-white/85">File missing</span>
      </div>
    </div>
  );
}

// Touch has no right click: holding a card this long opens its menu instead.
const LONG_PRESS_MS = 500;
const LONG_PRESS_SLOP_PX = 10;

/** Fixed milestone sequence worker.py's _report_progress calls send, in
 *  order — see depth-worker/worker.py's _process_job/_run_depth. Matched by
 *  exact message text since the worker has no structured step enum; always
 *  7 steps (compositing vs. encoding are mutually exclusive on
 *  trackCharacters, never both fire). Cosmetic, not load-bearing — an
 *  unrecognized message just omits the step count rather than breaking. */
function depthStepList(trackCharacters) {
  return [
    "Downloading input video",
    "Loading model",
    "Reading input video",
    "Running depth estimation",
    trackCharacters ? "Compositing character tracking" : "Encoding output video",
    "Requesting an upload slot",
    "Uploading result",
  ];
}
const DEPTH_STEP_COUNT = 7;

/** Live mm:ss ticking off item.createdAt — "how long this has been
 *  running", not a predictive ETA (nothing here tracks past-job durations
 *  to estimate one from). */
function ElapsedTime({ since }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  const totalSeconds = Math.max(0, Math.floor((now - since) / 1000));
  const mm = String(Math.floor(totalSeconds / 60)).padStart(2, "0");
  const ss = String(totalSeconds % 60).padStart(2, "0");
  return (
    <span title="Elapsed time (not an estimated time remaining)">
      Elapsed {mm}:{ss}
    </span>
  );
}

/** A library card is the media and very little else: the creator's avatar,
 *  "Draft" on drafts, a star on favourites, and - on hover or keyboard focus -
 *  a select checkbox, a "..." button and the favourite toggle. The generation's
 *  sequence sits over the top-left corner. Everything else (details and actions) lives in the card's
 *  context menu, opened by right click, the "..." button, the keyboard
 *  (ContextMenu key or Shift+F10) or a long press on touch. The face scales
 *  with the card's rendered width through the container queries on
 *  .media-card-body in globals.css. */
export const MediaCard = memo(function MediaCard({
  item,
  selectable = false,
}

) {
  const isAdmin = useStore((s) => s.currentUser?.role === "admin");
  const reducedMotion = useReducedMotion();
  const setActiveId = useStore((s) => s.setActiveId);
  // A selectable card sits in the library grid and steps through that grid;
  // a lone card (inline in a chat) has no list around it.
  const viewerSource = selectable ? "feed" : "single";
  const removeItem = useStore((s) => s.removeItem);
  const cancelGeneration = useStore((s) => s.cancelGeneration);
  const canCancelAsActor = useStore((s) => s.currentUser?.role === "admin" || s.currentUser?.id === item.userId);
  const retryTextToVideo = useStore((s) => s.retryTextToVideo);
  const regenerate = useStore((s) => s.regenerate);
  const cloneToComposer = useStore((s) => s.cloneToComposer);
  const finalizeDraft = useStore((s) => s.finalizeDraft);
  const toggleFavorite = useStore((s) => s.toggleFavorite);
  const setActiveProject = useStore((s) => s.setActiveProject);
  const setActiveFolder = useStore((s) => s.setActiveFolder);
  // Strings and booleans, so a rename elsewhere in the tree does not re-render this card.
  const folderLabel = useStore((s) => resolveGenerationFolder(item, s.libraryTree).label);
  const folderNavigable = useStore((s) => resolveGenerationFolder(item, s.libraryTree).navigable);
  const generating = useStore((s) => s.generating);
  const selected = useStore((s) => s.selectedIds.includes(item.id));
  const focusedAssetId = useStore((s) => s.focusedAssetId);
  const isFocused = focusedAssetId === item.id;
  const isRovingTabTarget = useStore((s) =>
    s.focusedAssetId ? s.focusedAssetId === item.id : s.items[0]?.id === item.id
  );
  const setFocusedAssetId = useStore((s) => s.setFocusedAssetId);
  const toggleSelect = useStore((s) => s.toggleSelect);
  const selectRange = useStore((s) => s.selectRange);
  const isDraggingRef = useRef(false);
  const [isCardDragging, setIsCardDragging] = useState(false);
  const creator = useStore((s) =>
    item.userId ? s.usersById[item.userId] : undefined
  );
  const confirmation = useConfirmedAction();
  const [unplayableUrl, setUnplayableUrl] = useState(null);

  const pending = item.status === "running" || item.status === "queued";
  const failed = item.status === "failed" || item.status === "cancelled";
  const succeeded = item.status === "succeeded";
  // A succeeded row whose stored master was verified gone keeps its status and cost; it never requests the master.
  const missing = succeeded && Boolean(item.mediaMissingAt);
  const done = succeeded && !missing;
  const cardLabel = item.filename || (item.prompt ? String(item.prompt).slice(0, 80) : "generation");
  const isDraft = item.kind === "video" && item.draftMode === true;
  // Media loads straight from storage once resolved; /api/media is the fallback.
  const imageMedia = useDirectMediaUrl(done && item.kind === "image" ? item.url : null, CARD_THUMB_WIDTH);
  const posterMedia = useDirectMediaUrl(done && item.poster ? item.poster : null, CARD_THUMB_WIDTH);
  // A video with a poster paints that small image and fetches its master (12-54 MB for a Final) only once the
  // pointer reaches the card; without a poster the <video> is the only picture, so it mounts near the viewport.
  const [armed, setArmed] = useState(false);
  const videoMedia = useDirectMediaUrl(done && (item.kind === "depth" || (item.kind === "video" && (!item.poster || armed))) ? item.url : null);
  // #t makes browsers that stop at metadata (iOS Safari) still decode and paint the first frame.
  const videoSrc = videoMedia.src ? `${videoMedia.src}#t=0.001` : videoMedia.src;
  const depthStepIndex =
    item.kind === "depth" && item.progressMessage
      ? depthStepList(item.trackCharacters).indexOf(item.progressMessage) + 1 || null
      : null;

  // Only cards near the viewport mount a real <video>. An infinite feed can
  // hold hundreds of them, and each one that stays mounted holds a decoder and
  // its buffered metadata for the rest of the session — see use-near-viewport.
  const cardRef = useRef(null);
  const moreRef = useRef(null);
  const openRef = useRef(null);
  const nearViewport = useNearViewport(cardRef);
  useEffect(() => { if (!nearViewport) setArmed(false); }, [nearViewport]);
  const mountVideo = nearViewport && (!item.poster || armed);

  // ── context menu ──────────────────────────────────────────────────────
  // `menu` holds the anchor rect (a zero-size rect at the pointer, or the
  // "..." button's rect) captured when it opened.
  const [menu, setMenu] = useState(null);
  const longPressRef = useRef(null);
  const suppressClickRef = useRef(false);
  const openedAtRef = useRef(0);

  const openMenu = useCallback((anchor, { gap = 0, focusFirst = false } = {}) => {
    openedAtRef.current = Date.now();
    setMenu({ anchor, gap, focusFirst });
  }, []);
  const openAtPoint = useCallback((x, y, options) => {
    openMenu({ left: x, right: x, top: y, bottom: y }, options);
  }, [openMenu]);
  const openFromButton = useCallback((focusFirst) => {
    const rect = (moreRef.current || cardRef.current)?.getBoundingClientRect();
    if (!rect) return;
    openMenu({ left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom }, { gap: 4, focusFirst });
  }, [openMenu]);
  const closeMenu = useCallback(({ restoreFocus = false } = {}) => {
    setMenu(null);
    if (restoreFocus) (openRef.current || cardRef.current)?.focus({ preventScroll: true });
  }, []);

  const cancelLongPress = () => {
    clearTimeout(longPressRef.current?.timer);
    longPressRef.current = null;
  };
  useEffect(() => () => clearTimeout(longPressRef.current?.timer), []);

  const handlePointerDown = (e) => {
    suppressClickRef.current = false;
    if (e.pointerType !== "touch" || !e.isPrimary) return;
    cancelLongPress();
    const { clientX: x, clientY: y } = e;
    longPressRef.current = {
      x,
      y,
      timer: setTimeout(() => {
        longPressRef.current = null;
        // The finger lifting next must not also open the viewer.
        suppressClickRef.current = true;
        openAtPoint(x, y);
      }, LONG_PRESS_MS),
    };
  };
  const handlePointerMove = (e) => {
    const press = longPressRef.current;
    if (press && Math.hypot(e.clientX - press.x, e.clientY - press.y) > LONG_PRESS_SLOP_PX) cancelLongPress();
  };

  const handleDragStart = (e) => {
    cancelLongPress();
    setMenu(null);
    isDraggingRef.current = true;
    setIsCardDragging(true);

    const s = useStore.getState();
    const selectedIds = s.selectedIds;
    const isMulti = selectedIds.includes(item.id) && selectedIds.length > 1;
    const dragItems = isMulti
      ? s.items.filter((i) => selectedIds.includes(i.id))
      : [item];

    setAssetDragData(e.dataTransfer, dragItems, item);
    s.setDraggedAssets({ items: dragItems, primaryItem: item });
  };

  const handleDragEnd = () => {
    setIsCardDragging(false);
    useStore.getState().clearDraggedAssets();
    setTimeout(() => {
      isDraggingRef.current = false;
    }, 120);
  };

  const handleClick = (e) => {
    if (isDraggingRef.current) return;
    if (suppressClickRef.current) {
      suppressClickRef.current = false;
      return;
    }

    if (selectable && (e.metaKey || e.ctrlKey)) {
      toggleSelect(item.id);
    } else if (selectable && e.shiftKey) {
      const itemIds = useStore.getState().items.map((i) => i.id);
      selectRange(item.id, itemIds);
    } else if (done) {
      // A normal click on a finished card opens the viewer.
      setActiveId(item.id, viewerSource);
    } else {
      // Queued, rendering and failed cards have no viewer; their actions do.
      openAtPoint(e.clientX, e.clientY);
    }
  };

  const handleDoubleClick = () => {
    if (done) {
      setActiveId(item.id, viewerSource);
    }
  };

  // Runs on the open button only; the other controls handle their own keys.
  const handleKeyDown = (e) => {
    if (e.target !== e.currentTarget) return;
    if (e.key === "ContextMenu" || (e.shiftKey && e.key === "F10")) {
      e.preventDefault();
      e.stopPropagation();
      openFromButton(true);
    } else if (e.key === "Enter" || (e.key === " " && !selectable)) {
      // A native button click would open the actions menu at (0, 0) on cards
      // that have no viewer, so activation is always handled here.
      e.preventDefault();
      e.stopPropagation();
      if (done) setActiveId(item.id, viewerSource);
      else openFromButton(true);
    } else if (e.key === " ") {
      e.preventDefault();
      e.stopPropagation();
      toggleSelect(item.id);
    }
  };

  // Space is handled on keydown; stop the button's own keyup click.
  const handleKeyUp = (e) => {
    if (e.key === " ") e.preventDefault();
  };

  const handleContextMenu = (e) => {
    e.preventDefault();
    e.stopPropagation();
    cancelLongPress();
    // A keyboard open or a long press that already opened the menu can be
    // followed by the browser's own contextmenu event; that one is a repeat.
    if (menu && Date.now() - openedAtRef.current < 700) return;
    openAtPoint(e.clientX, e.clientY);
  };

  // ── menu contents ─────────────────────────────────────────────────────
  const ask = (kind, run) => () => confirmation.ask(kind, run);
  const folder = { label: folderLabel, navigable: folderNavigable };
  const finalizeBlocked = isDraft && item.model === "Seedance 2.5" && done
    ? validateDraftForFinalization(item)
    : undefined;
  const downloadExtension = item.filename?.includes(".")
    ? item.filename.split(".").pop().toUpperCase()
    : null;
  const busyReason = "Another generation is starting - try again in a moment";
  const editable = item.kind !== "depth";

  const maintenance = useMaintenance((s) => s.enabled);
  const layered = generationPieces(item).length > 0;
  const menuGroups = [
    [
      pending && item.canCancel && canCancelAsActor && {
        key: "cancel", label: "Cancel", icon: Square, destructive: true,
        onSelect: ask("cancelGeneration", () => cancelGeneration(item.id)),
      },
      editable && (succeeded || failed) && {
        key: "retry",
        label: "Retry",
        hint: "Generate again with the same prompt, settings and references",
        icon: RefreshCw,
        disabled: generating,
        reason: busyReason,
        onSelect: ask(regenerateActionKind(item), () => regenerate(item.id)),
      },
      failed && item.moderationBlocked && item.kind === "video" && {
        key: "retry-text",
        label: "Retry without references",
        hint: "Starts a new billable generation with all references removed",
        icon: Wand2,
        disabled: generating,
        reason: busyReason,
        onSelect: ask("retryTextToVideo", () => retryTextToVideo(item.id)),
      },
      // Depth rows have no image/video-shaped prompt/reference fields to restore.
      editable && {
        key: "edit",
        label: "Edit & retry",
        hint: "Load prompt, references and settings into the composer",
        icon: Pencil,
        onSelect: ask("editRetry", () => cloneToComposer(item.id)),
      },
      finalizeBlocked !== undefined && {
        key: "finalize",
        label: "Generate 1080p final",
        hint: "Render this draft again as the full 1080p final",
        icon: BadgeCheck,
        disabled: finalizeBlocked !== null,
        reason: finalizeBlocked,
        onSelect: ask("finalizeDraft", () => finalizeDraft(item.id)),
      },
      finalizeBlocked !== undefined && {
        key: "finalize-4k",
        label: "Generate 4K final",
        hint: "Higher-cost 4K native MOV from this draft",
        icon: BadgeCheck,
        disabled: finalizeBlocked !== null,
        reason: finalizeBlocked,
        onSelect: ask("finalizeDraft4k", () => finalizeDraft(item.id, "4k")),
      },
    ],
    [
      done && {
        key: "open",
        label: "Open details",
        hint: "Open the viewer",
        icon: Maximize2,
        onSelect: () => setActiveId(item.id, viewerSource),
      },
      done && item.url && {
        key: "download",
        label: layered ? "Download background" : "Download",
        hint: layered ? "Download the original background; open details to choose a layer" : item.filename ? `Download ${item.filename}` : "Download the original",
        detail: downloadExtension,
        icon: Download,
        onSelect: ask("downloadOriginal", () => {
          const link = document.createElement("a");
          link.href = generationDownloadUrl(item.id);
          link.download = item.filename || "";
          document.body.appendChild(link);
          link.click();
          link.remove();
          return true;
        }),
      },
      succeeded && {
        key: "favorite",
        label: item.isFavorite ? "Unfavourite" : "Favourite",
        icon: Star,
        active: item.isFavorite,
        onSelect: ask(item.isFavorite ? "removeFavorite" : "addFavorite", async () => {
          await toggleFavorite(item.id);
          return true;
        }),
      },
      {
        key: "folder",
        label: "Open folder",
        hint: folder.label,
        detail: folder.navigable ? folder.label.split(" / ").pop() : null,
        icon: FolderOpen,
        disabled: !folder.navigable,
        reason: folder.label,
        onSelect: () => {
          setActiveProject(item.projectId || null);
          setActiveFolder(item.folderId || UNSORTED);
        },
      },
    ],
    [
      selectable && {
        key: "select",
        label: selected ? "Deselect" : "Select",
        icon: selected ? CheckSquare : Square,
        onSelect: () => toggleSelect(item.id),
      },
    ],
    [
      isAdmin && {
        key: "delete",
        label: "Delete",
        icon: Trash2,
        destructive: true,
        // Accepted provider work is billed; it can be deleted once it finishes.
        disabled: pending,
        reason: "Still rendering - delete after it finishes",
        onSelect: ask("deleteGeneration", () => removeItem(item.id)),
      },
    ],
  ];

  if (maintenance) {
    for (const group of menuGroups) for (const action of group) {
      if (action && ["cancel", "retry", "retry-text", "finalize", "finalize-4k", "favorite", "delete"].includes(action.key)) {
        action.disabled = true;
        action.reason = MAINTENANCE_MESSAGE;
      }
    }
  }
  const menuOpen = menu !== null;
  // Hover/keyboard-focus chrome; the checkbox also stays while selected.
  const revealOnHover =
    "opacity-0 transition-opacity duration-150 group-hover:opacity-100 group-focus-visible:opacity-100 group-has-[:focus-visible]:opacity-100";
  const statusInset = { insetInline: "calc(var(--face-inset) * 2 + var(--face-avatar))" };

  return (
    <>
    <motion.div
      ref={cardRef}
      data-asset-card-id={item.id}
      data-testid={`media-card-${item.id}`}
      role="group"
      aria-label={cardLabel}
      data-selected={selected ? "true" : undefined}
      data-selectable={selectable ? "true" : undefined}
      data-draft={isDraft ? "true" : undefined}
      data-menu-open={menuOpen ? "true" : undefined}
      draggable={done && Boolean(item.url)}
      onDragStart={handleDragStart}
      onDragEnd={handleDragEnd}
      onClick={handleClick}
      onDoubleClick={handleDoubleClick}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={cancelLongPress}
      onPointerCancel={cancelLongPress}
      onPointerLeave={() => { cancelLongPress(); setArmed(false); }}
      onPointerEnter={item.poster ? () => setArmed(true) : undefined}
      onContextMenu={handleContextMenu}
      initial={reducedMotion ? false : { opacity: 0, scale: 0.96 }}
      animate={{ opacity: 1, scale: 1 }}
      exit={{ opacity: 0, scale: reducedMotion ? 1 : 0.96 }}
      transition={{ duration: reducedMotion ? 0 : 0.18, ease: [0.22, 1, 0.36, 1] }}
      style={{ contentVisibility: "auto", containIntrinsicSize: "auto 240px" }}
      className={cn(
        "media-card group relative cursor-pointer overflow-hidden rounded-xl bg-ink-750 select-none outline-none transition duration-150 [-webkit-touch-callout:none]",
        "hover:-translate-y-0.5 hover:shadow-pop motion-reduce:hover:translate-y-0",
        selected
          ? "ring-2 ring-brand bg-brand/10 shadow-sm"
          : menuOpen
            ? "ring-2 ring-white/45"
            : "ring-1 ring-line hover:ring-lineStrong",
        isFocused && "outline outline-2 outline-white ring-2 ring-white/40 ring-offset-2 ring-offset-ink-900 z-20",
        isCardDragging && "opacity-40 scale-[0.98]"
      )}
    >
      <div style={{ paddingBottom: aspectToPadding(item.aspectRatio) }} className="media-card-body relative w-full">
        {/* media */}
        {done && layered && <LayeredCardPreview item={item} />}
        {done && item.kind === "image" && item.url && !layered && (
          <ProgressiveImage
            src={imageMedia.src}
            onSourceError={imageMedia.onError}
            alt={item.prompt}
            loading="lazy"
            decoding="async"
            className="absolute inset-0 h-full w-full"
            imageClassName="object-cover transition-transform duration-500 group-hover:scale-[1.04]"
          />
        )}
        {done && item.kind === "video" && (
          <>
            {!item.poster && (
              // No poster: this stays visible under the <video> until it has a
              // frame to show, and for good if it never decodes one, so the
              // tile is never an empty dark card. Unmounting the <video> off
              // screen leaves the same placeholder.
              <div data-video-placeholder className="absolute inset-0 grid place-items-center bg-ink-800">
                <Video className="h-6 w-6 text-white/20" />
              </div>
            )}
            {unplayableUrl === item.url && (
              <VideoFallback compact duration={item.duration ? `${item.duration}s` : null} className="absolute inset-0" />
            )}
            {item.poster && (
              // `loading="lazy"` is load-bearing, not decoration. Without it
              // every card the user scrolls past fetches its poster eagerly,
              // and each distinct (key, width) miss is a real /api/media
              // invocation. content-visibility does NOT defer this: it skips
              // layout and paint, not resource loading.
              <ProgressiveImage
                src={posterMedia.src}
                onSourceError={posterMedia.onError}
                alt={item.prompt}
                loading="lazy"
                decoding="async"
                className="absolute inset-0 h-full w-full"
                imageClassName="object-cover"
              />
            )}
            {item.url && mountVideo && (
              <video
                src={videoSrc}
                autoPlay={Boolean(item.poster)}
                muted
                loop
                playsInline
                preload="metadata"
                onLoadedData={(e) => e.currentTarget.classList.remove("opacity-0")}
                onError={() => { if (!videoMedia.onError()) setUnplayableUrl(item.url); }}
                onMouseEnter={(e) => e.currentTarget.play().catch(() => {})}
                onMouseLeave={(e) => {
                  e.currentTarget.pause();
                  e.currentTarget.currentTime = 0;
                }}
                className="absolute inset-0 h-full w-full object-cover opacity-0 transition-opacity duration-200"
              />
            )}
          </>
        )}
        {done && item.kind === "depth" && item.url && (
          // Same treatment as the video kind — depth output is a real video
          // file (see worker.py), just never a poster (nothing renders one
          // for depth; video generations get theirs from the poster
          // derivative). <video preload="metadata"> shows
          // its own first frame with no poster needed.
          <>
            {/* Gated on proximity for the same reason as the video kind, and
                it matters more here: with no poster there is nothing else
                holding the frame, so an ungated depth card is a media element
                that can never be replaced by an image. Off-screen it falls
                back to the flat tile below, which is all a skipped card was
                rendering anyway under content-visibility. */}
            {nearViewport ? (
              <video
                src={videoSrc}
                onError={() => videoMedia.onError()}
                muted
                loop
                playsInline
                preload="metadata"
                onMouseEnter={(e) => e.currentTarget.play().catch(() => {})}
                onMouseLeave={(e) => {
                  e.currentTarget.pause();
                  e.currentTarget.currentTime = 0;
                }}
                className="absolute inset-0 h-full w-full object-cover"
              />
            ) : (
              <div className="absolute inset-0 grid place-items-center bg-ink-800">
                <Layers className="h-6 w-6 text-white/20" />
              </div>
            )}
          </>
        )}

        {missing && <MissingMediaTile item={item} />}

        {/* pending skeleton */}
        {pending && (
          <div className="absolute inset-0">
            {/* The waiting note flows under the label (never over it), inset clear of the corner badges. */}
            <GenerationStatus
              status={item.status}
              note={waitingNote(item)}
              className={cn("px-[calc(var(--face-inset)*2+var(--face-avatar))]", waitingNote(item) && "gap-1.5 py-2")}
            />
            {/* A job held by the spend gate is healthy and self-starting, so it
                keeps the normal pending treatment — only the caption changes.
                Showing it as an error would be the "not a good look" this whole
                gate exists to avoid. Captions sit between the avatar and the
                "..." button on the bottom row. */}
            {item.queueNote && (
              <span style={statusInset} className="absolute bottom-2 z-10 text-center text-[11px] leading-snug text-muted">
                {item.queueNote}
              </span>
            )}
            {item.kind === "video" && item.pollWarning && (
              <span style={statusInset} className="absolute bottom-2 z-10 text-center text-[10px] leading-snug text-amber-300/80">
                {item.pollWarning}
              </span>
            )}
            {/* Depth jobs are the one kind with real progress to show — the
                worker POSTs progressPercent/progressMessage periodically (see
                CLAUDE.md's depth-map-worker section) and pollDepthStatus in
                store.js already patches them onto this exact item every
                2.5s, so no new data plumbing is needed here, only the
                render. Other kinds never populate these fields. */}
            {item.kind === "depth" && item.progressPercent != null && (
              <div style={statusInset} className="absolute bottom-2 z-10 mx-auto max-w-[140px]">
                <div className="h-1 w-full overflow-hidden rounded-full bg-white/10">
                  <div
                    className="h-full rounded-full bg-brand transition-[width] duration-500"
                    style={{ width: `${item.progressPercent}%` }}
                  />
                </div>
                {item.progressMessage && (
                  <span className="mt-1 block truncate text-center text-[11px] leading-snug text-muted">
                    {item.progressMessage}
                  </span>
                )}
                {item.progressMessage === "Running depth estimation" && (
                  <span className="mt-1 block text-center text-[10px] leading-snug text-muted">
                    Depth estimation is normally the longest stage.
                  </span>
                )}
                {/* Step count derived from the worker's own fixed milestone
                    sequence (depthStepList above); elapsed time ticks off
                    createdAt — "how long this has been running", not a
                    predictive ETA. */}
                <div className="mt-0.5 flex items-center justify-center gap-1.5 text-[10px] text-muted">
                  {depthStepIndex != null && (
                    <span>
                      Step {depthStepIndex}/{DEPTH_STEP_COUNT}
                    </span>
                  )}
                  <ElapsedTime since={item.createdAt} />
                </div>
              </div>
            )}
          </div>
        )}

        {/* failed */}
        {failed && (
          <div
            style={{ paddingBottom: "calc(var(--face-inset) * 2 + var(--face-avatar))" }}
            className="absolute inset-0 flex flex-col items-center justify-center gap-1.5 bg-red-950/30 px-3 pt-3 text-center"
          >
            {item.moderationBlocked ? (
              <ShieldAlert className="h-6 w-6 text-amber-400/90" />
            ) : (
              <AlertCircle className="h-6 w-6 text-red-400/90" />
            )}
            <span className="line-clamp-3 text-[11px] text-red-100/80">
              {item.status === "cancelled" ? "Cancelled" : item.error || "Failed"}
            </span>
          </div>
        )}

        {/* One real control opens the card; the face controls are its siblings
            (not descendants), so none is nested inside a button. */}
        <button
          ref={openRef}
          type="button"
          data-card-open
          aria-label={done ? `Open ${cardLabel}` : `Actions for ${cardLabel}`}
          tabIndex={selectable ? (isRovingTabTarget ? 0 : -1) : 0}
          onKeyDown={handleKeyDown}
          onKeyUp={handleKeyUp}
          onFocus={() => {
            if (selectable && focusedAssetId !== item.id) setFocusedAssetId(item.id);
          }}
          className="absolute inset-0 z-20 h-full w-full cursor-pointer rounded-xl outline-none"
        />

        {/* card face */}
        <div className="media-card-face pointer-events-none absolute inset-0 z-30">
          <GenerationName item={item} kind={item.kind} className="generation-name-overlay media-card-name" />
          {/* Without a filename there is no name chip to carry the icon. */}
          {!item.filename && MEDIA_KIND_ICONS[item.kind] && (
            <div className="generation-name-overlay media-card-name"><MediaKindIcon kind={item.kind} /></div>
          )}
          {isDraft && (
            <span data-draft-label className="media-card-draft absolute right-0 top-0 flex items-start justify-end font-semibold leading-none tracking-wide text-white">
              Draft
            </span>
          )}

          {selectable && (
            <button
              type="button"
              role="checkbox"
              aria-checked={selected}
              aria-label="Select"
              tabIndex={isRovingTabTarget ? 0 : -1}
              onClick={(e) => {
                e.stopPropagation();
                toggleSelect(item.id);
              }}
              className={cn(
                "media-card-control pointer-events-auto absolute left-[var(--face-inset)] top-[var(--face-inset)] grid place-items-center rounded-md border backdrop-blur-sm",
                selected
                  ? "border-brand bg-brand text-ink-900 opacity-100 shadow-sm"
                  : cn("border-white/60 bg-black/35 text-transparent hover:border-white hover:bg-black/50", revealOnHover)
              )}
            >
              <Check className="media-card-icon" strokeWidth={3} />
            </button>
          )}

          {creator && (
            <CreatorAvatar
              creator={creator}
              className="media-card-avatar absolute bottom-[var(--face-inset)] left-[var(--face-inset)] ring-2 ring-black/35"
            />
          )}

          {/* Bottom right: the favourite star owns the corner (a mark while
              favourited, a one-click toggle on hover) and "..." sits beside it,
              so neither moves when the hover controls appear. */}
          <div className="media-card-corner absolute bottom-[var(--face-inset)] right-[var(--face-inset)] flex items-center">
          <button
            ref={moreRef}
            type="button"
            aria-label="More actions"
            aria-haspopup="menu"
            aria-expanded={menuOpen}
            tabIndex={selectable ? (isRovingTabTarget ? 0 : -1) : 0}
            onPointerDown={(e) => e.stopPropagation()}
            onClick={(e) => {
              e.stopPropagation();
              if (menuOpen) closeMenu({ restoreFocus: false });
              else openFromButton(e.detail === 0);
            }}
            onKeyDown={(e) => {
              // The card and grid treat Space/Enter/arrows as selection and
              // navigation; on this button they belong to the button.
              e.stopPropagation();
              if (e.key === "ArrowDown" || e.key === "ArrowUp") {
                e.preventDefault();
                openFromButton(true);
              }
            }}
            className={cn(
              "media-card-more pointer-events-auto grid place-items-center rounded-full bg-black/55 text-white/90 shadow-sm backdrop-blur-sm hover:bg-black/75 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/70 [@media(hover:none)]:opacity-100",
              menuOpen ? "bg-black/75 opacity-100" : revealOnHover
            )}
          >
            <MoreHorizontal className="media-card-icon" />
          </button>
          {/* During maintenance only a favourite keeps its (disabled) star; the
              hover-only "add" star would be revealed by the paused-control dimming. */}
          {succeeded && (item.isFavorite || !maintenance) && (
            <button
              type="button"
              disabled={maintenance}
              aria-label={item.isFavorite ? "Remove from favourites" : "Add to favourites"}
              aria-pressed={item.isFavorite === true}
              title={item.isFavorite ? "Remove from favourites" : "Add to favourites"}
              tabIndex={selectable && isRovingTabTarget ? 0 : -1}
              data-favorite-star
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => {
                // Free and undone by a second click, so it toggles at once;
                // the context menu keeps its confirmed Favourite item.
                e.stopPropagation();
                void toggleFavorite(item.id);
              }}
              className={cn(
                "media-card-more pointer-events-auto grid place-items-center rounded-full bg-black/55 shadow-sm backdrop-blur-sm transition-[opacity,transform,color] duration-150 hover:bg-black/75 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/70 active:scale-90 motion-reduce:active:scale-100",
                item.isFavorite
                  ? "text-amber-300 opacity-100"
                  : cn("text-white/90 hover:text-amber-200 [@media(hover:none)]:opacity-100", revealOnHover)
              )}
            >
              <Star className={cn("media-card-icon", item.isFavorite && "fill-current")} />
            </button>
          )}
          </div>
        </div>
      </div>
    </motion.div>
      {menu && (
        <CardContextMenu
          anchor={menu.anchor}
          gap={menu.gap}
          focusFirst={menu.focusFirst}
          toggle={moreRef}
          label="Generation actions"
          header={<GenerationDetails item={item} creator={creator} />}
          groups={menuGroups}
          onClose={closeMenu}
        />
      )}
      <ConfirmActionDialog {...confirmation.dialogProps} />
    </>
  );
});

// Folder paths per tree object. The store replaces libraryTree immutably, so a
// WeakMap keyed on it stays correct and makes each card's lookup O(1).
const folderPathIndexes = new WeakMap();

function folderPathIndex(tree) {
  let index = folderPathIndexes.get(tree);
  if (index) return index;
  index = { global: new Map(), projects: new Map() };
  const walk = (nodes, parents, into) => {
    for (const node of nodes || []) {
      const path = [...parents, node.name];
      if (!into.has(node.id)) into.set(node.id, path);
      walk(node.children, path, into);
    }
  };
  walk(tree.globalFolders, [], index.global);
  for (const project of tree.projects || []) {
    const into = new Map();
    walk(project.folders, [], into);
    index.projects.set(project.id, into);
  }
  folderPathIndexes.set(tree, index);
  return index;
}

export function resolveGenerationFolder(item, tree) {
  tree = tree || {};
  const project = item.projectId ? tree.projects?.find((p) => p.id === item.projectId) : null;
  if (item.projectId && !project) return { label: "Project unavailable", navigable: false };
  const root = project ? project.name : "Global";
  if (!item.folderId) return { label: `${root} / Unsorted`, navigable: true };
  const index = folderPathIndex(tree);
  const path = (project ? index.projects.get(project.id) : index.global)?.get(item.folderId);
  return { label: `${root} / ${path ? path.join(" / ") : "Folder unavailable"}`, navigable: Boolean(path) };
}

// Depth output is a video file, so it carries the video marker.
const MEDIA_KIND_ICONS = {
  image: { Icon: ImageIcon, type: "image", label: "Image" },
  video: { Icon: Video, type: "video", label: "Video" },
  depth: { Icon: Video, type: "video", label: "Video" },
  audio: { Icon: Music, type: "audio", label: "Audio" },
};

/** Marks a tile as an image, a video or audio; the label is for assistive tech only. */
function MediaKindIcon({ kind }) {
  const marker = MEDIA_KIND_ICONS[kind];
  if (!marker) return null;
  const { Icon, type, label } = marker;
  return <Icon data-media-kind={type} aria-label={label} role="img" className="mr-1 h-[1.3em] w-[1.3em] shrink-0 text-white drop-shadow-[0_0_3px_rgb(0_0_0/0.7)] last:mr-0" />;
}

export function GenerationName({ item, className, numberOnly = true, kind }) {
  const displayName = item.filename?.replace(/\.[^.]+$/, "") || "";
  if (!displayName) return null;
  // Keep the entire sequence, including values longer than four digits.
  // Full-name mode truncates only the ancestry stem. Overlays never change
  // card dimensions, including while the filename is still loading.
  const nameParts = displayName.match(/^([\s\S]*?)(_\d+)$/);
  return (
    <div data-generation-name title={item.filename} className={cn("flex min-w-0 items-center", className)}>
      {item.filename && <span className="sr-only">{item.filename}</span>}
      {kind && <MediaKindIcon kind={kind} />}
      {(!numberOnly || !nameParts) && <span aria-hidden="true" className="min-w-0 truncate">{nameParts ? nameParts[1] : displayName}</span>}
      {nameParts && <span aria-hidden="true" className="shrink-0">{numberOnly ? nameParts[2].slice(1) : nameParts[2]}</span>}
    </div>
  );
}

export function GenerationFolderCue({ item }) {
  const tree = useStore((state) => state.libraryTree);
  const setProject = useStore((state) => state.setActiveProject);
  const setFolder = useStore((state) => state.setActiveFolder);
  const resolved = resolveGenerationFolder(item, tree);
  return <button type="button" disabled={!resolved.navigable} title={resolved.label} onClick={(e) => { e.stopPropagation(); setProject(item.projectId || null); setFolder(item.folderId || UNSORTED); }} className="block max-w-full truncate text-left text-[11px] text-white/55 hover:text-brand disabled:cursor-default disabled:hover:text-white/55">▱ {resolved.label}</button>;
}

export function relativeGenerationTime(timestamp, now = Date.now()) {
  if (timestamp === null || timestamp === undefined || timestamp === "") return null;
  const time = new Date(timestamp).getTime();
  if (!Number.isFinite(time)) return null;
  const seconds = Math.round((time - now) / 1000);
  const [amount, unit] = Math.abs(seconds) < 60 ? [seconds, "second"] : Math.abs(seconds) < 3600 ? [Math.round(seconds / 60), "minute"] : Math.abs(seconds) < 86400 ? [Math.round(seconds / 3600), "hour"] : [Math.round(seconds / 86400), "day"];
  return new Intl.RelativeTimeFormat(undefined, { numeric: "auto", style: "short" }).format(amount, unit);
}

export function GenerationTimestamp({ timestamp }) {
  const [now, setNow] = useState(null);
  useEffect(() => { setNow(Date.now()); const interval = setInterval(() => setNow(Date.now()), 60000); return () => clearInterval(interval); }, []);
  const label = relativeGenerationTime(timestamp, now || 0);
  if (!label) return <span className="text-[11px] text-muted">Time unavailable</span>;
  const date = new Date(timestamp);
  return <time dateTime={date.toISOString()} title={now ? date.toLocaleString() : date.toISOString()} className="text-[11px] text-white/60">{now ? label : date.toISOString()}</time>;
}
