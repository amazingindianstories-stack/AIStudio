"use client";

import { useEffect, useRef, } from "react";
import dynamic from "next/dynamic";
import { AnimatePresence, MotionConfig, motion } from "framer-motion";
import { AlertCircle, ChevronLeft, ChevronRight, X } from "lucide-react";
import { useStore } from "@/lib/store";
import { watchBoardLinks } from "@/lib/canvas/board-links";
import { cn } from "@/lib/utils";
import { LocalDataStatus } from "@/components/LocalDataStatus";
import { TopBar } from "@/components/TopBar";
import { WorkspaceBanner } from "@/components/WorkspaceBanner";
import { ConversationPanel } from "@/components/ConversationPanel";
import { PromptComposer } from "@/components/PromptComposer";
import { HistoryPanel } from "@/components/HistoryPanel";
import { DetailModal } from "@/components/DetailModal";
import { MaskEditorModal } from "@/components/MaskEditorModal";
import { AssetLibrary } from "@/components/AssetLibrary";
import { PortraitGallery } from "@/components/PortraitGallery";
import { startFreezeWatchdog, stopFreezeWatchdog } from "@/lib/freeze-watchdog";
import { StudioView } from "@/components/StudioView";
import { Toaster } from "@/components/Toaster";
import { TextPromptDialog } from "@/components/TextPromptDialog";
import { ProjectAccessDialog } from "@/components/ProjectAccessDialog";
import { useDesktopLayout } from "@/lib/use-desktop-layout";
import { pageObjectLink } from "@/lib/canvas/object-link";
import { templateRefFromSearch } from "@/lib/canvas/templates";

function BoardPlaceholder({ children }) {
  return <div className="grid min-w-0 flex-1 place-items-center bg-ink-900">{children}</div>;
}

/** Shown when the board's code cannot be downloaded, e.g. from a tab opened before a new deployment. */
function BoardUnavailable() {
  return (
    <BoardPlaceholder>
      <div role="alert" className="flex flex-col items-center gap-3 text-center">
        <AlertCircle className="h-7 w-7 text-red-400/90" />
        <p className="text-sm text-white/70">Could not open the board. Reload the page to try again.</p>
        <button
          type="button"
          onClick={() => window.location.reload()}
          className="rounded-lg bg-brand/20 px-3 py-1.5 text-sm font-semibold text-brand hover:bg-brand/30"
        >
          Reload
        </button>
      </div>
    </BoardPlaceholder>
  );
}

// The board and its fonts load only when the board opens.
const CanvasView = dynamic(
  () => import("@/components/canvas/BoardView").then((m) => m.CanvasView, () => BoardUnavailable),
  { ssr: false, loading: () => <BoardPlaceholder /> }
);

export default function Page() {
  const loadHistory = useStore((s) => s.loadHistory);
  const loadProjects = useStore((s) => s.loadProjects);
  const loadMe = useStore((s) => s.loadMe);
  const loadUsers = useStore((s) => s.loadUsers);
  const loadLimits = useStore((s) => s.loadLimits);
  const loadAssets = useStore((s) => s.loadAssets);
  const startLiveUpdates = useStore((s) => s.startLiveUpdates);
  const stopLiveUpdates = useStore((s) => s.stopLiveUpdates);
  const mobileHistoryOpen = useStore((s) => s.mobileHistoryOpen);
  const setMobileHistoryOpen = useStore((s) => s.setMobileHistoryOpen);
  const view = useStore((s) => s.view);
  // Panel open/closed is store state now: ConversationPanel renders the
  // shortcut strip that replaces this panel while it is collapsed, so both
  // need to agree on which of the two is showing.
  const rightPanelOpen = useStore((s) => s.rightPanelOpen);
  // One HistoryPanel at a time: hidden instances still poll and page the feed.
  const isDesktop = useDesktopLayout();
  const setRightPanelOpen = useStore((s) => s.setRightPanelOpen);
  const currentUser = useStore((s) => s.currentUser);
  const setView = useStore((s) => s.setView);
  const openBoardLink = useStore((s) => s.openBoardLink);
  const mobileDrawerRef = useRef(null);
  const mobileCloseRef = useRef(null);

  // The Agents nav tab is only reachable via TopBar's own `agentsEnabled`
  // check, but the switch can change (or resolve async on load) out from under
  // an open tab - bounce back to Studio rather than leave the user on a panel
  // whose backing API now 403s. Cosmetic only; api/agent-conversations/* is
  // the real access control.
  useEffect(() => {
    if (view === "agents" && currentUser && currentUser.agentsEnabled !== true) {
      setView("studio");
    }
  }, [view, currentUser, setView]);

  // A link to a board object opens the board view; CanvasView opens the board.
  // This runs after the composer restores the last view, so the link wins.
  // A `?template=<id>` link opens the board with that template in the picker (BoardTemplates).
  useEffect(() => {
    if (pageObjectLink() || templateRefFromSearch(window.location.search)) setView("canvas");
  }, [setView]);
  useEffect(() => watchBoardLinks(window, openBoardLink), [openBoardLink]);

  useEffect(() => {
    loadMe();
    loadUsers();
    loadHistory();
    loadProjects();
    loadLimits();
    // Needed at startup, not just when the asset library opens: MentionTextarea
    // autocompletes and highlights @slug tags off this list, so without it a
    // saved asset's tag renders as unknown text until the modal is opened once.
    loadAssets();
    // Shared live feed: picks up completions from any tab, device or teammate,
    // so finishing a generation no longer needs a manual refresh.
    startLiveUpdates();
    // Records main-thread stalls so an unreproducible "the page froze" report
    // comes with numbers next time — see freeze-watchdog.js.
    startFreezeWatchdog();
    return () => {
      stopLiveUpdates();
      stopFreezeWatchdog();
    };
  }, [loadMe, loadUsers, loadHistory, loadProjects, loadLimits, loadAssets, startLiveUpdates, stopLiveUpdates]);

  // A board link (?board=...) opens on the Board, whichever view was used last.
  useEffect(() => {
    if (new URLSearchParams(window.location.search).has("board")) setView("canvas");
  }, [setView]);

  useEffect(() => {
    if (!mobileHistoryOpen) return;
    const previousFocus = document.activeElement ;
    mobileCloseRef.current?.focus();

    const onKeyDown = (event) => {
      if (event.key === "Escape") {
        setMobileHistoryOpen(false);
        return;
      }
      if (event.key !== "Tab") return;

      const focusable = Array.from(
        mobileDrawerRef.current?.querySelectorAll(
          'button:not([disabled]), input:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])'
        ) ?? []
      ).filter((element) => !element.closest("[hidden], [inert]") && element.getClientRects().length > 0);
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };

    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previousFocus?.focus();
    };
  }, [mobileHistoryOpen, setMobileHistoryOpen]);

  useEffect(() => {
    const desktop = window.matchMedia("(min-width: 1024px)");
    const closeDrawer = (event) => {
      if (event.matches) setMobileHistoryOpen(false);
    };
    desktop.addEventListener("change", closeDrawer);
    return () => desktop.removeEventListener("change", closeDrawer);
  }, [setMobileHistoryOpen]);

  return (
    <MotionConfig
      reducedMotion="user"
      transition={{ duration: 0.18, ease: [0.22, 1, 0.36, 1] }}
    >
      <div className="flex h-full flex-col overflow-hidden bg-ink-900">
        <TopBar />
        <WorkspaceBanner />
        <LocalDataStatus />

        <div className="flex min-h-0 flex-1">
          {view === "canvas" ? (
            <CanvasView />
          ) : (
            <>
              {/* left: conversation + composer (Studio), or the orchestrator
                  chat (Agents) — same right-side history panel either way */}
              <main className="relative flex min-w-0 flex-1 flex-col overflow-hidden">
                {view === "agents" ? (
                  <StudioView />
                ) : (
                  <>
                    <ConversationPanel />
                    <div data-testid="composer-panel-slot" className="flex max-h-[50%] min-h-0 shrink-0 flex-col px-3 pb-3 pt-1 sm:px-8 sm:pb-5">
                      <div className="mx-auto flex min-h-0 w-full flex-col">
                        <PromptComposer />
                      </div>
                    </div>
                  </>
                )}
              </main>

              {/* right: history (desktop) */}
              <section
                className={cn(
                  "hidden shrink-0 transition-[width] duration-300 ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none lg:flex",
                  rightPanelOpen ? "w-[clamp(25rem,42vw,48.75rem)]" : "w-10"
                )}
              >
                <div className="flex w-10 shrink-0 items-center justify-center border-l border-line bg-ink-900">
                  <button
                    type="button"
                    onClick={() => setRightPanelOpen(!rightPanelOpen)}
                    className="grid h-9 w-9 place-items-center rounded-lg text-white/55 transition hover:bg-white/[0.07] hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30"
                    aria-expanded={rightPanelOpen}
                    aria-controls="desktop-history-panel"
                    aria-label={rightPanelOpen ? "Hide assets panel" : "Show assets panel"}
                    title={rightPanelOpen ? "Hide assets panel" : "Show assets panel"}
                  >
                    {rightPanelOpen ? (
                      <ChevronRight className="h-5 w-5" />
                    ) : (
                      <ChevronLeft className="h-5 w-5" />
                    )}
                  </button>
                </div>
                <div
                  id="desktop-history-panel"
                  className={cn(
                    "min-w-0 flex-1 overflow-hidden border-l border-line transition-opacity duration-200 motion-reduce:transition-none",
                    rightPanelOpen ? "opacity-100" : "pointer-events-none opacity-0"
                  )}
                  aria-hidden={!rightPanelOpen}
                  inert={!rightPanelOpen}
                >
                  <div className="h-full w-full">
                    {isDesktop && rightPanelOpen && <HistoryPanel />}
                  </div>
                </div>
              </section>
            </>
          )}
        </div>

        {/* mobile history drawer */}
        <AnimatePresence>
          {view !== "canvas" && mobileHistoryOpen && !isDesktop && (
            <>
              <motion.div
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
                exit={{ opacity: 0 }}
                onClick={() => setMobileHistoryOpen(false)}
                className="fixed inset-0 z-50 bg-black/60 backdrop-blur-sm lg:hidden"
              />
              <motion.aside
                id="mobile-history-panel"
                ref={mobileDrawerRef}
                initial={{ x: "100%" }}
                animate={{ x: 0 }}
                exit={{ x: "100%" }}
                transition={{ type: "spring", stiffness: 320, damping: 36 }}
                className="fixed inset-y-0 right-0 z-50 flex w-[90%] max-w-md flex-col bg-ink-850 shadow-pop lg:hidden"
                role="dialog"
                aria-modal="true"
                aria-label="Assets panel"
              >
                <div className="flex h-12 shrink-0 items-center justify-end border-b border-line px-3">
                  <button
                    ref={mobileCloseRef}
                    onClick={() => setMobileHistoryOpen(false)}
                    className="grid h-9 w-9 place-items-center rounded-lg bg-white/10 text-white/80 hover:bg-white/20"
                    aria-label="Close assets panel"
                  >
                    <X className="h-5 w-5" />
                  </button>
                </div>
                <div className="min-h-0 flex-1">
                  <HistoryPanel drawer />
                </div>
              </motion.aside>
            </>
          )}
        </AnimatePresence>

        <DetailModal />
        <MaskEditorModal />
        <AssetLibrary />
        <PortraitGallery />
      </div>
      <Toaster />
      <TextPromptDialog />
      <ProjectAccessDialog />
    </MotionConfig>
  );
}
