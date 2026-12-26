import { useMemo, useState } from "react";
import type {
  ImportPreviewMember,
  MemberMatch,
  MemberResolution,
} from "@/lib/imports";

/**
 * One member (or custom front) in the file being imported: what the preview
 * said about it, plus how this flow treats it.
 */
export interface IncomingRecord extends ImportPreviewMember {
  /** A custom front. It can only be matched to one of your custom fronts,
   *  and the flow's own "custom fronts" option decides whether any come in. */
  customFront?: boolean;
  /**
   * False when the format has no way to pick this record individually
   * (SimplyPlural and BerryTree select members by id, and custom fronts
   * only as a set). Such a row has no checkbox.
   */
  selectable?: boolean;
}

interface Choice {
  include: boolean;
  /** The existing member this record is, or null for a new member. */
  target: string | null;
}

export interface MemberReviewState {
  records: IncomingRecord[];
  matchFor: (id: string) => MemberMatch | undefined;
  choiceFor: (id: string) => Choice;
  setTarget: (id: string, target: string | null) => void;
  setInclude: (id: string, include: boolean) => void;
  setAllIncluded: (include: boolean) => void;
  /** Send every record in as a new member, whatever it matched. */
  makeAllNew: () => void;
  /** Members this import would create. For the member-limit check. */
  newCount: number;
  /** `member_ids` and `member_resolutions` for the import options. */
  options: () => {
    member_ids: string[] | null;
    member_resolutions?: Record<string, MemberResolution>;
  };
}

/**
 * The owner's choices over one preview: which members come in, and which
 * existing member each one is.
 *
 * Starts from what the preview proposed. `customFronts` says whether the
 * flow is bringing custom fronts in at all (its own checkbox).
 */
export function useMemberReview(
  records: IncomingRecord[] | undefined,
  matches: MemberMatch[] | undefined,
  customFronts = true,
): MemberReviewState {
  const list = useMemo(() => records ?? [], [records]);
  const byKey = useMemo(
    () => new Map((matches ?? []).map((m) => [m.key, m])),
    [matches],
  );
  // Edits are kept against the preview they were made on, so choosing
  // another file starts again from that file's proposals.
  const [edits, setEdits] = useState<{
    source: IncomingRecord[];
    byId: Record<string, Partial<Choice>>;
  }>({ source: list, byId: {} });
  const byId = edits.source === list ? edits.byId : {};

  function proposed(id: string): string | null {
    const match = byKey.get(id);
    return match?.action === "link" ? match.target_member_id : null;
  }
  function choiceFor(id: string): Choice {
    return { include: true, target: proposed(id), ...byId[id] };
  }
  function edit(id: string, change: Partial<Choice>) {
    setEdits({ source: list, byId: { ...byId, [id]: { ...byId[id], ...change } } });
  }
  function editAll(change: Partial<Choice>) {
    const next: Record<string, Partial<Choice>> = {};
    for (const r of list) next[r.id] = { ...byId[r.id], ...change };
    setEdits({ source: list, byId: next });
  }
  function coming(r: IncomingRecord): boolean {
    if (r.customFront && !customFronts) return false;
    return r.selectable === false || choiceFor(r.id).include;
  }

  return {
    records: list,
    matchFor: (id) => byKey.get(id),
    choiceFor,
    setTarget: (id, target) => edit(id, { target }),
    setInclude: (id, include) => edit(id, { include }),
    setAllIncluded: (include) => editAll({ include }),
    makeAllNew: () => editAll({ target: null }),
    newCount: list.filter((r) => coming(r) && choiceFor(r.id).target === null)
      .length,
    options: () => {
      const members = list.filter((r) => r.selectable !== false);
      const included = members.filter((r) => choiceFor(r.id).include);
      const resolutions: Record<string, MemberResolution> = {};
      for (const r of list) {
        if (!coming(r)) continue;
        const { target } = choiceFor(r.id);
        // Only what the owner actually decided: a choice that differs from
        // the proposal, or any choice at all where the importer could not
        // make one. The rest is left to match the way the preview showed.
        if (target === proposed(r.id) && !byKey.get(r.id)?.needs_decision) {
          continue;
        }
        resolutions[r.id] = target
          ? { action: "link", target_member_id: target }
          : { action: "new" };
      }
      return {
        member_ids:
          included.length === members.length ? null : included.map((r) => r.id),
        ...(Object.keys(resolutions).length > 0
          ? { member_resolutions: resolutions }
          : {}),
      };
    },
  };
}
