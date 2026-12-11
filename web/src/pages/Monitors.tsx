import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Activity, AlertCircle, CheckCircle2, Pause, XCircle } from "lucide-react";

import { api, type MonitorData } from "../api/client";
import PageHeader from "../components/PageHeader";
import { Skeleton, SkeletonCard } from "../components/Skeleton";
import { useToast } from "../components/Toast";
import { useApiQuery } from "../hooks/useApiQuery";

const monitorStatusIcon: Record<string, { icon: typeof Activity; color: string }> = {
  active: { icon: Activity, color: "var(--dt-colors-status-success)" },
  paused: { icon: Pause, color: "var(--dt-colors-status-warning)" },
  error: { icon: AlertCircle, color: "var(--dt-colors-status-error)" },
};

export default function Monitors() {
  const qc = useQueryClient();
  const { toast } = useToast();
  const { data: monitorsData, isLoading, isError, isFetching, refetch } =
    useApiQuery<MonitorData[]>(["monitors"], api.monitors);
  const monitors = monitorsData ?? [];

  const toggle = useMutation({
    mutationFn: ({ action, id }: { action: "pause" | "resume"; id: string }) =>
      api.monitorToggle(action, id),
    onSuccess: (_data, { action }) => {
      toast(action === "pause" ? "Monitor paused" : "Monitor resumed", "success");
    },
    onError: () => toast("Failed to update monitor", "error"),
    // A timed-out request may still have reached the gateway. Re-read before enabling controls.
    onSettled: () => qc.invalidateQueries({ queryKey: ["monitors"] }),
  });

  const controlsDisabled = toggle.isPending || isError || isFetching;

  if (isLoading) {
    return (
      <div className="space-y-6">
        <Skeleton width={140} height={28} />
        {[1, 2, 3].map((i) => <SkeletonCard key={i} height={80} />)}
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader title="Monitors" subtitle="Health checks for your services" />
      {isError && (
        <div role="alert" className="card flex flex-wrap items-center gap-3 p-3">
          <p className="text-sm">
            {monitorsData ? "Could not refresh monitors. The list may be out of date." : "Could not load monitors."}
          </p>
          <button type="button" className="btn-soft px-3 py-1.5 text-sm"
            onClick={() => void refetch()} disabled={isFetching}>
            {isFetching ? "Retrying…" : "Retry"}
          </button>
        </div>
      )}
      <div className="space-y-2">
        {monitors.map((m) => {
          const cfg = monitorStatusIcon[m.status] ?? monitorStatusIcon.error;
          const StatusIcon = cfg.icon;
          const action = m.status === "active" ? "pause" : "resume";
          const updating = toggle.isPending && toggle.variables?.id === m.id;
          const actionStyle = action === "pause" ? "warning" : "success";
          return (
            <div key={m.id} className="card p-3">
              <div className="flex flex-wrap items-center justify-between gap-3 sm:flex-nowrap">
                <div className="flex min-w-0 items-center gap-3">
                  <span
                    className="w-9 h-9 shrink-0 rounded-xl flex items-center justify-center"
                    style={{ backgroundColor: "var(--dt-colors-bg-tertiary)" }}
                  >
                    <StatusIcon size={16} style={{ color: cfg.color }} />
                  </span>
                  <div className="min-w-0">
                    <div className="break-words text-sm font-medium">{m.name}</div>
                    <div className="break-words text-xs text-tertiary">
                      {m.id.slice(0, 8)} · {m.type} · {m.target.slice(0, 40)}
                    </div>
                  </div>
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-xs text-tertiary">{m.interval_seconds}s</span>
                  {m.last_check && (
                    <span className="flex items-center gap-1 text-xs" style={{ color: m.last_check.status === "up" ? "var(--dt-colors-status-success)" : "var(--dt-colors-status-error)" }}>
                      {m.last_check.status === "up" ? <CheckCircle2 size={13} /> : <XCircle size={13} />}
                      {m.last_check.status}
                    </span>
                  )}
                  <button type="button" disabled={controlsDisabled}
                    onClick={() => toggle.mutate({ action, id: m.id })}
                    className="btn-soft px-2.5 py-1 text-xs disabled:opacity-60"
                    style={{
                      color: `var(--dt-colors-status-${actionStyle})`,
                      backgroundColor: `var(--dt-colors-status-${actionStyle}-bg)`,
                    }}>
                    {updating
                      ? (toggle.variables?.action === "pause" ? "Pausing…" : "Resuming…")
                      : (action === "pause" ? "Pause" : "Resume")}
                  </button>
                </div>
              </div>
            </div>
          );
        })}
        {!isError && monitors.length === 0 && <p className="empty-state">No monitors configured.</p>}
      </div>
    </div>
  );
}
