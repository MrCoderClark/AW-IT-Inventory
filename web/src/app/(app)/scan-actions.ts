"use server";

import { revalidatePath } from "next/cache";

import { and, eq } from "drizzle-orm";

import { db } from "@/db/index";
import {
  cancelPendingJob,
  enqueueScan,
  getScanJobStatus,
  isWorkerLive,
  resolveAllTargets,
  resolveAssetTargets,
} from "@/db/scan";
import { assets } from "@/db/schema";
import { getCurrentUser, hasPermission } from "@/lib/auth/session";
import type { ActionResult } from "@/lib/data";

const FORBIDDEN: ActionResult = {
  ok: false,
  error: "You don't have permission to start scans.",
};

/** Gate every scan mutation on `scan:write`, server-side (AC-9). */
async function requireScanWrite() {
  const user = await getCurrentUser();
  if (!hasPermission(user, "scan:write")) return null;
  return user;
}

/**
 * Enqueue a manual scan (AC-1, AC-2). `scope: "all"` snapshots every known
 * device IP; `scope: "selected"` resolves the chosen asset tags to IPs (the UI's
 * asset "id" is the human tag, not the uuid). Targets are frozen at creation; if
 * nothing resolves, we refuse with a 422-style error.
 */
export async function requestScan(
  scope: unknown,
  assetTags: unknown,
): Promise<ActionResult> {
  const user = await requireScanWrite();
  if (!user) return FORBIDDEN;

  const tags = Array.isArray(assetTags)
    ? assetTags.filter((x): x is string => typeof x === "string")
    : [];

  let targets: string[];
  let jobScope: "all" | "selected";
  if (scope === "all") {
    jobScope = "all";
    targets = await resolveAllTargets();
  } else if (scope === "selected") {
    jobScope = "selected";
    if (tags.length === 0) {
      return { ok: false, error: "Select at least one device to scan." };
    }
    targets = await resolveAssetTargets(tags);
  } else {
    return { ok: false, error: "Unknown scan scope." };
  }

  if (targets.length === 0) {
    return {
      ok: false,
      error:
        "None of the selected devices have a scannable IP address yet, so there is nothing to scan.",
    };
  }

  const jobId = await enqueueScan({
    scope: jobScope,
    targets,
    requestedBy: user.email,
  });
  revalidatePath("/scans/jobs");
  const n = targets.length;
  const live = await isWorkerLive();
  if (!live) {
    return {
      ok: true,
      jobId,
      message:
        `Scan queued for ${n} device${n === 1 ? "" : "s"}, but the collector worker is not running. In collector/: uv run python main.py worker`,
    };
  }
  return {
    ok: true,
    jobId,
    message: `Scan queued for ${n} device${n === 1 ? "" : "s"}. The collector will pick it up.`,
  };
}

/** Poll a queued scan job from the asset page until it finishes. */
export async function pollScanJob(
  jobId: unknown,
): Promise<
  | { ok: true; status: string; error: string | null; waitingForCollector: boolean }
  | { ok: false; error: string }
> {
  const user = await requireScanWrite();
  if (!user) {
    return { ok: false, error: "You don't have permission to start scans." };
  }
  if (typeof jobId !== "string" || !jobId) {
    return { ok: false, error: "Missing job id." };
  }
  const row = await getScanJobStatus(jobId);
  if (!row) return { ok: false, error: "That scan job was not found." };
  return {
    ok: true,
    status: row.status,
    error: row.error,
    waitingForCollector: row.waitingForCollector,
  };
}

/**
 * Run an on-demand reachability check for one printer (spec 17.03, AC-3.7). No
 * new scan mechanism: it is the spec 12 manual scan scoped to this one printer,
 * so the collector runs the TCP probe and posts results the normal way. SNMP and
 * counters still refresh on the daily sweep (the manual path probes TCP only).
 */
export async function runPrinterCheckAction(tag: unknown): Promise<ActionResult> {
  if (typeof tag !== "string" || !tag) {
    return { ok: false, error: "Missing printer." };
  }
  // A printer in storage is boxed up; a manual probe would either time out or
  // hit whichever device has since taken its old IP. Refuse rather than enqueue
  // noise. The scheduled sweep already skips storage printers (listPrinterTargets).
  const [row] = await db
    .select({ status: assets.status })
    .from(assets)
    .where(and(eq(assets.tag, tag), eq(assets.type, "Printer")))
    .limit(1);
  if (row?.status === "storage") {
    return {
      ok: false,
      error: "This printer is in storage. Set its status to deployed before running a check.",
    };
  }
  return requestScan("selected", [tag]);
}

/** Cancel a still-pending scan job (AC-4 UI). */
export async function cancelScanJob(jobId: unknown): Promise<ActionResult> {
  const user = await requireScanWrite();
  if (!user) return FORBIDDEN;
  if (typeof jobId !== "string" || !jobId) {
    return { ok: false, error: "Missing job id." };
  }

  const canceled = await cancelPendingJob(jobId);
  if (!canceled) {
    return {
      ok: false,
      error: "That job can no longer be canceled (it already started).",
    };
  }
  revalidatePath("/scans/jobs");
  return { ok: true, message: "Scan job canceled." };
}
