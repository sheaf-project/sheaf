/**
 * Tupperbox import — preview call.
 *
 * The actual import is enqueued via lib/imports.ts (the async job
 * runner). What's left here is the synchronous preview step.
 */
import { apiFetch } from "./api-client";
import type { ImportPreviewMember, MemberMatch } from "./imports";

export type TBPreviewMember = ImportPreviewMember;

export interface TBPreviewSummary {
  member_count: number;
  members: TBPreviewMember[];
  group_count: number;
  limit_warnings: string[];
  member_matches: MemberMatch[];
}

export async function previewImport(file: File): Promise<TBPreviewSummary> {
  const form = new FormData();
  form.append("file", file);
  return apiFetch<TBPreviewSummary>("/v1/import/tupperbox/preview", {
    method: "POST",
    headers: {},
    body: form,
  });
}
