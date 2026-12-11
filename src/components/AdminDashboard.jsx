"use client";

import { useCallback, useEffect, useId, useMemo, useRef, useState, } from "react";
import { AnimatePresence, motion } from "framer-motion";
import Link from "next/link";
import {
  ResponsiveContainer,
  BarChart,
  Bar,
  LineChart,
  Line,
  PieChart,
  Pie,
  Cell,
  XAxis,
  YAxis,
  Tooltip,
  CartesianGrid,
} from "recharts";
import {
  ArrowLeft,
  Users as UsersIcon,
  ScrollText,
  LayoutDashboard,
  DollarSign,
  Plus,
  Trash2,
  KeyRound,
  Download,
  CheckCircle2,
  Loader2,
  UserCheck,
  UserX,
  X,
  Settings,
  Activity,
  RefreshCw,
  AlertCircle,
  AlertTriangle,
  SlidersHorizontal,
  Lock,
  Bot,
  Sparkles,
} from "lucide-react";
import { formatCost } from "@/lib/format-cost";
import { costBasisForGeneration, costLabel } from "@/lib/cost-basis";
import { LIMIT_DEFINITIONS, USER_LIMIT_DEFINITIONS } from "@/lib/limits";
import { cn } from "@/lib/utils";
import { apiFetch } from "@/lib/api";
import { AccountSettings } from "./AccountSettings";
import { AdminErrorsTab } from "./AdminErrorsTab";
import { AdminAiUsageTab } from "./AdminAiUsageTab";
import { AdminWorkspaceTab } from "./AdminWorkspaceTab";
import { AdminBoardLogsTab } from "./AdminBoardLogsTab";
import { AdminProviderPricing } from "./AdminProviderPricing";
import { apiErrorMessage } from "@/lib/api-error";

/** Mirrors ACTIVITY_PAGE_SIZE in admin-activity.ts. Copied rather than imported
 *  because that module pulls in the db client, which cannot be bundled for the
 *  browser; it only labels the button, so a drift shows a wrong count and
 *  nothing worse. */
const ACTIVITY_PAGE_SIZE = 50;

const CHART_COLORS = ["#34d399", "#60a5fa", "#f472b6", "#fbbf24", "#a78bfa", "#f87171"];

/** The ingress gateway refused the route: this deployment keeps the operation off (not a failure). */
const OPERATION_OFF = "PREVIEW_OPERATION_DISABLED";
/** Badge colors per cost basis (backend apps/generation/cost_basis.py). */
const COST_BASIS_TONES = {
  reconciled: "bg-emerald-500/12 text-emerald-300",
  billed_failed: "bg-rose-500/12 text-rose-300",
  estimated: "bg-amber-400/12 text-amber-200",
  billing_unconfirmed: "bg-orange-500/15 text-orange-200",
  cancelled_billing_unconfirmed: "bg-orange-500/15 text-orange-200",
  not_billed: "bg-white/8 text-white/55",
  cancelled_before_submission: "bg-white/8 text-white/55",
};

/** "$x reconciled · $y estimated", plus what may have been billed when there is any. */
function spendBreakdown({ reconciledCostCents, estimatedCostCents, unconfirmedCostCents }) {
  const parts = [`${formatCost(reconciledCostCents ?? 0)} reconciled`, `${formatCost(estimatedCostCents ?? 0)} estimated`];
  if (unconfirmedCostCents > 0) parts.push(`≈${formatCost(unconfirmedCostCents)} unconfirmed, not in total`);
  return parts.join(" · ");
}

export function AdminDashboard() {
  const [data, setData] = useState(null);
  const [tab, setTab] = useState("overview");
  const [currentUser, setCurrentUser] = useState(null);
  const [accountOpen, setAccountOpen] = useState(false);
  const [loadError, setLoadError] = useState("");

  const load = async () => {
    setLoadError("");
    try {
      const res = await apiFetch("/api/admin/data", { cache: "no-store" });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setLoadError(apiErrorMessage(body, res.status, "Could not load the admin data."));
        return;
      }
      setData(await res.json());
    } catch {
      setLoadError("Could not load the admin data.");
    }
  };
  const loadCurrentUser = async () => {
    try {
      const response = await apiFetch("/api/auth/me", { cache: "no-store" });
      if (!response.ok) return;
      const json = await response.json();
      setCurrentUser(json.user ?? null);
    } catch {
      setCurrentUser(null);
    }
  };
  useEffect(() => {
    load();
    loadCurrentUser();
  }, []);

  const usersById = useMemo(() => {
    const m = {};
    for (const u of data?.users ?? []) m[u.id] = u;
    return m;
  }, [data]);

  return (
    <div className="min-h-[100dvh] bg-ink-900 text-white">
      <header className="flex h-14 items-center gap-3 border-b border-line px-3 sm:px-4">
        <Link
          href="/"
          className="flex items-center gap-1.5 rounded-lg px-2 py-1.5 text-sm text-white/70 hover:bg-white/5 hover:text-white"
        >
          <ArrowLeft className="h-4 w-4" /> Back to app
        </Link>
        <span className="text-sm font-semibold">Admin</span>
        {currentUser && (
          <button
            type="button"
            onClick={() => setAccountOpen(true)}
            className="ml-auto flex min-w-0 items-center gap-2 rounded-lg border border-line bg-ink-800 py-1 pl-1 pr-2 text-sm text-white/70 transition hover:border-lineStrong hover:text-white"
            aria-label="Open account settings"
          >
            <span
              className="relative grid h-7 w-7 shrink-0 place-items-center overflow-hidden rounded-full text-xs font-semibold text-ink-900"
              style={{ background: currentUser.color || "#34d399" }}
            >
              {(currentUser.name || currentUser.email).charAt(0).toUpperCase()}
              {currentUser.avatarUrl && (
                <img src={currentUser.avatarUrl} alt="" className="absolute inset-0 h-full w-full object-cover" />
              )}
            </span>
            <span className="hidden max-w-32 truncate sm:inline">{currentUser.name || currentUser.email}</span>
            <Settings className="h-4 w-4 shrink-0" />
          </button>
        )}
      </header>

      <div className="mx-auto max-w-6xl p-4 sm:p-6">
        {/* tabs */}
        <div className="mb-5 flex gap-1 rounded-xl bg-ink-800 p-1">
          {(
            [
              ["overview", "Overview", LayoutDashboard],
              ["users", "Users", UsersIcon],
              ["logs", "Logs", ScrollText],
              ["errors", "Errors", AlertTriangle],
              ["pricing", "Pricing", DollarSign],
              ["limits", "Limits", SlidersHorizontal],
              ["ai", "AI usage", Sparkles],
              ["workspace", "Workspace", Settings],
              ["boardlogs", "Board logs", ScrollText],
              ["status", "Status", Activity],
            ] 
          ).map(([id, label, Icon]) => (
            <button
              key={id}
              onClick={() => setTab(id)}
              aria-label={label}
              aria-pressed={tab === id}
              title={label}
              className={cn(
                "flex flex-1 items-center justify-center gap-1.5 rounded-lg py-2 text-sm font-medium transition",
                tab === id ? "bg-ink-650 text-white" : "text-white/55 hover:text-white"
              )}
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span className="hidden min-[420px]:inline">{label}</span>
            </button>
          ))}
        </div>

        {loadError && data && tab !== "status" && tab !== "boardlogs" && (
          <p role="alert" className="mb-4 rounded-lg border border-red-400/30 bg-red-500/10 px-3 py-2 text-sm text-red-300">
            {loadError}{" "}
            <button
              type="button"
              onClick={load}
              className="ml-2 rounded border border-white/15 px-2.5 py-1 text-xs text-white/80 hover:border-white/30 hover:text-white"
            >
              Retry
            </button>
          </p>
        )}
        {tab === "status" ? (
          <StatusTab operations={data?.operations} />
        ) : tab === "boardlogs" ? (
          <AdminBoardLogsTab />
        ) : loadError && !data ? (
          <p role="alert" className="py-20 text-center text-sm text-red-300">
            {loadError}{" "}
            <button
              type="button"
              onClick={load}
              className="ml-2 rounded border border-white/15 px-2.5 py-1 text-xs text-white/80 hover:border-white/30 hover:text-white"
            >
              Retry
            </button>
          </p>
        ) : !data ? (
          <p className="py-20 text-center text-muted">Loading…</p>
        ) : tab === "overview" ? (
          <Overview data={data} />
        ) : tab === "users" ? (
          <UsersTab data={data} reload={load} currentUserId={currentUser?.id ?? null} />
        ) : tab === "logs" ? (
          <LogsTab data={data} usersById={usersById} />
        ) : tab === "ai" ? (
          <AdminAiUsageTab />
        ) : tab === "errors" ? (
          <AdminErrorsTab data={data} usersById={usersById} />
        ) : tab === "workspace" ? (
          <AdminWorkspaceTab models={(data?.pricing ?? []).map((p) => p.model).sort()} />
        ) : tab === "pricing" ? (
          <PricingTab data={data} reload={load} />
        ) : (
          <LimitsTab data={data} reload={load} />
        )}
      </div>

      {currentUser && (
        <AccountSettings
          open={accountOpen}
          user={currentUser}
          onClose={() => setAccountOpen(false)}
          onUserUpdated={async () => {
            await Promise.all([loadCurrentUser(), load()]);
          }}
        />
      )}
    </div>
  );
}

/** A control this deployment keeps off on purpose: neutral, not an error. */
function OperationOff({ children }) {
  return (
    <p className="flex items-start gap-2 text-xs leading-5 text-white/50">
      <Lock className="mt-0.5 h-3.5 w-3.5 shrink-0 text-white/35" aria-hidden="true" />
      <span>{children}</span>
    </p>
  );
}

function Stat({ label, value, detail }) {
  return (
    <div className="rounded-xl border border-line bg-ink-800 p-4">
      <p className="text-xs uppercase tracking-wide text-muted">{label}</p>
      <p className="mt-1 text-2xl font-semibold">{value}</p>
      {detail && <p className="mt-1 text-[11px] leading-4 text-muted">{detail}</p>}
    </div>
  );
}

function Panel({ title, children }) {
  return (
    <div className="rounded-xl border border-line bg-ink-800 p-4">
      <p className="mb-3 text-sm font-medium text-white/70">{title}</p>
      {children}
    </div>
  );
}

function Overview({ data }) {
  // Every figure below comes from SQL aggregates over the whole table. It is
  // deliberately not computed from a rows array: the previous version summed the
  // 500-row log window the route used to ship, so each of these silently meant
  // "over the newest 500".
  const {
    totalCostCents,
    estimatedCostCents,
    deletedCostCents,
    totalGenerations,
    byKind,
    byModel,
    overTime,
    boards,
  } = data.stats;

  const costPerUser = data.users
    .filter((u) => u.genCount > 0)
    .map((u) => ({ name: u.name || u.email, cost: u.costCents / 100, color: u.color || "#34d399" }));

  // Chart wants MM-DD; the wire format is a full UTC date so it stays sortable.
  const overTimeChart = overTime.map((d) => ({ day: d.day.slice(5), count: d.count }));

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <Stat
          label="Recorded spend"
          value={estimatedCostCents > 0 ? `≈${formatCost(totalCostCents)}` : formatCost(totalCostCents)}
          detail={`${spendBreakdown(data.stats)}${
            deletedCostCents > 0 ? ` · ${formatCost(deletedCostCents)} more on deleted jobs` : ""
          }`}
        />
        <Stat label="Generations" value={totalGenerations.toLocaleString()} />
        <Stat label="Users" value={String(data.users.length)} />
        <Stat
          label="Avg / generation"
          value={`${estimatedCostCents > 0 ? "≈" : ""}${formatCost(
            totalGenerations ? Math.round(totalCostCents / totalGenerations) : 0
          )}`}
          detail="Recorded cost; may include provider estimates"
        />
      </div>

      {boards && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4" data-testid="board-stats">
          <Stat label="Boards" value={boards.total.toLocaleString()} detail={`${boards.createdLast30Days} created in 30 days`} />
          <Stat label="Active boards" value={boards.activeLast30Days.toLocaleString()} detail="Edited in the last 30 days" />
          <Stat label="Board editors" value={boards.editorsLast30Days.toLocaleString()} detail={`${boards.changesLast30Days.toLocaleString()} changes in 30 days`} />
          <Stat label="Board AI jobs" value={boards.aiJobs.toLocaleString()} detail={`${boards.aiJobsLast30Days} in 30 days`} />
        </div>
      )}

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Panel title="Cost per user ($)">
          <ResponsiveContainer width="100%" height={240}>
            <BarChart data={costPerUser}>
              <CartesianGrid strokeDasharray="3 3" stroke="#ffffff14" />
              <XAxis dataKey="name" stroke="#ffffff66" fontSize={11} />
              <YAxis stroke="#ffffff66" fontSize={11} />
              <Tooltip contentStyle={TOOLTIP} />
              <Bar dataKey="cost" radius={[4, 4, 0, 0]}>
                {costPerUser.map((u, i) => (
                  <Cell key={i} fill={u.color} />
                ))}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </Panel>

        <Panel title="Generations over time">
          <ResponsiveContainer width="100%" height={240}>
            <LineChart data={overTimeChart}>
              <CartesianGrid strokeDasharray="3 3" stroke="#ffffff14" />
              <XAxis dataKey="day" stroke="#ffffff66" fontSize={11} />
              <YAxis stroke="#ffffff66" fontSize={11} allowDecimals={false} />
              <Tooltip contentStyle={TOOLTIP} />
              <Line type="monotone" dataKey="count" stroke="#34d399" strokeWidth={2} dot={false} />
            </LineChart>
          </ResponsiveContainer>
        </Panel>

        <Panel title="By type">
          <ResponsiveContainer width="100%" height={240}>
            <PieChart>
              <Pie data={byKind} dataKey="value" nameKey="name" outerRadius={90} label>
                {byKind.map((_, i) => (
                  <Cell key={i} fill={CHART_COLORS[i % CHART_COLORS.length]} />
                ))}
              </Pie>
              <Tooltip contentStyle={TOOLTIP} />
            </PieChart>
          </ResponsiveContainer>
        </Panel>

        <Panel title="By model">
          <ResponsiveContainer width="100%" height={240}>
            <BarChart data={byModel}>
              <CartesianGrid strokeDasharray="3 3" stroke="#ffffff14" />
              <XAxis dataKey="name" stroke="#ffffff66" fontSize={11} />
              <YAxis stroke="#ffffff66" fontSize={11} allowDecimals={false} />
              <Tooltip contentStyle={TOOLTIP} />
              <Bar dataKey="value" fill="#60a5fa" radius={[4, 4, 0, 0]} />
            </BarChart>
          </ResponsiveContainer>
        </Panel>
      </div>

      <HiggsfieldTokenCard available={data.operations?.higgsfieldToken !== false} />
    </div>
  );
}

/** Recovery card: when the Higgsfield OAuth token family dies (generations
 *  fail with "token refresh failed"), run `npm run hf:login` locally and
 *  paste the resulting .higgsfield-mcp-token.json here. */
function HiggsfieldTokenCard({ available }) {
  const [value, setValue] = useState("");
  const [state, setState] = useState("idle");
  const [message, setMessage] = useState("");

  const save = async () => {
    setState("saving");
    try {
      const parsed = JSON.parse(value);
      const res = await apiFetch("/api/admin/set-token", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(parsed),
      });
      const j = await res.json().catch(() => ({}));
      if (j?.code === OPERATION_OFF) {
        setState("off");
        return;
      }
      if (!res.ok) throw new Error(apiErrorMessage(j, res.status));
      setState("ok");
      setMessage("Token seeded — Higgsfield generations should work now.");
      setValue("");
    } catch (e) {
      setState("error");
      setMessage(e?.message || "Failed.");
    }
  };

  if (!available || state === "off") {
    return (
      <Panel title="Higgsfield MCP token">
        <OperationOff>
          Off on this deployment. No Higgsfield model is offered, so there is nothing to re-seed, and the token is a
          provider credential this page should not store.
        </OperationOff>
      </Panel>
    );
  }

  return (
    <Panel title="Higgsfield MCP token">
      <p className="mb-2 text-xs text-white/45">
        If Higgsfield generations fail with “token refresh failed”, run{" "}
        <code className="rounded bg-ink-700 px-1">npm run hf:login</code> on any machine
        and paste the contents of <code className="rounded bg-ink-700 px-1">.higgsfield-mcp-token.json</code>{" "}
        below to re-seed production.
      </p>
      <div className="flex items-start gap-2">
        <textarea
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder='{"access_token": "...", "refresh_token": "...", "client_id": "..."}'
          rows={3}
          className="flex-1 rounded-lg border border-line bg-ink-700 px-2.5 py-1.5 font-mono text-xs outline-none focus:border-brand/40"
        />
        <button
          onClick={save}
          disabled={!value.trim() || state === "saving"}
          className="rounded-lg border border-line bg-ink-700 px-3 py-1.5 text-sm text-white/80 hover:text-white disabled:opacity-40"
        >
          {state === "saving" ? "Saving…" : "Seed"}
        </button>
      </div>
      {message && (
        <p className={cn("mt-2 text-xs", state === "error" ? "text-red-400" : "text-brand")}>
          {message}
        </p>
      )}
    </Panel>
  );
}

const TOOLTIP = {
  background: "#15151a",
  border: "1px solid #ffffff1a",
  borderRadius: 8,
  fontSize: 12,
};

function UsersTab({
  data,
  reload,
  currentUserId,
}

) {
  const [adding, setAdding] = useState(false);
  const [form, setForm] = useState({ email: "", password: "", name: "", role: "user" });
  const [creating, setCreating] = useState(false);
  const [createNotice, setCreateNotice] = useState(null);
  const [notice, setNotice] = useState(null);
  const [resetUser, setResetUser] = useState(null);
  const [limitsUser, setLimitsUser] = useState(null);
  const [pendingAction, setPendingAction] = useState(null);
  const [actionBusy, setActionBusy] = useState(false);

  const create = async (event) => {
    event.preventDefault();
    if (form.password.length < 8 || form.password.length > 128) {
      setCreateNotice({
        kind: "error",
        text: "Password must be between 8 and 128 characters.",
      });
      return;
    }
    setCreating(true);
    setCreateNotice(null);
    try {
      const response = await apiFetch("/api/admin/users", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(form),
      });
      const json = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(json, response.status, "Could not create the user."));
      setForm({ email: "", password: "", name: "", role: "user" });
      setAdding(false);
      setNotice({ kind: "success", text: "User created." });
      reload();
    } catch (error) {
      setCreateNotice({
        kind: "error",
        text: error instanceof Error ? error.message : "Could not create the user.",
      });
    } finally {
      setCreating(false);
    }
  };

  const patchUser = async (
    id,
    body,
    successMessage
  ) => {
    setNotice(null);
    try {
      const response = await apiFetch("/api/admin/users", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id, ...body }),
      });
      const json = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(json, response.status, "Could not update the user."));
      setNotice({ kind: "success", text: successMessage });
      reload();
      return true;
    } catch (error) {
      setNotice({
        kind: "error",
        text: error instanceof Error ? error.message : "Could not update the user.",
      });
      return false;
    }
  };

  const deleteUser = async (user) => {
    setNotice(null);
    try {
      const response = await apiFetch(`/api/admin/users?id=${encodeURIComponent(user.id)}`, {
        method: "DELETE",
      });
      const json = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(json, response.status, "Could not delete the user."));
      setNotice({ kind: "success", text: `${user.name || user.email} was deleted.` });
      reload();
      return true;
    } catch (error) {
      setNotice({
        kind: "error",
        text: error instanceof Error ? error.message : "Could not delete the user.",
      });
      return false;
    }
  };

  const confirmAction = async () => {
    if (!pendingAction) return;
    setActionBusy(true);
    const { kind, user } = pendingAction;
    const ok =
      kind === "delete"
        ? await deleteUser(user)
        : await patchUser(
            user.id,
            { isActive: !user.isActive },
            user.isActive ? "Account disabled." : "Account enabled."
          );
    setActionBusy(false);
    if (ok) setPendingAction(null);
  };

  const userRows = data.users.map((user) => ({
    user,
    isSelf: user.id === currentUserId,
  }));

  return (
    <div className="space-y-3">
      <div className="flex min-h-9 flex-wrap items-center justify-between gap-2">
        <AdminNoticeLine notice={notice} />
        <button
          type="button"
          onClick={() => {
            setAdding((value) => !value);
            setCreateNotice(null);
          }}
          aria-expanded={adding}
          aria-controls="new-user-form"
          className="ml-auto flex items-center gap-1.5 rounded-lg bg-white px-3 py-2 text-sm font-semibold text-ink-900 transition hover:bg-white/90"
        >
          {adding ? <X className="h-4 w-4" /> : <Plus className="h-4 w-4" />}
          {adding ? "Cancel" : "New user"}
        </button>
      </div>

      <AnimatePresence initial={false}>
        {adding && (
          <motion.form
            id="new-user-form"
            onSubmit={create}
            initial={{ opacity: 0, height: 0, y: -8 }}
            animate={{ opacity: 1, height: "auto", y: 0 }}
            exit={{ opacity: 0, height: 0, y: -8 }}
            transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
            className="overflow-hidden"
          >
            <div className="grid grid-cols-1 gap-2 rounded-xl border border-line bg-ink-800 p-3 sm:grid-cols-2 lg:grid-cols-[1.25fr_1fr_1fr_0.7fr_auto]">
              <input
                type="email"
                placeholder="Email"
                aria-label="Email"
                value={form.email}
                onChange={(event) => setForm({ ...form, email: event.target.value })}
                className="rounded-lg border border-line bg-ink-700 px-2.5 py-2 text-sm outline-none transition focus:border-white/25"
                required
              />
              <input
                placeholder="Name"
                aria-label="Name"
                value={form.name}
                onChange={(event) => setForm({ ...form, name: event.target.value })}
                className="rounded-lg border border-line bg-ink-700 px-2.5 py-2 text-sm outline-none transition focus:border-white/25"
              />
              <input
                type="password"
                placeholder="Password"
                aria-label="Password"
                autoComplete="new-password"
                minLength={8}
                maxLength={128}
                value={form.password}
                onChange={(event) => setForm({ ...form, password: event.target.value })}
                className="rounded-lg border border-line bg-ink-700 px-2.5 py-2 text-sm outline-none transition focus:border-white/25"
                required
              />
              <select
                value={form.role}
                aria-label="Role"
                onChange={(event) => setForm({ ...form, role: event.target.value })}
                className="rounded-lg border border-line bg-ink-700 px-2.5 py-2 text-sm outline-none transition focus:border-white/25"
              >
                <option value="user">user</option>
                <option value="admin">admin</option>
              </select>
              <button
                type="submit"
                disabled={creating || !form.email || !form.password}
                className="flex items-center justify-center gap-2 rounded-lg bg-white px-4 py-2 text-sm font-semibold text-ink-900 transition hover:bg-white/90 disabled:opacity-45 sm:col-span-2 lg:col-span-1"
              >
                {creating && <Loader2 className="h-4 w-4 animate-spin" />}
                Create
              </button>
              {createNotice && (
                <div className="sm:col-span-2 lg:col-span-5">
                  <AdminNoticeLine notice={createNotice} />
                </div>
              )}
            </div>
          </motion.form>
        )}
      </AnimatePresence>

      <div className="space-y-2 sm:hidden">
        {userRows.map(({ user, isSelf }) => (
          <div key={user.id} className="rounded-xl border border-line bg-ink-800 p-3">
            <div className="flex min-w-0 items-center gap-3">
              <AdminAvatar user={user} className="h-10 w-10 text-sm" />
              <div className="min-w-0 flex-1">
                <p className="truncate text-sm font-medium">
                  {user.name || user.email}
                  {isSelf && <span className="ml-1.5 text-xs font-normal text-muted">You</span>}
                </p>
                <p className="truncate text-xs text-muted">{user.email}</p>
              </div>
              <button
                type="button"
                onClick={() => setPendingAction({ kind: "status", user })}
                disabled={isSelf}
                className={cn(
                  "rounded px-2 py-1 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-40",
                  user.isActive
                    ? "bg-emerald-500/15 text-emerald-300"
                    : "bg-white/10 text-white/50"
                )}
                title={isSelf ? "You cannot disable your own account" : undefined}
              >
                {user.isActive ? "Active" : "Disabled"}
              </button>
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-line pt-3">
              <select
                value={user.role}
                disabled={isSelf}
                aria-label={`Role for ${user.name || user.email}`}
                onChange={(event) =>
                  patchUser(user.id, { role: event.target.value }, "Role updated.")
                }
                className="rounded-lg border border-line bg-ink-700 px-2 py-1.5 text-xs disabled:cursor-not-allowed disabled:opacity-45"
                title={isSelf ? "You cannot change your own role" : undefined}
              >
                <option value="user">user</option>
                <option value="admin">admin</option>
              </select>
              <span className="text-xs text-white/45">
                {user.genCount} gens · {user.estimatedCostCents > 0 ? "≈" : ""}{formatCost(user.costCents)}
              </span>
              <UserActions
                user={user}
                isSelf={isSelf}
                onLimits={() => setLimitsUser(user)}
                onReset={() => setResetUser(user)}
                onDelete={() => setPendingAction({ kind: "delete", user })}
                className="ml-auto"
              />
            </div>
          </div>
        ))}
      </div>

      <div className="scroll-thin hidden overflow-x-auto rounded-xl border border-line sm:block">
        <table className="w-full min-w-[760px] text-sm">
          <thead className="bg-ink-800 text-left text-xs uppercase tracking-wide text-muted">
            <tr>
              <th className="px-3 py-2">User</th>
              <th className="px-3 py-2">Role</th>
              <th className="px-3 py-2">Gens</th>
              <th className="px-3 py-2">Cost</th>
              <th className="px-3 py-2">Status</th>
              <th className="px-3 py-2"><span className="sr-only">Actions</span></th>
            </tr>
          </thead>
          <tbody>
            {userRows.map(({ user, isSelf }) => (
              <tr key={user.id} className="border-t border-line">
                <td className="px-3 py-2">
                  <div className="flex min-w-0 items-center gap-2.5">
                    <AdminAvatar user={user} className="h-8 w-8 text-xs" />
                    <div className="min-w-0">
                      <p className="max-w-[220px] truncate font-medium">
                        {user.name || user.email}
                        {isSelf && <span className="ml-1.5 text-xs font-normal text-muted">You</span>}
                      </p>
                      <p className="max-w-[220px] truncate text-xs text-muted">{user.email}</p>
                    </div>
                  </div>
                </td>
                <td className="px-3 py-2">
                  <select
                    value={user.role}
                    disabled={isSelf}
                    aria-label={`Role for ${user.name || user.email}`}
                    onChange={(event) =>
                      patchUser(user.id, { role: event.target.value }, "Role updated.")
                    }
                    className="rounded-lg border border-line bg-ink-700 px-2 py-1 text-xs disabled:cursor-not-allowed disabled:opacity-45"
                    title={isSelf ? "You cannot change your own role" : undefined}
                  >
                    <option value="user">user</option>
                    <option value="admin">admin</option>
                  </select>
                </td>
                <td className="px-3 py-2 tabular-nums">{user.genCount}</td>
                <td className="px-3 py-2 tabular-nums">
                  <span>{user.estimatedCostCents > 0 ? "≈" : ""}{formatCost(user.costCents)}</span>
                  <span className="mt-0.5 block text-[10px] text-muted">{spendBreakdown(user)}</span>
                </td>
                <td className="px-3 py-2">
                  <button
                    type="button"
                    onClick={() => setPendingAction({ kind: "status", user })}
                    disabled={isSelf}
                    className={cn(
                      "rounded px-2 py-1 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-40",
                      user.isActive
                        ? "bg-emerald-500/15 text-emerald-300"
                        : "bg-white/10 text-white/50"
                    )}
                    title={isSelf ? "You cannot disable your own account" : undefined}
                  >
                    {user.isActive ? "Active" : "Disabled"}
                  </button>
                </td>
                <td className="px-3 py-2">
                  <UserActions
                    user={user}
                    isSelf={isSelf}
                    onLimits={() => setLimitsUser(user)}
                    onReset={() => setResetUser(user)}
                    onDelete={() => setPendingAction({ kind: "delete", user })}
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <AnimatePresence>
        {resetUser && (
          <PasswordResetDialog
            key={`password-${resetUser.id}`}
            user={resetUser}
            onClose={() => setResetUser(null)}
            onReset={async (password) => {
              try {
                const response = await apiFetch("/api/admin/users", {
                  method: "PATCH",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ id: resetUser.id, password }),
                });
                const json = await response.json().catch(() => ({}));
                if (!response.ok) return apiErrorMessage(json, response.status, "Could not reset the password.");
                setNotice({ kind: "success", text: "Password reset." });
                setResetUser(null);
                reload();
                return null;
              } catch {
                return "Could not reset the password.";
              }
            }}
          />
        )}
        {pendingAction && (
          <ConfirmUserActionDialog
            key={`${pendingAction.kind}-${pendingAction.user.id}`}
            action={pendingAction}
            busy={actionBusy}
            onClose={() => !actionBusy && setPendingAction(null)}
            onConfirm={confirmAction}
          />
        )}
        {limitsUser && (
          <UserLimitsModal
            key={`limits-${limitsUser.id}`}
            user={limitsUser}
            globalLimits={data.limits}
            onClose={() => setLimitsUser(null)}
            onSaved={reload}
          />
        )}
      </AnimatePresence>
    </div>
  );
}

function AdminAvatar({ user, className }) {
  return (
    <span
      className={cn(
        "relative grid shrink-0 place-items-center overflow-hidden rounded-full font-semibold text-ink-900 ring-1 ring-white/10",
        className
      )}
      style={{ background: user.color || "#34d399" }}
    >
      {(user.name || user.email).charAt(0).toUpperCase()}
      {user.avatarUrl && (
        <img src={user.avatarUrl} alt="" className="absolute inset-0 h-full w-full object-cover" />
      )}
    </span>
  );
}

function UserActions({
  user,
  isSelf,
  onLimits,
  onReset,
  onDelete,
  className,
}

) {
  return (
    <div className={cn("flex justify-end gap-1", className)}>
      <button
        type="button"
        onClick={onLimits}
        aria-label={`Limits for ${user.name || user.email}`}
        title="Limits and agent access"
        className="grid h-8 w-8 place-items-center rounded-lg text-white/55 transition hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30"
      >
        <SlidersHorizontal className="h-4 w-4" />
      </button>
      <button
        type="button"
        onClick={onReset}
        disabled={isSelf}
        aria-label={
          isSelf
            ? "Use Account settings to change your password"
            : `Reset password for ${user.name || user.email}`
        }
        title={isSelf ? "Use Account settings to change your password" : "Reset password"}
        className="grid h-8 w-8 place-items-center rounded-lg text-white/55 transition hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30 disabled:cursor-not-allowed disabled:opacity-30"
      >
        <KeyRound className="h-4 w-4" />
      </button>
      <button
        type="button"
        onClick={onDelete}
        disabled={isSelf}
        aria-label={`Delete ${user.name || user.email}`}
        title={isSelf ? "You cannot delete your own account" : "Delete user"}
        className="grid h-8 w-8 place-items-center rounded-lg text-white/55 transition hover:bg-red-500/15 hover:text-red-300 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30 disabled:cursor-not-allowed disabled:opacity-30"
      >
        <Trash2 className="h-4 w-4" />
      </button>
    </div>
  );
}

function PasswordResetDialog({
  user,
  onClose,
  onReset,
}

) {
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState(null);
  const inputRef = useRef(null);

  const submit = async (event) => {
    event.preventDefault();
    if (password.length < 8 || password.length > 128) {
      setNotice({ kind: "error", text: "Password must be between 8 and 128 characters." });
      return;
    }
    if (password !== confirm) {
      setNotice({ kind: "error", text: "Passwords do not match." });
      return;
    }
    setBusy(true);
    setNotice(null);
    const error = await onReset(password);
    if (error) setNotice({ kind: "error", text: error });
    setBusy(false);
  };

  return (
    <AdminModal title="Reset password" onClose={() => !busy && onClose()} initialFocusRef={inputRef}>
      <form onSubmit={submit} className="space-y-4">
        <p className="text-sm leading-5 text-white/55">
          Set a new password for <span className="font-medium text-white">{user.name || user.email}</span>.
          Their current password is never shown.
        </p>
        <label className="block space-y-1.5">
          <span className="text-xs font-medium text-white/60">New password</span>
          <input
            ref={inputRef}
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            autoComplete="new-password"
            minLength={8}
            maxLength={128}
            disabled={busy}
            className="w-full rounded-lg border border-line bg-ink-700 px-3 py-2.5 text-sm outline-none transition focus:border-white/25 focus:ring-2 focus:ring-white/10 disabled:opacity-50"
            required
          />
        </label>
        <label className="block space-y-1.5">
          <span className="text-xs font-medium text-white/60">Confirm new password</span>
          <input
            type="password"
            value={confirm}
            onChange={(event) => setConfirm(event.target.value)}
            autoComplete="new-password"
            minLength={8}
            maxLength={128}
            disabled={busy}
            className="w-full rounded-lg border border-line bg-ink-700 px-3 py-2.5 text-sm outline-none transition focus:border-white/25 focus:ring-2 focus:ring-white/10 disabled:opacity-50"
            required
          />
        </label>
        <AdminNoticeLine notice={notice} />
        <div className="flex justify-end gap-2 border-t border-line pt-4">
          <button
            type="button"
            onClick={onClose}
            disabled={busy}
            className="rounded-lg px-3 py-2 text-sm text-white/60 transition hover:bg-white/[0.06] hover:text-white disabled:opacity-40"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={busy || !password || !confirm}
            className="flex items-center gap-2 rounded-lg bg-white px-3.5 py-2 text-sm font-semibold text-ink-900 transition hover:bg-white/90 disabled:opacity-45"
          >
            {busy && <Loader2 className="h-4 w-4 animate-spin" />}
            Reset password
          </button>
        </div>
      </form>
    </AdminModal>
  );
}

/** Every registered limit (src/lib/limits.ts) for one user, each with its
 *  own override field — the whole point of the registry pattern is that
 *  this component never needs to change when a new limit type is added; it
 *  just renders one more row. */
function UserLimitsModal({
  user,
  globalLimits,
  onClose,
  onSaved,
}

) {
  const [values, setValues] = useState(() => {
    const init = {};
    for (const def of USER_LIMIT_DEFINITIONS) {
      const override = user.limits[def.key];
      init[def.key] = override != null ? String(override) : "";
    }
    return init;
  });
  // What's actually persisted, tracked locally rather than read back off the
  // `user` prop — mutating a prop object is the wrong way to reflect a save,
  // and onSaved() (a background reload()) won't hand this modal a fresh
  // `user` object anyway, since `limitsUser` in the parent is a separate
  // snapshot that reload() doesn't touch.
  const [savedOverrides, setSavedOverrides] = useState(() => {
    const init = {};
    for (const def of USER_LIMIT_DEFINITIONS) init[def.key] = user.limits[def.key] ?? null;
    return init;
  });
  const [busyKey, setBusyKey] = useState(null);
  const [savedKey, setSavedKey] = useState(null);
  const [notice, setNotice] = useState(null);

  const save = async (def) => {
    const raw = values[def.key].trim();
    const nextValue = raw === "" ? null : Math.round(Number(raw));
    if (nextValue === savedOverrides[def.key]) return;
    if (nextValue !== null && (!Number.isFinite(nextValue) || nextValue < def.min || (def.max != null && nextValue > def.max))) {
      setNotice({ kind: "error", text: `Invalid ${def.label.toLowerCase()}.` });
      return;
    }
    setBusyKey(def.key);
    setNotice(null);
    try {
      const res = await apiFetch("/api/admin/user-limits", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ userId: user.id, key: def.key, value: nextValue }),
      });
      const json = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiErrorMessage(json, res.status, "Could not update the limit."));
      setSavedOverrides((s) => ({ ...s, [def.key]: nextValue }));
      onSaved();
      setSavedKey(def.key);
      setTimeout(() => setSavedKey((k) => (k === def.key ? null : k)), 2000);
    } catch (error) {
      setNotice({
        kind: "error",
        text: error instanceof Error ? error.message : "Could not update the limit.",
      });
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <AdminModal title={`Limits for ${user.name || user.email}`} onClose={onClose}>
      <div className="space-y-4">
        <AgentAccessControls user={user} onSaved={onSaved} />
        <p className="text-sm leading-5 text-white/55">
          Leave a field blank to use the global default (Limits tab). A value
          here overrides it for this user specifically.
        </p>
        {USER_LIMIT_DEFINITIONS.map((def) => (
          <div key={def.key} className="rounded-xl border border-line p-3">
            <label className="mb-1 block text-sm font-medium text-white">{def.label}</label>
            <p className="mb-2 text-xs leading-5 text-white/45">{def.description}</p>
            <div className="flex items-center gap-2">
              <input
                type="number"
                min={def.min}
                max={def.max}
                value={values[def.key]}
                placeholder={globalLimits[def.key] == null && def.unsetLabel ? def.unsetLabel : `Default (${globalLimits[def.key]?.toLocaleString() ?? def.defaultValue.toLocaleString()})`}
                onChange={(e) => setValues((v) => ({ ...v, [def.key]: e.target.value }))}
                onBlur={() => save(def)}
                disabled={busyKey === def.key}
                className="w-40 rounded-lg border border-line bg-ink-700 px-2 py-1.5 text-sm outline-none placeholder:text-white/30 focus:border-brand/40 disabled:opacity-50"
              />
              <span className="text-xs text-muted">{def.unit}</span>
              {busyKey === def.key && <Loader2 className="h-3.5 w-3.5 animate-spin text-white/40" />}
              {savedKey === def.key && <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />}
            </div>
          </div>
        ))}
        <AdminNoticeLine notice={notice} />
        <div className="flex justify-end border-t border-line pt-4">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg px-3 py-2 text-sm text-white/60 transition hover:bg-white/[0.06] hover:text-white"
          >
            Done
          </button>
        </div>
      </div>
    </AdminModal>
  );
}

/** Agent (MCP) opt-in for one user, off by default, plus the emergency revoke of every token and app. */
function AgentAccessControls({ user, onSaved }) {
  const [enabled, setEnabled] = useState(Boolean(user.agentAccess?.enabled));
  const [grants, setGrants] = useState(user.agentAccess?.activeGrants ?? 0);
  const [busy, setBusy] = useState(null);
  const [confirming, setConfirming] = useState(false);
  const [notice, setNotice] = useState(null);
  const labelId = useId();

  const post = async (path, body, kind) => {
    setBusy(kind);
    setNotice(null);
    try {
      const res = await apiFetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ userId: user.id, ...body }),
      });
      const json = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiErrorMessage(json, res.status, "Could not update agent access."));
      onSaved();
      return json;
    } catch (error) {
      setNotice({ kind: "error", text: error instanceof Error ? error.message : "Could not update agent access." });
      return null;
    } finally {
      setBusy(null);
    }
  };

  const toggle = async () => {
    const json = await post("/api/admin/agent-access", { enabled: !enabled }, "toggle");
    if (json) setEnabled(json.enabled);
  };

  const revokeAll = async () => {
    const json = await post("/api/admin/agent-access/revoke", {}, "revoke");
    setConfirming(false);
    if (json) {
      setGrants(0);
      setNotice({ kind: "success", text: `Revoked ${json.revoked} token${json.revoked === 1 ? "" : "s"}.` });
    }
  };

  return (
    <div className="space-y-3 rounded-xl border border-line p-3">
      <div className="flex items-start gap-3">
        <Bot className="mt-0.5 h-4 w-4 shrink-0 text-white/55" />
        <div className="min-w-0 flex-1">
          <p id={labelId} className="text-sm font-medium text-white">Agent access (MCP)</p>
          <p className="text-xs leading-5 text-white/45">
            Lets this user connect AI agents such as Claude, ChatGPT or Cursor that browse and generate on their behalf,
            within the agent limits below. Off by default.
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-labelledby={labelId}
          onClick={toggle}
          disabled={busy !== null}
          className={cn(
            "relative mt-0.5 h-6 w-11 shrink-0 rounded-full transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30 disabled:opacity-50",
            enabled ? "bg-emerald-500" : "bg-white/15"
          )}
        >
          <span
            className={cn(
              "absolute left-0.5 top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform",
              enabled ? "translate-x-5" : "translate-x-0"
            )}
          />
        </button>
      </div>
      <div className="flex min-h-8 flex-wrap items-center justify-between gap-2 border-t border-line pt-3">
        <span className="text-xs text-white/50">
          {grants === 0 ? "No active tokens or apps" : `${grants} active token${grants === 1 ? "" : "s"} or app${grants === 1 ? "" : "s"}`}
        </span>
        {confirming ? (
          <span className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => setConfirming(false)}
              disabled={busy !== null}
              className="h-8 rounded-lg px-2.5 text-xs text-white/60 transition hover:bg-white/[0.06] hover:text-white"
            >
              Keep
            </button>
            <button
              type="button"
              onClick={revokeAll}
              disabled={busy !== null}
              className="flex h-8 items-center gap-1.5 rounded-lg bg-red-500/90 px-3 text-xs font-semibold text-white transition hover:bg-red-500 disabled:opacity-60"
            >
              {busy === "revoke" && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
              Revoke all now
            </button>
          </span>
        ) : (
          <button
            type="button"
            onClick={() => setConfirming(true)}
            disabled={grants === 0 || busy !== null}
            className="h-8 rounded-lg border border-line px-3 text-xs font-medium text-white/70 transition hover:border-red-400/40 hover:bg-red-500/10 hover:text-red-200 disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:border-line disabled:hover:bg-transparent disabled:hover:text-white/70"
          >
            Revoke all agent tokens
          </button>
        )}
      </div>
      {notice && <AdminNoticeLine notice={notice} />}
    </div>
  );
}

function ConfirmUserActionDialog({
  action,
  busy,
  onClose,
  onConfirm,
}

) {
  const confirmRef = useRef(null);
  const isDelete = action.kind === "delete";
  const isDisable = action.kind === "status" && action.user.isActive;
  const verb = isDelete ? "Delete" : isDisable ? "Disable" : "Enable";
  const Icon = isDelete ? Trash2 : isDisable ? UserX : UserCheck;

  return (
    <AdminModal title={`${verb} account?`} onClose={onClose} initialFocusRef={confirmRef}>
      <div className="space-y-4">
        <p className="text-sm leading-5 text-white/55">
          {isDelete ? (
            <>This permanently deletes <span className="font-medium text-white">{action.user.name || action.user.email}</span>.</>
          ) : (
            <>
              {isDisable ? "Disabling" : "Enabling"} <span className="font-medium text-white">{action.user.name || action.user.email}</span>{" "}
              {isDisable ? "blocks future sign-ins without deleting their data." : "restores their access."}
            </>
          )}
        </p>
        <div className="flex justify-end gap-2 border-t border-line pt-4">
          <button
            type="button"
            onClick={onClose}
            disabled={busy}
            className="rounded-lg px-3 py-2 text-sm text-white/60 transition hover:bg-white/[0.06] hover:text-white disabled:opacity-40"
          >
            Cancel
          </button>
          <button
            ref={confirmRef}
            type="button"
            onClick={onConfirm}
            disabled={busy}
            className={cn(
              "flex items-center gap-2 rounded-lg px-3.5 py-2 text-sm font-semibold transition disabled:opacity-45",
              isDelete || isDisable
                ? "bg-red-500 text-white hover:bg-red-400"
                : "bg-white text-ink-900 hover:bg-white/90"
            )}
          >
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Icon className="h-4 w-4" />}
            {verb}
          </button>
        </div>
      </div>
    </AdminModal>
  );
}

function AdminModal({
  title,
  onClose,
  initialFocusRef,
  children,
}

) {
  const titleId = useId();
  const dialogRef = useRef(null);
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    const previousFocus = document.activeElement ;
    const frame = requestAnimationFrame(() => {
      initialFocusRef?.current?.focus();
      if (!initialFocusRef?.current) {
        dialogRef.current?.querySelector("button, input")?.focus();
      }
    });
    const onKeyDown = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const focusable = Array.from(
        dialogRef.current?.querySelectorAll(
          'button:not([disabled]), input:not([disabled]), select:not([disabled]), [href], [tabindex]:not([tabindex="-1"])'
        ) ?? []
      );
      if (!focusable.length) return;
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
      cancelAnimationFrame(frame);
      document.removeEventListener("keydown", onKeyDown);
      previousFocus?.focus();
    };
  }, [initialFocusRef]);

  return (
    <motion.div
      className="fixed inset-0 z-[90] grid place-items-end bg-black/65 p-0 backdrop-blur-sm sm:place-items-center sm:p-4"
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.18 }}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <motion.div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        initial={{ opacity: 0, y: 24, scale: 0.985 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        exit={{ opacity: 0, y: 18, scale: 0.985 }}
        transition={{ type: "spring", stiffness: 400, damping: 36 }}
        className="w-full rounded-t-2xl border border-line bg-ink-800 shadow-pop sm:max-w-md sm:rounded-2xl"
      >
        <div className="flex h-14 items-center justify-between border-b border-line px-4">
          <h2 id={titleId} className="text-sm font-semibold">{title}</h2>
          <button
            type="button"
            onClick={onClose}
            className="grid h-8 w-8 place-items-center rounded-lg text-white/50 transition hover:bg-white/[0.07] hover:text-white"
            aria-label={`Close ${title.toLowerCase()}`}
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="p-4">{children}</div>
      </motion.div>
    </motion.div>
  );
}

function AdminNoticeLine({ notice }) {
  return (
    <span
      role="status"
      aria-live="polite"
      className={cn(
        "flex min-h-5 items-center gap-1.5 text-xs",
        notice?.kind === "error" ? "text-red-300" : "text-emerald-300"
      )}
    >
      {notice?.kind === "success" && <CheckCircle2 className="h-3.5 w-3.5" />}
      {notice?.text}
    </span>
  );
}

function LogsTab({
  data,
  usersById,
}

) {
  const [user, setUser] = useState("");
  const [kind, setKind] = useState("");
  const [model, setModel] = useState("");
  const [status, setStatus] = useState("");
  const [flagged, setFlagged] = useState(false);
  const [q, setQ] = useState("");

  const [rows, setRows] = useState([]);
  const [total, setTotal] = useState(0);
  const [totalCostCents, setTotalCostCents] = useState(0);
  const [reconciledCostCents, setReconciledCostCents] = useState(0);
  const [estimatedCostCents, setEstimatedCostCents] = useState(0);
  const [unconfirmedCostCents, setUnconfirmedCostCents] = useState(0);
  const [nextCursor, setNextCursor] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [loadingMore, setLoadingMore] = useState(false);

  // Every model that has ever run, from a SQL DISTINCT — not from the loaded
  // rows, which is why the old dropdown was missing older models.
  const models = data.stats.models;

  const params = useMemo(() => {
    const p = new URLSearchParams();
    if (user) p.set("userId", user);
    if (kind) p.set("kind", kind);
    if (model) p.set("model", model);
    if (status) p.set("status", status);
    if (flagged) p.set("flagged", "1");
    if (q.trim()) p.set("q", q.trim());
    return p.toString();
  }, [user, kind, model, status, flagged, q]);

  // Filtering happens in Postgres, so a filter change is a refetch. Search is
  // debounced; the others fire immediately since they come from a select.
  // Each reply is sequence-guarded so a slow response can't overwrite a newer
  // one — the same guard the library feed needs.
  const seq = useRef(0);
  useEffect(() => {
    const mine = ++seq.current;
    setLoading(true);
    // See the same line in ActivityLog: the cursor belongs to the previous
    // filter's result set, and keeping it lets Load more append rows from a
    // different query while this refetch is in flight.
    setNextCursor(null);
    setError("");
    const delay = q.trim() ? 300 : 0;
    const timer = setTimeout(async () => {
      try {
        const res = await apiFetch(`/api/admin/logs?${params}`, { cache: "no-store" });
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          if (mine !== seq.current) return;
          setRows([]);
          setTotal(0);
          setError(apiErrorMessage(body, res.status, "Could not load logs."));
          return;
        }
        const page = await res.json();
        if (mine !== seq.current) return;
        setRows(page.rows);
        setTotal(page.total);
        setTotalCostCents(page.totalCostCents);
        setReconciledCostCents(page.reconciledCostCents);
        setEstimatedCostCents(page.estimatedCostCents);
        setUnconfirmedCostCents(page.unconfirmedCostCents ?? 0);
        setNextCursor(page.nextCursor);
      } catch {
        if (mine !== seq.current) return;
        setRows([]);
        setTotal(0);
        setError("Could not load logs.");
      } finally {
        if (mine === seq.current) setLoading(false);
      }
    }, delay);
    return () => clearTimeout(timer);
    // `q` is redundant with `params` (which changes whenever it does) but is
    // read directly in the body, so it belongs here for exhaustive-deps.
  }, [params, q]);

  const loadMore = async () => {
    if (!nextCursor || loadingMore) return;
    const mine = seq.current;
    setLoadingMore(true);
    try {
      const res = await apiFetch(
        `/api/admin/logs?${params}${params ? "&" : ""}cursor=${encodeURIComponent(nextCursor)}`,
        { cache: "no-store" }
      );
      if (!res.ok) return;
      const page = await res.json();
      // A filter change while this was in flight makes the page irrelevant.
      if (mine !== seq.current) return;
      setRows((prev) => [...prev, ...page.rows]);
      setNextCursor(page.nextCursor);
    } finally {
      setLoadingMore(false);
    }
  };

  // The export is a server download: it covers every row matching the filter
  // with full prompts, not just the rows currently on screen.
  const exportHref = `/api/admin/logs?${params}${params ? "&" : ""}format=csv`;

  const sel =
    "rounded-lg border border-line bg-ink-700 px-2.5 py-1.5 text-sm outline-none focus:border-brand/40";

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <select value={user} onChange={(e) => setUser(e.target.value)} className={sel}>
          <option value="">All users</option>
          {data.users.map((u) => (
            <option key={u.id} value={u.id}>
              {u.name || u.email}
            </option>
          ))}
        </select>
        <select value={kind} onChange={(e) => setKind(e.target.value)} className={sel}>
          <option value="">All types</option>
          <option value="image">image</option>
          <option value="video">video</option>
        </select>
        <select value={model} onChange={(e) => setModel(e.target.value)} className={sel}>
          <option value="">All models</option>
          {models.map((m) => (
            <option key={m} value={m}>
              {m}
            </option>
          ))}
        </select>
        <select value={status} onChange={(e) => setStatus(e.target.value)} className={sel}>
          <option value="">All statuses</option>
          <option value="succeeded">succeeded</option>
          <option value="running">running</option>
          <option value="queued">queued</option>
          <option value="failed">failed</option>
        </select>
        <label
          className={cn(
            "flex cursor-pointer items-center gap-2 rounded-lg border px-2.5 py-1.5 text-sm",
            flagged
              ? "border-amber-400/35 bg-amber-400/10 text-amber-200"
              : "border-line bg-ink-700 text-white/65"
          )}
        >
          <input
            type="checkbox"
            checked={flagged}
            onChange={(e) => setFlagged(e.target.checked)}
            className="accent-amber-400"
          />
          Flagged only
        </label>
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Search prompt…"
          className={cn(sel, "flex-1")}
        />
        <a
          href={exportHref}
          className="flex items-center gap-1.5 rounded-lg border border-line bg-ink-700 px-3 py-1.5 text-sm text-white/80 hover:text-white"
        >
          <Download className="h-4 w-4" /> CSV
        </a>
      </div>

      <p className="text-xs text-muted">
        {loading ? (
          "Loading…"
        ) : (
          <>
            Showing {rows.length.toLocaleString()} of {total.toLocaleString()} entries
            {total > 0 && (
              <>
                {" "}· {estimatedCostCents > 0 ? "≈" : ""}{formatCost(totalCostCents)} recorded
                {" "}({spendBreakdown({ reconciledCostCents, estimatedCostCents, unconfirmedCostCents })})
              </>
            )}
          </>
        )}
      </p>

      {error && (
        <p role="alert" className="mb-3 text-sm text-red-300">
          {error}
        </p>
      )}

      <div className="scroll-thin overflow-x-auto rounded-xl border border-line">
        <table className="w-full min-w-[900px] text-sm">
          <thead className="bg-ink-800 text-left text-xs uppercase tracking-wide text-muted">
            <tr>
              <th className="px-3 py-2">Time</th>
              <th className="px-3 py-2">User</th>
              <th className="px-3 py-2">Type</th>
              <th className="px-3 py-2">Model</th>
              <th className="px-3 py-2">Status</th>
              <th className="px-3 py-2">Review</th>
              <th className="px-3 py-2">Cost</th>
              <th className="px-3 py-2">Prompt</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((g) => (
              <tr key={g.id} className="border-t border-line align-top">
                <td className="whitespace-nowrap px-3 py-2 text-xs text-white/55">
                  {new Date(g.createdAt).toLocaleString()}
                </td>
                <td className="px-3 py-2 text-xs">
                  {usersById[g.userId || ""]?.name || "—"}
                </td>
                <td className="px-3 py-2">{g.kind}</td>
                <td className="px-3 py-2 text-xs">{g.model}</td>
                <td className="px-3 py-2 text-xs">{g.status}</td>
                <td className="px-3 py-2 text-xs">
                  {g.flagged ? (
                    <div className="max-w-[180px] space-y-1">
                      <span className="inline-flex rounded bg-amber-400/12 px-1.5 py-0.5 font-semibold uppercase tracking-wide text-amber-200">
                        Flagged
                      </span>
                      {g.flagReason && (
                        <p className="truncate text-[11px] text-white/55" title={g.flagReason}>
                          {g.flagReason}
                        </p>
                      )}
                      {g.judgeScore && (
                        <p className="text-[10px] text-muted" title={JSON.stringify(g.judgeScore)}>
                          Judge evidence saved
                        </p>
                      )}
                    </div>
                  ) : (
                    <span className="text-white/25">—</span>
                  )}
                </td>
                <td className="px-3 py-2 tabular-nums">
                  <span title={g.priceCents !== g.costCents ? `Charged ${formatCost(g.priceCents)}` : undefined}>
                    {costLabel(g, g.costCents).text}
                  </span>
                  <span
                    className={cn(
                      "ml-1.5 whitespace-nowrap rounded px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wide",
                      COST_BASIS_TONES[costBasisForGeneration(g)]
                    )}
                    title={costLabel(g).title}
                  >
                    {costBasisForGeneration(g).replaceAll("_", " ")}
                  </span>
                </td>
                <td
                  className="max-w-[280px] truncate px-3 py-2 text-xs text-white/60"
                  title={g.prompt}
                >
                  {g.prompt}
                  {/* Prompts are cut server-side, so say so rather than letting
                      the cell imply the prompt simply ended there. */}
                  {g.promptTruncated && <span className="text-muted"> …</span>}
                </td>
              </tr>
            ))}
            {!loading && rows.length === 0 && (
              <tr className="border-t border-line">
                <td colSpan={8} className="px-3 py-8 text-center text-xs text-muted">
                  No generations match these filters.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {nextCursor && (
        <button
          onClick={loadMore}
          disabled={loadingMore}
          className="w-full rounded-lg border border-line bg-ink-700 px-3 py-2 text-sm text-white/70 hover:text-white disabled:opacity-50"
        >
          {/* max(0, …) so a rows/total disagreement can never render "Load -16
              more" — the shape the stale-cursor bug above surfaced as. */}
          {loadingMore
            ? "Loading…"
            : `Load ${Math.min(100, Math.max(0, total - rows.length))} more`}
        </button>
      )}

      <ActivityLog data={data} usersById={usersById} />
    </div>
  );
}

/** One-line human summary of an audit event's detail payload. */
function activitySummary(a) {
  const d = a.detail || {};
  switch (a.action) {
    case "delete":
      return [d.kind, d.model, d.prompt ? `“${String(d.prompt).slice(0, 80)}…”` : null]
        .filter(Boolean)
        .join(" · ");
    case "delete_asset":
      return [d.kind, d.name && `"${d.name}"`, d.slug && `@${d.slug}`]
        .filter(Boolean)
        .join(" · ");
    case "delete_project":
      return `project ${d.projectId ?? ""}`;
    case "delete_folder":
      return `folder ${d.folderId ?? ""} in project ${d.projectId ?? ""}`;
    case "generate":
      return [d.kind, d.model, d.costCents != null ? formatCost(Number(d.costCents)) : null]
        .filter(Boolean)
        .join(" · ");
    case "mcp_token_issued":
      return [d.kind === "pat" ? `token "${d.name}"` : d.clientName, (d.scopes || []).join(" ")].filter(Boolean).join(" · ");
    case "mcp_consent_granted":
      return [d.clientName, d.dailyCapCents != null ? `${formatCost(Number(d.dailyCapCents))}/day` : null].filter(Boolean).join(" · ");
    case "mcp_token_revoked":
      return [d.kind, d.reason].filter(Boolean).join(" · ");
    case "admin_mcp_access_updated":
      return `agent access ${d.enabled ? "on" : "off"} for ${d.targetUserId ?? ""}`;
    case "admin_mcp_tokens_revoked":
      return `revoked ${d.revoked ?? 0} agent tokens for ${d.targetUserId ?? ""}`;
    default:
      return d && Object.keys(d).length ? JSON.stringify(d).slice(0, 100) : "";
  }
}

function ActivityLog({
  data,
  usersById,
}

) {
  const [action, setAction] = useState("");
  const [user, setUser] = useState("");

  const [rows, setRows] = useState([]);
  const [total, setTotal] = useState(0);
  const [actions, setActions] = useState([]);
  const [nextCursor, setNextCursor] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [loadingMore, setLoadingMore] = useState(false);

  const params = useMemo(() => {
    const p = new URLSearchParams();
    if (action) p.set("action", action);
    if (user) p.set("userId", user);
    return p.toString();
  }, [action, user]);

  // Filtering happens in Postgres, so a filter change is a refetch, and each
  // reply is sequence-guarded so a slow response can't paint over a newer one.
  // Both filters come from a select, so there is nothing to debounce.
  const seq = useRef(0);
  useEffect(() => {
    const mine = ++seq.current;
    setLoading(true);
    // Drop the cursor before the refetch, not after it resolves. A cursor
    // belongs to the result set it came from, so leaving it in place lets Load
    // more page the *previous* filter while this request is still in flight —
    // the seq guard below can't catch that, because the filter changed before
    // loadMore started, not during it. Observed as "Showing 100 of 84 events".
    setNextCursor(null);
    setError("");
    (async () => {
      try {
        const res = await apiFetch(`/api/admin/activity?${params}`, { cache: "no-store" });
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          if (mine !== seq.current) return;
          setRows([]);
          setTotal(0);
          setError(apiErrorMessage(body, res.status, "Could not load activity."));
          return;
        }
        const page = await res.json();
        if (mine !== seq.current) return;
        setRows(page.rows);
        setTotal(page.total);
        setNextCursor(page.nextCursor);
        // Sent on the first page only, and it is the unfiltered list — keep the
        // dropdown's options stable rather than letting the current filter
        // narrow the set of filters you can still pick.
        if (page.actions) setActions(page.actions);
      } catch {
        if (mine !== seq.current) return;
        setRows([]);
        setTotal(0);
        setError("Could not load activity.");
      } finally {
        if (mine === seq.current) setLoading(false);
      }
    })();
  }, [params]);

  const loadMore = async () => {
    if (!nextCursor || loadingMore) return;
    const mine = seq.current;
    setLoadingMore(true);
    try {
      const res = await apiFetch(
        `/api/admin/activity?${params}${params ? "&" : ""}cursor=${encodeURIComponent(nextCursor)}`,
        { cache: "no-store" }
      );
      if (!res.ok) return;
      const page = await res.json();
      // A filter change while this was in flight makes the page irrelevant.
      if (mine !== seq.current) return;
      setRows((prev) => [...prev, ...page.rows]);
      setNextCursor(page.nextCursor);
    } finally {
      setLoadingMore(false);
    }
  };

  const sel =
    "rounded-lg border border-line bg-ink-700 px-2.5 py-1.5 text-sm outline-none focus:border-brand/40";
  return (
    <div className="space-y-2 pt-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold text-white">Activity</h3>
        <select value={action} onChange={(e) => setAction(e.target.value)} className={sel}>
          <option value="">All actions</option>
          {actions.map((a) => (
            <option key={a} value={a}>
              {a}
            </option>
          ))}
        </select>
        <select value={user} onChange={(e) => setUser(e.target.value)} className={sel}>
          <option value="">All users</option>
          {data.users.map((u) => (
            <option key={u.id} value={u.id}>
              {u.name || u.email}
            </option>
          ))}
        </select>
        {/* A real total now, from count(*) over the whole table under the same
            filter — not the length of a window. */}
        <p className="text-xs text-muted">
          {loading
            ? "Loading…"
            : `Showing ${rows.length.toLocaleString()} of ${total.toLocaleString()} events`}
        </p>
      </div>
      {error && (
        <p role="alert" className="mb-3 text-sm text-red-300">
          {error}
        </p>
      )}
      <div className="scroll-thin overflow-x-auto rounded-xl border border-line">
        <table className="w-full min-w-[680px] text-sm">
          <thead className="bg-ink-800 text-left text-xs uppercase tracking-wide text-muted">
            <tr>
              <th className="px-3 py-2">Time</th>
              <th className="px-3 py-2">User</th>
              <th className="px-3 py-2">Action</th>
              <th className="px-3 py-2">Detail</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((a) => (
              <tr key={a.id} className="border-t border-line align-top">
                <td className="whitespace-nowrap px-3 py-2 text-xs text-white/55">
                  {new Date(a.createdAt).toLocaleString()}
                </td>
                <td className="px-3 py-2 text-xs">
                  {usersById[a.userId || ""]?.name || usersById[a.userId || ""]?.email || "—"}
                </td>
                <td
                  className={cn(
                    "px-3 py-2 text-xs",
                    a.action.startsWith("delete") && "text-red-400"
                  )}
                >
                  {a.action}
                </td>
                <td className="max-w-[380px] truncate px-3 py-2 text-xs text-white/60">
                  {activitySummary(a)}
                </td>
              </tr>
            ))}
            {!loading && rows.length === 0 && (
              <tr className="border-t border-line">
                <td colSpan={4} className="px-3 py-8 text-center text-xs text-muted">
                  No events match these filters.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {nextCursor && (
        <button
          onClick={loadMore}
          disabled={loadingMore}
          className="w-full rounded-lg border border-line bg-ink-700 px-3 py-2 text-sm text-white/70 hover:text-white disabled:opacity-50"
        >
          {loadingMore
            ? "Loading…"
            : `Load ${Math.min(ACTIVITY_PAGE_SIZE, Math.max(0, total - rows.length))} more`}
        </button>
      )}
    </div>
  );
}

function PricingTab({ data, reload }) {
  // Per-model save state: "saving", "saved" or an error message.
  const [saveState, setSaveState] = useState({});
  // The server returns rows in storage order, which moves a row after each save; keep a stable order.
  // ByteDance models price from the provider rate table; their old rows are superseded and no longer editable.
  const pricingRows = useMemo(
    () =>
      data.pricing
        .filter((p) => !p.superseded)
        .sort((a, b) => a.model.localeCompare(b.model, undefined, { numeric: true, sensitivity: "base" })),
    [data.pricing]
  );
  const save = async (model, unitCostCents, unit) => {
    const current = data.pricing.find((p) => p.model === model);
    if (current && current.unitCostCents === unitCostCents) return;
    setSaveState((s) => ({ ...s, [model]: "saving" }));
    try {
      const res = await apiFetch("/api/admin/pricing", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model, unitCostCents, unit }),
      });
      const json = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiErrorMessage(json, res.status, "Could not save this rate."));
      setSaveState((s) => ({ ...s, [model]: "saved" }));
      setTimeout(() => setSaveState((s) => (s[model] === "saved" ? { ...s, [model]: undefined } : s)), 2000);
      reload();
    } catch (error) {
      setSaveState((s) => ({ ...s, [model]: error instanceof Error ? error.message : "Could not save this rate." }));
    }
  };
  return (
    <div className="space-y-6">
      <AdminProviderPricing rates={data.providerRates} policies={data.pricePolicies} />
      <div className="space-y-2">
        <h3 className="text-sm font-medium text-white/80">Other providers</h3>
        <div className="space-y-1 text-xs text-white/45">
          <p>
            Cost applied to each generation, in cents, and stored on the row when
            it is created. Editing a rate affects future generations only, never
            past totals.
          </p>
          <p>
            <span className="text-white/60">Images:</span> per image × resolution
            factor (1K ×1, 2K ×1.5, 4K ×3).{" "}
            <span className="text-white/60">GPT Image 2.5:</span> the per-image
            rate is a 1024x1024 high-quality estimate, scaled by the exact size&apos;s
            pixels over 1024x1024 and by quality; the per-1M-token rows set the
            final charge from the tokens OpenAI reports.{" "}
            <span className="text-white/60">Videos:</span> per second × duration ×
            resolution factor (480p ×0.44, 720p ×1, 1080p ×2.46; Gemini Omni
            Flash 1.1 360p ×1/3), where the base rate is the 720p rate.
          </p>
          <p>These are estimates; calibrate them against a real provider invoice.</p>
        </div>
        <div className="scroll-thin overflow-x-auto rounded-xl border border-line">
          <table className="w-full min-w-[680px] text-sm">
            <thead className="bg-ink-800 text-left text-xs uppercase tracking-wide text-muted">
              <tr>
                <th className="px-3 py-2">Model</th>
                <th className="px-3 py-2">Unit</th>
                <th className="px-3 py-2">Cost (cents)</th>
                <th className="px-3 py-2">Notes</th>
              </tr>
            </thead>
            <tbody>
              {pricingRows.map((p) => (
                <tr key={p.model} className="border-t border-line">
                  <td className="px-3 py-2 font-medium">{p.model}</td>
                  <td className="px-3 py-2 text-xs text-white/55">{{ per_1000_images: "per 1,000 images", per_1000_frames: "per 1,000 frames", per_million_tokens: "per 1M tokens" }[p.unit] ?? p.unit}</td>
                  <td className="px-3 py-2">
                    <div className="flex items-center gap-2">
                      <input
                        type="number"
                        defaultValue={p.unitCostCents}
                        aria-label={`Cost in cents for ${p.model}`}
                        onBlur={(e) =>
                          save(p.model, Number(e.target.value), p.unit)
                        }
                        className="w-24 rounded-lg border border-line bg-ink-700 px-2 py-1 text-sm outline-none focus:border-brand/40"
                      />
                      {saveState[p.model] === "saving" && <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-white/40" />}
                      {saveState[p.model] === "saved" && <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-400" />}
                    </div>
                    {saveState[p.model] && !["saving", "saved"].includes(saveState[p.model]) && (
                      <p role="alert" className="mt-1 max-w-[12rem] text-xs text-red-300">{saveState[p.model]}</p>
                    )}
                  </td>
                  <td className="max-w-[26rem] px-3 py-2 text-xs leading-snug text-muted">
                    {p.notes}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}

// ── Limits tab ──────────────────────────────────────────────────────────────
/** Global default for every registered limit (src/lib/limits.ts). Renders
 *  one card per LIMIT_DEFINITIONS entry — adding a new limit to that
 *  registry needs no change here, it just appears as another card. A
 *  personal override for one user is set from the Users tab instead of
 *  here (UserLimitsModal), which is what actually takes precedence over
 *  the value edited on this tab for that user. */
function LimitsTab({ data, reload }) {
  return (
    <div className="space-y-4">
      {LIMIT_DEFINITIONS.map((def) => (
        <GlobalLimitCard key={def.key} def={def} data={data} reload={reload} />
      ))}
      <PortraitStorageCard />
    </div>
  );
}

const PORTRAIT_SETTING_LABELS = {
  portraitAssetTtlHours: { label: "Remove unused portraits after", unit: "hours" },
  portraitPoolCapacity: { label: "Portrait storage size", unit: "portraits" },
  portraitQueueWaitMinutes: { label: "Longest wait for portrait space", unit: "minutes" },
};

/** Automatic BytePlus portrait pool settings (shown only when the pool is on). */
export function PortraitStorageCard() {
  const [state, setState] = useState(null);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState("");
  const load = useCallback(async () => {
    try {
      const res = await apiFetch("/api/admin/portrait-settings", { cache: "no-store" });
      const json = await res.json().catch(() => ({}));
      if (res.ok) setState(json);
    } catch { /* card stays hidden */ }
  }, []);
  useEffect(() => { void load(); }, [load]);
  if (!state?.enabled) return null;
  const save = async (key, raw) => {
    const value = Math.round(Number(raw));
    setError("");
    const res = await apiFetch("/api/admin/portrait-settings", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key, value }),
    });
    const json = await res.json().catch(() => ({}));
    if (!res.ok) { setError(apiErrorMessage(json, res.status, "Could not save the setting.")); return; }
    setState(json);
    setSaved(key);
    setTimeout(() => setSaved(""), 2000);
  };
  const usage = state.usage || {};
  return (
    <div className="rounded-xl border border-line p-4" data-portrait-storage-card>
      <p className="mb-1 text-sm font-medium text-white">Portrait storage (BytePlus)</p>
      <p className="mb-3 text-xs leading-5 text-white/45">
        Faces in video references are registered automatically. {usage.live ?? 0} stored, {usage.inUse ?? 0} in use, {usage.registering ?? 0} preparing.
        {usage.observedCapacity ? ` BytePlus reported its limit at ${usage.observedCapacity}.` : ""} Portraits in use are never removed.
      </p>
      <div className="space-y-2">
        {Object.entries(PORTRAIT_SETTING_LABELS).map(([key, meta]) => (
          <label key={key} className="flex flex-wrap items-center gap-2 text-xs text-white/70">
            <span className="w-56">{meta.label}</span>
            <input type="number" min={state.ranges[key].min} max={state.ranges[key].max} defaultValue={state.settings[key]}
              onBlur={(e) => { if (Number(e.target.value) !== state.settings[key]) void save(key, e.target.value); }}
              className="w-28 rounded-lg border border-line bg-ink-700 px-2 py-1.5 text-sm outline-none focus:border-brand/40" />
            <span className="text-muted">{meta.unit}</span>
            {saved === key && <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />}
          </label>
        ))}
      </div>
      {error && <p role="alert" className="mt-2 text-xs text-red-300">{error}</p>}
    </div>
  );
}

export function GlobalLimitCard({
  def,
  data,
  reload,
}

) {
  const stored = data.limits[def.key];
  const unset = stored == null && Boolean(def.unsetLabel);
  const shown = unset ? "" : String(stored ?? def.defaultValue);
  const [value, setValue] = useState(shown);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState("");

  // Re-sync if another admin session changed it and this tab reloads —
  // mirrors PricingTab's defaultValue-per-row approach, just for one field.
  useEffect(() => {
    setValue(shown);
  }, [shown]);

  const save = async () => {
    const raw = value.trim();
    if (raw === "" && unset) {
      setError("");
      return;
    }
    const n = raw === "" ? NaN : Math.round(Number(raw));
    if (!Number.isFinite(n) || n < def.min || (def.max != null && n > def.max)) {
      setSaved(false);
      setError(def.max != null ? `Enter a whole number from ${def.min} to ${def.max}.` : `Enter a whole number of at least ${def.min}.`);
      return;
    }
    if (n === stored) {
      setError("");
      return;
    }
    await post(n);
  };

  const post = async (next) => {
    setSaving(true);
    setSaved(false);
    setError("");
    try {
      const res = await apiFetch("/api/admin/limits", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: def.key, value: next }),
      });
      const json = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiErrorMessage(json, res.status, "Could not save this limit."));
      reload();
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not save this limit.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className={def.note ? "rounded-xl border border-amber-400/30 p-4" : "rounded-xl border border-line p-4"}>
      <label className="mb-1 block text-sm font-medium text-white">{def.label}</label>
      {def.note && <p className="mb-1 text-xs font-medium leading-5 text-amber-300">{def.note}</p>}
      <p className="mb-3 text-xs leading-5 text-white/45">
        {def.description}
        {!def.globalOnly && ` ${def.overrideText ?? "This is the default for every user; give an individual user their own limit from the Users tab, which overrides this value for them specifically."}`}
      </p>
      <div className="flex items-center gap-2">
        <input
          type="number"
          min={def.min}
          max={def.max}
          value={value}
          placeholder={def.unsetLabel}
          onChange={(e) => setValue(e.target.value)}
          onBlur={save}
          className="w-40 rounded-lg border border-line bg-ink-700 px-2 py-1.5 text-sm outline-none placeholder:text-white/30 focus:border-brand/40"
        />
        <span className="text-xs text-muted">{def.unit}</span>
        {def.unsetLabel && !unset && (
          <button
            type="button"
            onClick={() => void post(null)}
            disabled={saving}
            className="rounded-lg px-2 py-1 text-xs text-white/60 transition hover:bg-white/[0.06] hover:text-white disabled:opacity-50"
          >
            Reset to default
          </button>
        )}
        {saving && <Loader2 className="h-3.5 w-3.5 animate-spin text-white/40" />}
        {saved && <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />}
      </div>
      {error && <p role="alert" className="mt-2 text-xs text-red-300">{error}</p>}
    </div>
  );
}

// ── Status tab ──────────────────────────────────────────────────────────────
// Local, structurally-mirrored copy of the API's response shape. Deliberately
// NOT imported from `@/lib/status-checks` — that module pulls in `db` /
// server-only database/storage SDKs and must never be bundled into this
// "use client" file.

/** Static names for the dependencies, used only before any API response
 *  has ever landed (first-load skeleton / first-load failure). Once real
 *  results arrive, rows render `name` straight from the API — this is not a
 *  second source of truth for display wording. */
const STATUS_ROWS_FALLBACK = [
  { id: "gemini", name: "Gemini / Nano Banana Pro" },
  { id: "gemini-nano-banana-2-1", name: "Gemini / Nano Banana 2.1" },
  { id: "gemini-nano-banana-3", name: "Gemini / Nano Banana 3" },
  { id: "higgsfield", name: "Higgsfield MCP" },
  { id: "seedance", name: "BytePlus ModelArk / Seedance" },
  { id: "kling", name: "KlingAI Image" },
  { id: "omni", name: "Gemini Omni Flash 1.2" },
  { id: "postgres", name: "Postgres" },
  { id: "storage", name: "Media Storage" },
];

function StatusBadge({ status }) {
  const config = {
    ok: { label: "OK", Icon: CheckCircle2, cls: "bg-emerald-500/15 text-emerald-300" },
    error: { label: "Error", Icon: AlertCircle, cls: "bg-red-500/15 text-red-300" },
    unknown: { label: "Unknown", Icon: AlertTriangle, cls: "bg-amber-400/15 text-amber-300" },
  }[status];
  const Icon = config.Icon;
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded px-2 py-1 text-xs font-medium",
        config.cls
      )}
    >
      <Icon className="h-3.5 w-3.5" /> {config.label}
    </span>
  );
}

/** One row as rendered — either a live result, or a placeholder while nothing
 *  has ever loaded successfully (`pending` = per-row "Checking…" spinner). */

function StatusTab({ operations }) {
  const [results, setResults] = useState(null);
  const [checkedAt, setCheckedAt] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [audit, setAudit] = useState(null);
  const [auditLoading, setAuditLoading] = useState(false);
  const [auditError, setAuditError] = useState(null);
  const [auditRefused, setAuditRefused] = useState(false);
  const auditOff = operations?.runtimeAudit === false || auditRefused;

  const load = async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiFetch("/api/admin/status", { cache: "no-store" });
      if (res.ok) {
        const json = await res.json();
        setResults(json.checks);
        setCheckedAt(json.checkedAt);
      } else {
        setError(`Couldn't run status checks — HTTP ${res.status}`);
      }
    } catch {
      setError("Couldn't run status checks — network error");
    } finally {
      setLoading(false);
    }
  };
  useEffect(() => {
    load();
  }, []);

  const runAudit = async () => {
    setAuditLoading(true);
    setAuditError(null);
    try {
      const response = await apiFetch("/api/admin/audit/runtime", { method: "POST" });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        if (body?.code === OPERATION_OFF) {
          setAuditRefused(true);
          return;
        }
        throw new Error(response.status === 429
          ? `Diagnostics are cooling down. Try again in ${body.retryAfterSeconds ?? 60} seconds.`
          : `Diagnostics returned HTTP ${response.status}.`);
      }
      setAudit(await response.json());
    } catch (err) {
      setAuditError(err instanceof Error ? err.message : "Diagnostics failed.");
    } finally {
      setAuditLoading(false);
    }
  };

  const rows = results
    ? results.map((r) => ({
        id: r.id,
        name: r.name,
        status: r.status,
        detail: r.detail,
        checkedAt: r.checkedAt,
        pending: false,
      }))
    : loading
      ? STATUS_ROWS_FALLBACK.map((c) => ({
          ...c,
          status: null,
          detail: null,
          checkedAt: null,
          pending: true,
        }))
      : STATUS_ROWS_FALLBACK.map((c) => ({
          ...c,
          status: "unknown" ,
          detail: "check failed",
          checkedAt: null,
          pending: false,
        }));

  const summary = (() => {
    if (checkedAt === null) return error ? "Status check failed" : "Running checks…";
    const ok = results?.filter((r) => r.status === "ok").length ?? 0;
    const errCount = results?.filter((r) => r.status === "error").length ?? 0;
    const unknown = results?.filter((r) => r.status === "unknown").length ?? 0;
    const parts = [`Last checked ${new Date(checkedAt).toLocaleTimeString()}`, `${ok} OK`];
    if (errCount) parts.push(`${errCount} error${errCount === 1 ? "" : "s"}`);
    if (unknown) parts.push(`${unknown} unknown`);
    return parts.join(" · ");
  })();

  // Only dim/preserve stale rows for a *refresh* (previous results already
  // present); first load uses the per-row pending placeholder instead (§4/§5
  // of ui-spec.md — the atomic API can't deliver per-row live spinners).
  const dimmed = loading && results !== null;

  return (
    <div className="space-y-3">
      <div className="flex min-h-9 flex-wrap items-center justify-between gap-2">
        <p role="status" aria-live="polite" className="text-xs text-muted">
          {summary}
        </p>
        <button
          type="button"
          onClick={load}
          disabled={loading}
          className="ml-auto flex items-center gap-1.5 rounded-lg border border-line bg-ink-700 px-3 py-1.5 text-sm text-white/80 transition hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white/30 disabled:opacity-40"
        >
          {loading ? (
            <Loader2 className="h-4 w-4 animate-spin" />
          ) : (
            <RefreshCw className="h-4 w-4" />
          )}
          {loading ? "Checking…" : "Refresh"}
        </button>
      </div>

      {error && (
        <p role="status" aria-live="polite" className="flex items-center gap-1.5 text-xs text-red-300">
          <AlertCircle className="h-3.5 w-3.5" /> {error}
        </p>
      )}

      <div
        className={cn(
          "scroll-thin hidden overflow-x-auto rounded-xl border border-line transition-opacity sm:block",
          dimmed && "pointer-events-none opacity-50"
        )}
      >
        <table className="w-full min-w-[640px] text-sm">
          <thead className="bg-ink-800 text-left text-xs uppercase tracking-wide text-muted">
            <tr>
              <th className="px-3 py-2">Dependency</th>
              <th className="px-3 py-2">Status</th>
              <th className="px-3 py-2">Detail</th>
              <th className="px-3 py-2">Last checked</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.id} className="border-t border-line align-top">
                <td className="px-3 py-2 font-medium">{r.name}</td>
                <td className="px-3 py-2">
                  {r.pending ? (
                    <span className="inline-flex items-center gap-1.5 text-xs text-muted">
                      <Loader2 className="h-4 w-4 animate-spin text-white/40" /> Checking…
                    </span>
                  ) : (
                    <StatusBadge status={r.status} />
                  )}
                </td>
                <td
                  className="max-w-[280px] truncate px-3 py-2 text-xs text-white/60"
                  title={r.detail ?? undefined}
                >
                  {r.detail ?? <span className="text-white/30">—</span>}
                </td>
                <td className="whitespace-nowrap px-3 py-2 text-xs text-white/55">
                  {r.checkedAt ? (
                    new Date(r.checkedAt).toLocaleTimeString()
                  ) : (
                    <span className="text-white/30">—</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div
        className={cn(
          "space-y-2 transition-opacity sm:hidden",
          dimmed && "pointer-events-none opacity-50"
        )}
      >
        {rows.map((r) => (
          <div key={r.id} className="rounded-xl border border-line bg-ink-800 p-3">
            <div className="flex min-w-0 items-center gap-3">
              <p className="truncate text-sm font-medium">{r.name}</p>
              <div className="ml-auto shrink-0">
                {r.pending ? (
                  <span className="inline-flex items-center gap-1.5 text-xs text-muted">
                    <Loader2 className="h-4 w-4 animate-spin text-white/40" /> Checking…
                  </span>
                ) : (
                  <StatusBadge status={r.status} />
                )}
              </div>
            </div>
            <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-line pt-3">
              <span
                className="min-w-0 flex-1 truncate text-xs text-white/60"
                title={r.detail ?? undefined}
              >
                {r.detail ?? <span className="text-white/30">—</span>}
              </span>
              <span className="shrink-0 text-xs text-white/45">
                {r.checkedAt ? (
                  new Date(r.checkedAt).toLocaleTimeString()
                ) : (
                  <span className="text-white/30">—</span>
                )}
              </span>
            </div>
          </div>
        ))}
      </div>

      <div className="rounded-xl border border-line bg-ink-800 p-4">
        <div className="flex flex-wrap items-center gap-3">
          <div className="min-w-0 flex-1">
            <p className="text-sm font-medium">Audit diagnostics</p>
            {auditOff ? (
              <div className="mt-1">
                <OperationOff>
                  Off on this deployment. The audit writes temporary test rows into the live database and runs the job
                  executor, so it only runs on a local or staging stack. The dependency checks above are read-only.
                </OperationOff>
              </div>
            ) : (
              <p className="mt-1 text-xs text-white/45">
                Validation-only provider checks plus temporary database fixtures that are always removed.
              </p>
            )}
          </div>
          {!auditOff && (
            <button
              type="button"
              onClick={runAudit}
              disabled={auditLoading}
              className="flex items-center gap-1.5 rounded-lg border border-line bg-ink-700 px-3 py-1.5 text-sm text-white/80 transition hover:text-white disabled:opacity-40"
            >
              {auditLoading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Activity className="h-4 w-4" />}
              {auditLoading ? "Running…" : "Run audit diagnostics"}
            </button>
          )}
        </div>
        {auditError && <p role="alert" className="mt-3 text-xs text-red-300">{auditError}</p>}
        {audit && (
          <div className="mt-4 overflow-x-auto rounded-lg border border-line">
            <table className="w-full min-w-[520px] text-sm">
              <thead className="bg-ink-700 text-left text-xs uppercase tracking-wide text-muted">
                <tr><th className="px-3 py-2">Audit ID</th><th className="px-3 py-2">Status</th><th className="px-3 py-2">Sanitized detail</th></tr>
              </thead>
              <tbody>
                {audit.checks.map((check) => (
                  <tr key={check.id} className="border-t border-line align-top">
                    <td className="px-3 py-2 font-medium">{check.id}</td>
                    <td className="px-3 py-2"><StatusBadge status={check.status} /></td>
                    <td className="px-3 py-2 text-xs text-white/60">{check.detail}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
