"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { useAuth } from "@clerk/nextjs";
import { usePathname } from "next/navigation";
import Link from "next/link";
import { AlertTriangle, CheckCircle, Settings, X } from "lucide-react";
import type { JobStatus } from "@/lib/types";
import { STEP_LABELS, stepProgress } from "@/lib/utils";

const BACKEND_URL =
  process.env.NEXT_PUBLIC_BACKEND_URL || "http://localhost:8000";
const POLL_INTERVAL_MS = 3_000;
const RETRY_INTERVAL_MS = 5_000;
const STORAGE_CHANGE_EVENT = "silsila:ingestion-storage-change";
const STORAGE_UNAVAILABLE = "__silsila_storage_unavailable__";

interface TrackedIngestionJob {
  userId: string;
  jobId: string;
  fileName: string;
  status: JobStatus;
}

interface StoredJob {
  jobId: string;
  fileName: string;
}

interface JobNotice {
  jobId: string;
  fileName: string;
  outcome: "complete" | "failed";
  chatId: string | null;
  message: string | null;
}

interface UserJobNotice {
  userId: string;
  notice: JobNotice;
}

interface IngestionJobContextValue {
  activeJob: TrackedIngestionJob | null;
  notice: JobNotice | null;
  statusConnectionLost: boolean;
  storageWarning: boolean;
  trackJob: (jobId: string, fileName: string) => void;
  clearActiveJob: () => void;
  dismissNotice: () => void;
}

const IngestionJobContext = createContext<IngestionJobContextValue | null>(null);

function activeStorageKey(userId: string) {
  return `silsila:active-ingestion:${userId}`;
}

function noticeStorageKey(userId: string) {
  return `silsila:ingestion-notice:${userId}`;
}

function createInitialStatus(jobId: string): JobStatus {
  return {
    job_id: jobId,
    status: "pending",
    current_step: "queued",
    total_messages: 0,
    processed_messages: 0,
    total_chunks: 0,
    embedded_chunks: 0,
    current_step_progress: 0,
    current_step_total: 0,
    error_message: null,
    chat_id: null,
  };
}

function subscribeToStorage(onChange: () => void) {
  if (typeof window === "undefined") return () => {};
  window.addEventListener("storage", onChange);
  window.addEventListener(STORAGE_CHANGE_EVENT, onChange);
  return () => {
    window.removeEventListener("storage", onChange);
    window.removeEventListener(STORAGE_CHANGE_EVENT, onChange);
  };
}

function readStorageSnapshot(key: string | null) {
  if (!key || typeof window === "undefined") return null;
  try {
    return window.localStorage.getItem(key);
  } catch {
    return STORAGE_UNAVAILABLE;
  }
}

function notifyStorageChange() {
  window.dispatchEvent(new Event(STORAGE_CHANGE_EVENT));
}

function parseStoredJob(raw: string | null): StoredJob | null {
  if (!raw || raw === STORAGE_UNAVAILABLE) return null;
  try {
    const value = JSON.parse(raw) as Partial<StoredJob>;
    if (typeof value.jobId !== "string" || typeof value.fileName !== "string") {
      return null;
    }
    return { jobId: value.jobId, fileName: value.fileName };
  } catch {
    return null;
  }
}

function parseStoredNotice(raw: string | null): JobNotice | null {
  if (!raw || raw === STORAGE_UNAVAILABLE) return null;
  try {
    const value = JSON.parse(raw) as Partial<JobNotice>;
    if (
      typeof value.jobId !== "string" ||
      typeof value.fileName !== "string" ||
      (value.outcome !== "complete" && value.outcome !== "failed")
    ) {
      return null;
    }

    return {
      jobId: value.jobId,
      fileName: value.fileName,
      outcome: value.outcome,
      chatId: typeof value.chatId === "string" ? value.chatId : null,
      message: typeof value.message === "string" ? value.message : null,
    };
  } catch {
    return null;
  }
}

export function useIngestionJob() {
  const context = useContext(IngestionJobContext);
  if (!context) {
    throw new Error("useIngestionJob must be used within IngestionJobProvider.");
  }
  return context;
}

export function IngestionJobProvider({ children }: { children: ReactNode }) {
  const { getToken, isLoaded, userId } = useAuth();
  const pathname = usePathname();
  const getTokenRef = useRef(getToken);
  const [fallbackJob, setFallbackJob] = useState<TrackedIngestionJob | null>(null);
  const [fallbackNotice, setFallbackNotice] = useState<UserJobNotice | null>(null);
  const [connectionLostUser, setConnectionLostUser] = useState<string | null>(null);
  const [storageWarningUser, setStorageWarningUser] = useState<string | null>(null);
  const activeKey = userId ? activeStorageKey(userId) : null;
  const noticeKey = userId ? noticeStorageKey(userId) : null;
  const getActiveSnapshot = useCallback(
    () => readStorageSnapshot(activeKey),
    [activeKey],
  );
  const getNoticeSnapshot = useCallback(
    () => readStorageSnapshot(noticeKey),
    [noticeKey],
  );
  const activeRaw = useSyncExternalStore(subscribeToStorage, getActiveSnapshot, () => null);
  const noticeRaw = useSyncExternalStore(subscribeToStorage, getNoticeSnapshot, () => null);
  const storedJob = useMemo(() => parseStoredJob(activeRaw), [activeRaw]);
  const storedNotice = useMemo(() => parseStoredNotice(noticeRaw), [noticeRaw]);
  const notice =
    fallbackNotice && fallbackNotice.userId === userId
      ? fallbackNotice.notice
      : storedNotice;
  const storedActiveJob =
    userId && storedJob
      ? {
          userId,
          ...storedJob,
          status: createInitialStatus(storedJob.jobId),
        }
      : null;
  const memoryJob = fallbackJob?.userId === userId ? fallbackJob : null;
  const visibleJob =
    memoryJob && (!storedActiveJob || memoryJob.jobId === storedActiveJob.jobId)
      ? memoryJob
      : storedActiveJob;
  const statusConnectionLost =
    userId !== null && connectionLostUser === userId;
  const storageWarning =
    (userId !== null && storageWarningUser === userId) ||
    activeRaw === STORAGE_UNAVAILABLE ||
    noticeRaw === STORAGE_UNAVAILABLE;
  const jobId = visibleJob?.jobId ?? null;
  const fileName = visibleJob?.fileName ?? null;
  const isJobActive =
    visibleJob !== null &&
    visibleJob.status.status !== "complete" &&
    visibleJob.status.status !== "failed";

  useEffect(() => {
    getTokenRef.current = getToken;
  }, [getToken]);

  const trackJob = useCallback(
    (newJobId: string, newFileName: string) => {
      if (!isLoaded || !userId) {
        throw new Error("Sign in again before tracking this import.");
      }

      const job: TrackedIngestionJob = {
        userId,
        jobId: newJobId,
        fileName: newFileName,
        status: createInitialStatus(newJobId),
      };

      let failedToPersist = false;
      try {
        window.localStorage.setItem(
          activeStorageKey(userId),
          JSON.stringify({ jobId: newJobId, fileName: newFileName }),
        );
        window.localStorage.removeItem(noticeStorageKey(userId));
        notifyStorageChange();
      } catch {
        failedToPersist = true;
      }

      setFallbackJob(job);
      setFallbackNotice(null);
      setStorageWarningUser(failedToPersist ? userId : null);
      setConnectionLostUser(null);
    },
    [isLoaded, userId],
  );

  const dismissNotice = useCallback(() => {
    setFallbackNotice(null);
    if (userId) {
      try {
        window.localStorage.removeItem(noticeStorageKey(userId));
        notifyStorageChange();
      } catch {
        setStorageWarningUser(userId);
      }
    }
  }, [userId]);

  const clearActiveJob = useCallback(() => {
    if (!userId) return;
    try {
      window.localStorage.removeItem(activeStorageKey(userId));
      notifyStorageChange();
    } catch {
      setStorageWarningUser(userId);
    }
    setFallbackJob((current) =>
      current?.userId === userId ? null : current,
    );
    setConnectionLostUser(null);
  }, [userId]);

  useEffect(() => {
    if (!isLoaded || !userId || !jobId || !fileName) return;

    let disposed = false;
    let timeout: ReturnType<typeof setTimeout> | null = null;
    let controller: AbortController | null = null;

    const scheduleNextPoll = (delay: number) => {
      timeout = setTimeout(() => {
        void poll();
      }, delay);
    };

    const poll = async () => {
      try {
        const token = await getTokenRef.current();
        if (!token) throw new Error("Authentication token unavailable.");

        controller = new AbortController();
        const response = await fetch(
          `${BACKEND_URL}/api/parse/jobs/${jobId}`,
          {
            headers: { Authorization: `Bearer ${token}` },
            signal: controller.signal,
          },
        );
        if (!response.ok) {
          throw new Error(`Job status request failed (${response.status}).`);
        }

        const status: JobStatus = await response.json();
        if (disposed) return;

        setConnectionLostUser(null);
        setFallbackJob({ userId, jobId, fileName, status });

        if (status.status === "complete" || status.status === "failed") {
          const completedNotice: JobNotice = {
            jobId,
            fileName,
            outcome: status.status,
            chatId: status.chat_id,
            message: status.error_message,
          };
          setFallbackNotice({ userId, notice: completedNotice });

          try {
            window.localStorage.removeItem(activeStorageKey(userId));
            window.localStorage.setItem(
              noticeStorageKey(userId),
              JSON.stringify(completedNotice),
            );
            notifyStorageChange();
            setStorageWarningUser(null);
          } catch {
            setStorageWarningUser(userId);
          }
          return;
        }

        scheduleNextPoll(POLL_INTERVAL_MS);
      } catch {
        if (disposed) return;
        setConnectionLostUser(userId);
        scheduleNextPoll(RETRY_INTERVAL_MS);
      }
    };

    void poll();
    return () => {
      disposed = true;
      if (timeout) clearTimeout(timeout);
      controller?.abort();
    };
  }, [fileName, isLoaded, jobId, userId]);

  const contextValue = useMemo(
    () => ({
      activeJob: visibleJob,
      notice,
      statusConnectionLost,
      storageWarning,
      trackJob,
      clearActiveJob,
      dismissNotice,
    }),
    [
      visibleJob,
      notice,
      statusConnectionLost,
      storageWarning,
      trackJob,
      clearActiveJob,
      dismissNotice,
    ],
  );

  return (
    <IngestionJobContext.Provider value={contextValue}>
      {children}
      {pathname !== "/upload" && isJobActive && visibleJob && (
        <aside
          role="status"
          aria-live="polite"
          className="fixed bottom-4 right-4 z-[60] w-[min(24rem,calc(100vw-2rem))] rounded-2xl border border-surface-border bg-white/95 p-4 shadow-warm-xl backdrop-blur-xl"
        >
          <div className="flex items-start gap-3">
            <Settings size={19} className="mt-0.5 shrink-0 animate-spin text-primary" />
            <div className="min-w-0 flex-1">
              <p className="font-bold text-sm text-on-surface">Import running in the background</p>
              <p className="truncate text-xs font-medium text-on-surface-subtle">{visibleJob.fileName}</p>
              <p className="mt-2 text-xs font-semibold text-primary">
                {STEP_LABELS[visibleJob.status.current_step] || "Processing chat…"}
              </p>
              {visibleJob.status.current_step === "embedding" &&
              visibleJob.status.total_chunks > 0 ? (
                <p className="mt-1 text-[11px] text-on-surface-subtle">
                  {visibleJob.status.embedded_chunks.toLocaleString()} of{" "}
                  {visibleJob.status.total_chunks.toLocaleString()} sections embedded
                </p>
              ) : visibleJob.status.current_step === "entity_extraction" &&
                visibleJob.status.current_step_total > 0 ? (
                <p className="mt-1 text-[11px] text-on-surface-subtle">
                  {visibleJob.status.current_step_progress.toLocaleString()} of{" "}
                  {visibleJob.status.current_step_total.toLocaleString()} messages analyzed
                </p>
              ) : visibleJob.status.total_messages > 0 ? (
                <p className="mt-1 text-[11px] text-on-surface-subtle">
                  {visibleJob.status.processed_messages.toLocaleString()} of{" "}
                  {visibleJob.status.total_messages.toLocaleString()} messages saved
                </p>
              ) : null}
              {statusConnectionLost && (
                <p className="mt-1 text-[11px] font-semibold text-amber-700">
                  Reconnecting to progress updates…
                </p>
              )}
              {storageWarning && (
                <p className="mt-1 text-[11px] font-semibold text-amber-700">
                  Status recovery after refresh is unavailable in this browser.
                </p>
              )}
              <div className="mt-3 h-1.5 overflow-hidden rounded-full bg-surface-border">
                <div
                  className="h-full rounded-full bg-primary transition-[width] duration-500"
                  style={{
                    width: `${stepProgress(
                      visibleJob.status.current_step,
                      visibleJob.status.total_messages,
                      visibleJob.status.processed_messages,
                      visibleJob.status.total_chunks,
                      visibleJob.status.embedded_chunks,
                      visibleJob.status.current_step_progress,
                      visibleJob.status.current_step_total,
                    )}%`,
                  }}
                />
              </div>
              <Link
                href="/upload"
                className="mt-3 inline-flex text-xs font-bold text-primary hover:text-primary-hover"
              >
                View import status
              </Link>
            </div>
          </div>
        </aside>
      )}
      {notice && (
        <aside
          role={notice.outcome === "failed" ? "alert" : "status"}
          aria-live="polite"
          className={`fixed bottom-4 right-4 z-[60] w-[min(24rem,calc(100vw-2rem))] rounded-2xl border p-4 shadow-warm-xl backdrop-blur-xl ${
            notice.outcome === "complete"
              ? "border-emerald-200 bg-emerald-50/95"
              : "border-red-200 bg-red-50/95"
          }`}
        >
          <div className="flex items-start gap-3">
            {notice.outcome === "complete" ? (
              <CheckCircle size={20} className="mt-0.5 shrink-0 text-emerald-600" />
            ) : (
              <AlertTriangle size={20} className="mt-0.5 shrink-0 text-red-600" />
            )}
            <div className="min-w-0 flex-1">
              <p className="font-bold text-sm text-on-surface">
                {notice.outcome === "complete" ? "Chat import complete" : "Chat import failed"}
              </p>
              <p className="truncate text-xs font-medium text-on-surface-subtle">{notice.fileName}</p>
              {notice.outcome === "failed" && notice.message && (
                <p className="mt-1 text-xs text-red-700">{notice.message}</p>
              )}
              {notice.outcome === "complete" && notice.chatId && (
                <Link
                  href={`/chat/${notice.chatId}`}
                  onClick={dismissNotice}
                  className="mt-2 inline-flex text-xs font-bold text-emerald-700 hover:text-emerald-800"
                >
                  Open chat
                </Link>
              )}
            </div>
            <button
              type="button"
              onClick={dismissNotice}
              aria-label="Dismiss import notification"
              className="rounded-full p-1 text-on-surface-subtle hover:bg-black/5 hover:text-on-surface"
            >
              <X size={16} />
            </button>
          </div>
        </aside>
      )}
      {storageWarning && !visibleJob && !notice && (
        <aside
          role="status"
          className="fixed bottom-4 right-4 z-[60] rounded-2xl border border-amber-200 bg-amber-50/95 p-4 text-xs font-semibold text-amber-800 shadow-warm-xl"
        >
          Browser storage is unavailable; import tracking may not survive a refresh.
        </aside>
      )}
    </IngestionJobContext.Provider>
  );
}
