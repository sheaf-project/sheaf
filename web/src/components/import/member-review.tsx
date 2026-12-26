import { useMemo, useState } from "react";
import { Eye } from "lucide-react";
import { useMembers } from "@/hooks/use-members";
import type {
  IncomingRecord,
  MemberReviewState,
} from "@/hooks/use-member-review";
import type { MemberFieldPolicy } from "@/lib/imports";
import type { Member } from "@/types/api";
import { ColorDot } from "@/components/color-dot";
import { MemberProfileDialog } from "@/components/member-profile";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { cn } from "@/lib/utils";

const EVIDENCE_TEXT: Record<string, string> = {
  identity: "Imported from here before",
  cross_reference: "Known by the same id in another app",
  name: "Same name",
};

/** Why a row is waiting on the owner, with the question it leaves them. */
function reasonText(reason: string | null | undefined, name: string): string {
  switch (reason) {
    case "name_shared_in_file":
      return `There's more than one ${name} in this file. Is this one of yours?`;
    case "name_shared_in_system":
      return `You already have more than one ${name}. Is this one of them?`;
    case "same_id_other_account":
      return "This matches one of your members, but it comes from a different account. Is it the same member?";
    default:
      return "";
  }
}

function memberLabel(m: Member): string {
  const parts = [m.name];
  // Pronouns alone do not always tell two same-named members apart.
  if (m.display_name && m.display_name !== m.name) {
    parts.push(`"${m.display_name}"`);
  }
  if (m.pronouns) parts.push(`(${m.pronouns})`);
  if (m.archived_at) parts.push("[archived]");
  return parts.join(" ");
}

/** The short line shown beside a file member's name. */
function incomingSummary(r: IncomingRecord): string {
  return [r.display_name !== r.name ? r.display_name : null, r.pronouns]
    .filter(Boolean)
    .join(" · ");
}

/** Whether the file says anything about this member beyond its name. */
function hasDetails(r: IncomingRecord): boolean {
  return Boolean(
    r.display_name || r.pronouns || r.color || r.pluralkit_id || r.description,
  );
}

function MemberAvatar({ member }: { member: Member }) {
  return (
    <Avatar size="sm">
      {member.avatar_url && <AvatarImage src={member.avatar_url} />}
      <AvatarFallback
        style={
          member.color ? { backgroundColor: member.color, color: "#fff" } : undefined
        }
      >
        {member.emoji?.trim() || member.name.charAt(0).toUpperCase()}
      </AvatarFallback>
    </Avatar>
  );
}

function ViewButton({ label, onClick }: { label: string; onClick: () => void }) {
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className="h-6 w-6 shrink-0 text-muted-foreground"
      aria-label={label}
      title={label}
      onClick={onClick}
    >
      <Eye className="h-3.5 w-3.5" />
    </Button>
  );
}

/**
 * What the file says about one of its members, laid out like the header of
 * a member's profile so the two read alike side by side.
 *
 * The description is the server's plain-text excerpt and is shown as text.
 * It comes out of an uploaded file, so it is never rendered as markdown.
 */
function IncomingDetailsDialog({
  record,
  onClose,
}: {
  record: IncomingRecord;
  onClose: () => void;
}) {
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle className="sr-only">{record.name}, in the file</DialogTitle>
          <DialogDescription>
            From the file you are importing.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <div className="flex items-center gap-4">
            <Avatar className="size-16">
              <AvatarFallback
                className="text-xl"
                style={
                  record.color
                    ? { backgroundColor: record.color, color: "#fff" }
                    : undefined
                }
              >
                {record.name.charAt(0).toUpperCase()}
              </AvatarFallback>
            </Avatar>
            <div className="min-w-0">
              <p className="break-words text-lg font-semibold">
                {record.display_name || record.name}
                {record.customFront && (
                  <Badge variant="secondary" className="ml-2 align-middle">
                    Custom front
                  </Badge>
                )}
              </p>
              {record.display_name && (
                <p className="break-words text-sm text-muted-foreground">
                  {record.name}
                </p>
              )}
              {record.pronouns && (
                <p className="break-words text-sm text-muted-foreground">
                  {record.pronouns}
                </p>
              )}
              {record.pluralkit_id && (
                <p className="text-xs text-muted-foreground font-mono">
                  PK: {record.pluralkit_id}
                </p>
              )}
            </div>
          </div>
          {record.description && (
            <div className="rounded-md border bg-muted/30 px-3 py-2">
              <p className="break-words text-sm">{record.description}</p>
            </div>
          )}
          <p className="text-xs text-muted-foreground">
            Only the start of the description is shown, as plain text. Pictures
            in the file are not shown here.
          </p>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/**
 * The members in the file, grouped by how much attention they need, with a
 * way to overrule any match.
 *
 * Rows stay in the group the preview put them in while they are edited, so
 * nothing jumps about under the cursor.
 */
export function MemberReview({ review }: { review: MemberReviewState }) {
  const { data: roster } = useMembers();
  const [openMatched, setOpenMatched] = useState(false);
  const [openNew, setOpenNew] = useState(false);
  // The popup that is open, if any: one of your members' profiles, or what
  // the file says about one of its own.
  const [viewingMemberId, setViewingMemberId] = useState<string | null>(null);
  const [viewingRecord, setViewingRecord] = useState<IncomingRecord | null>(null);

  const rosterById = useMemo(
    () => new Map((roster ?? []).map((m) => [m.id, m])),
    [roster],
  );
  const viewingMember = viewingMemberId ? rosterById.get(viewingMemberId) : undefined;

  if (review.records.length === 0) return null;

  const toCheck: IncomingRecord[] = [];
  const matched: IncomingRecord[] = [];
  const fresh: IncomingRecord[] = [];
  for (const r of review.records) {
    const match = review.matchFor(r.id);
    if (match?.needs_decision) toCheck.push(r);
    else if (match?.action === "link") matched.push(r);
    else fresh.push(r);
  }

  const linked = review.records.filter(
    (r) => review.choiceFor(r.id).target !== null,
  ).length;
  const members = review.records.filter((r) => r.selectable !== false);
  const included = members.filter((r) => review.choiceFor(r.id).include).length;

  function row(r: IncomingRecord) {
    return (
      <ReviewRow
        key={r.id}
        record={r}
        review={review}
        roster={roster ?? []}
        rosterById={rosterById}
        onViewMember={setViewingMemberId}
        onViewRecord={setViewingRecord}
      />
    );
  }

  return (
    <div className="space-y-3 border-t pt-3">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <Label>Members in this file: {review.records.length}</Label>
        <p className="text-xs text-muted-foreground">
          {review.records.length - linked} new · {linked} already yours
          {toCheck.length > 0 && ` · ${toCheck.length} to check`}
        </p>
      </div>

      {toCheck.length > 0 && (
        <section className="space-y-2">
          <h3 className="text-xs font-semibold uppercase tracking-wide text-amber-700 dark:text-amber-400">
            Needs a decision ({toCheck.length})
          </h3>
          <ul className="divide-y rounded-md border border-amber-500/50">
            {toCheck.map(row)}
          </ul>
        </section>
      )}

      {matched.length > 0 && (
        <ReviewGroup
          title={`Already yours (${matched.length})`}
          open={openMatched}
          onToggle={() => setOpenMatched(!openMatched)}
        >
          {matched.map(row)}
        </ReviewGroup>
      )}

      {fresh.length > 0 && (
        <ReviewGroup
          title={`New (${fresh.length})`}
          open={openNew}
          onToggle={() => setOpenNew(!openNew)}
        >
          {fresh.map(row)}
        </ReviewGroup>
      )}

      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        {members.length > 0 && (
          <>
            <span>
              {included} of {members.length} selected
            </span>
            <Button
              variant="ghost"
              size="sm"
              className="h-7 text-xs"
              onClick={() => review.setAllIncluded(included !== members.length)}
            >
              {included === members.length ? "Select none" : "Select all"}
            </Button>
          </>
        )}
        {linked > 0 && (
          <Button
            variant="ghost"
            size="sm"
            className="h-7 text-xs"
            onClick={review.makeAllNew}
          >
            Add all as new members
          </Button>
        )}
      </div>

      {viewingMember && (
        <MemberProfileDialog
          member={viewingMember}
          caption="One of your members."
          onClose={() => setViewingMemberId(null)}
        />
      )}
      {viewingRecord && (
        <IncomingDetailsDialog
          record={viewingRecord}
          onClose={() => setViewingRecord(null)}
        />
      )}
    </div>
  );
}

function ReviewGroup({
  title,
  open,
  onToggle,
  children,
}: {
  title: string;
  open: boolean;
  onToggle: () => void;
  children: React.ReactNode;
}) {
  return (
    <section className="space-y-2">
      <div className="flex items-center justify-between">
        <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
          {title}
        </h3>
        <Button
          variant="ghost"
          size="sm"
          className="h-7 text-xs"
          aria-expanded={open}
          onClick={onToggle}
        >
          {open ? "Hide" : "Show"}
        </Button>
      </div>
      {open && (
        <ul className="max-h-96 divide-y overflow-y-auto rounded-md border">
          {children}
        </ul>
      )}
    </section>
  );
}

function ReviewRow({
  record,
  review,
  roster,
  rosterById,
  onViewMember,
  onViewRecord,
}: {
  record: IncomingRecord;
  review: MemberReviewState;
  roster: Member[];
  rosterById: Map<string, Member>;
  /** Open one of your members' profiles in a popup. */
  onViewMember: (id: string) => void;
  /** Open what the file says about one of its members. */
  onViewRecord: (record: IncomingRecord) => void;
}) {
  const [changing, setChanging] = useState(false);
  const match = review.matchFor(record.id);
  const choice = review.choiceFor(record.id);
  const proposed = match?.action === "link" ? match.target_member_id : null;
  const selectable = record.selectable !== false;
  const dimmed = selectable && !choice.include;

  // A member can only be a member, and a custom front a custom front.
  const sameKind = roster.filter(
    (m) => m.is_custom_front === Boolean(record.customFront),
  );
  // The members the preview thought it might be come first.
  const candidateIds = new Set(match?.candidates ?? []);
  if (proposed) candidateIds.add(proposed);
  const candidates = sameKind.filter((m) => candidateIds.has(m.id));
  const others = sameKind.filter((m) => !candidateIds.has(m.id));
  const target = choice.target ? rosterById.get(choice.target) : undefined;

  const needsDecision = Boolean(match?.needs_decision);
  let why = "";
  if (needsDecision) why = reasonText(match?.reason, record.name);
  else if (choice.target !== proposed) why = "Your choice";
  else if (proposed) why = EVIDENCE_TEXT[match?.evidence ?? ""] ?? "";

  const selectId = `import-target-${record.id}`;
  const picker = (
    <>
      <label htmlFor={selectId} className="sr-only">
        Which member {record.name} is
      </label>
      <select
        id={selectId}
        value={choice.target ?? ""}
        disabled={dimmed}
        onChange={(e) => review.setTarget(record.id, e.target.value || null)}
        className="h-8 min-w-0 max-w-full rounded-md border border-input bg-background px-2 text-sm"
      >
        <option value="">New member</option>
        {candidates.length > 0 && (
          <optgroup label="Could be">
            {candidates.map((m) => (
              <option key={m.id} value={m.id}>
                {memberLabel(m)}
              </option>
            ))}
          </optgroup>
        )}
        {others.length > 0 && (
          <optgroup label={candidates.length > 0 ? "Someone else" : "Your members"}>
            {others.map((m) => (
              <option key={m.id} value={m.id}>
                {memberLabel(m)}
              </option>
            ))}
          </optgroup>
        )}
        {choice.target && !target && (
          <option value={choice.target}>A member no longer in your system</option>
        )}
      </select>
      {/* A candidate picked here already has a view button on its own
          option, in a row that lists them. */}
      {target && !(needsDecision && candidateIds.has(target.id)) && (
        <ViewButton
          label={`View ${target.name}'s profile`}
          onClick={() => onViewMember(target.id)}
        />
      )}
    </>
  );
  const summary = incomingSummary(record);

  return (
    <li
      className={cn(
        "flex flex-wrap items-center gap-x-3 gap-y-1.5 px-3 py-2 text-sm",
        dimmed && "opacity-60",
      )}
    >
      {!selectable ? (
        <span className="h-4 w-4 shrink-0" aria-hidden />
      ) : (
        <input
          type="checkbox"
          checked={choice.include}
          onChange={(e) => review.setInclude(record.id, e.target.checked)}
          aria-label={`Import ${record.name}`}
          className="h-4 w-4 shrink-0 rounded border-input"
        />
      )}
      <span
        className={cn(
          "flex min-w-0 flex-wrap items-center gap-x-1.5",
          // On a narrow screen the name takes the row, the button sits
          // beside it, and what it is matched to drops to its own line.
          !needsDecision && "flex-1 sm:flex-none",
        )}
      >
        <span className="min-w-0 break-words font-medium">{record.name}</span>
        {record.customFront && (
          <span className="text-xs text-muted-foreground">custom front</span>
        )}
        {/* What the file says about them, enough to tell two members with
            one name apart at a glance. The rest is behind the button. */}
        {summary && (
          <span className="min-w-0 break-words text-xs text-muted-foreground">
            {summary}
          </span>
        )}
        <ColorDot color={record.color ?? null} />
        {hasDetails(record) && (
          <ViewButton
            label={`View what the file says about ${record.name}`}
            onClick={() => onViewRecord(record)}
          />
        )}
      </span>

      {needsDecision ? (
        <>
          <p className="basis-full break-words pl-7 text-xs text-muted-foreground">
            {why}
          </p>
          <fieldset disabled={dimmed} className="basis-full space-y-1.5 pl-7">
            <legend className="sr-only">Which member {record.name} is</legend>
            {candidates.map((m) => (
              <div key={m.id} className="flex items-center gap-1.5">
                <label className="flex min-w-0 items-center gap-1.5 cursor-pointer">
                  <input
                    type="radio"
                    name={`import-choice-${record.id}`}
                    checked={choice.target === m.id}
                    onChange={() => review.setTarget(record.id, m.id)}
                    className="h-4 w-4 shrink-0 border-input"
                  />
                  <MemberAvatar member={m} />
                  <span className="min-w-0 break-words">
                    Same as your {memberLabel(m)}
                  </span>
                </label>
                <ViewButton
                  label={`View ${m.name}'s profile`}
                  onClick={() => onViewMember(m.id)}
                />
              </div>
            ))}
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5">
              <label className="flex items-center gap-1.5 cursor-pointer">
                <input
                  type="radio"
                  name={`import-choice-${record.id}`}
                  checked={choice.target === null}
                  onChange={() => review.setTarget(record.id, null)}
                  className="h-4 w-4 shrink-0 border-input"
                />
                New member
              </label>
              {others.length > 0 &&
                (changing ||
                (choice.target !== null && !candidateIds.has(choice.target)) ? (
                  <span className="flex min-w-0 items-center gap-1.5">{picker}</span>
                ) : (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 text-xs"
                    onClick={() => setChanging(true)}
                  >
                    Someone else
                  </Button>
                ))}
            </div>
          </fieldset>
        </>
      ) : changing ? (
        <span className="flex min-w-0 basis-full items-center gap-2 pl-7 sm:flex-1 sm:basis-48 sm:pl-0">
          <span aria-hidden className="text-muted-foreground">
            →
          </span>
          {picker}
        </span>
      ) : (
        <>
          <span className="order-last flex min-w-0 basis-full flex-wrap items-center gap-x-1.5 pl-7 text-muted-foreground sm:order-none sm:flex-1 sm:basis-0 sm:pl-0">
            <span aria-hidden>→</span>
            {choice.target === null ? (
              "New member"
            ) : target ? (
              <>
                <MemberAvatar member={target} />
                <span className="min-w-0 break-words">{memberLabel(target)}</span>
                <ViewButton
                  label={`View ${target.name}'s profile`}
                  onClick={() => onViewMember(target.id)}
                />
              </>
            ) : (
              "A member no longer in your system"
            )}
            {why && <span className="text-xs">· {why}</span>}
          </span>
          <Button
            variant="ghost"
            size="sm"
            className="h-7 text-xs"
            disabled={dimmed}
            onClick={() => setChanging(true)}
          >
            Change
          </Button>
        </>
      )}
    </li>
  );
}

/**
 * What to do with the details of members the import matched. Replaces the
 * old skip / update / create choice: adding a member as new is now decided
 * per member, in the list above.
 */
export function FieldPolicyField({
  value,
  onChange,
}: {
  value: MemberFieldPolicy;
  onChange: (v: MemberFieldPolicy) => void;
}) {
  const options: { value: MemberFieldPolicy; label: string; hint: string }[] = [
    {
      value: "skip",
      label: "Keep my details, add the imported history",
      hint: "Their profile stays exactly as it is. Fronts, groups and other history in the file are added to them.",
    },
    {
      value: "fill",
      label: "Fill in anything I've left blank",
      hint: "Only empty fields are filled in from the file. Nothing you have written is replaced.",
    },
    {
      value: "update",
      label: "Replace my details with the file's",
      hint: "The file's details overwrite theirs. A description that gets replaced is kept in the member's revision history.",
    },
  ];
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium">For members you already have</legend>
      {options.map((o) => (
        <label
          key={o.value}
          className="flex items-start gap-2 text-sm cursor-pointer"
        >
          <input
            type="radio"
            name="member-field-policy"
            checked={value === o.value}
            onChange={() => onChange(o.value)}
            className="mt-0.5 h-4 w-4 shrink-0 border-input"
          />
          <span>
            {o.label}
            <span className="block text-xs text-muted-foreground">{o.hint}</span>
          </span>
        </label>
      ))}
      <p className="text-xs text-muted-foreground">
        Nothing is deleted by an import.
      </p>
    </fieldset>
  );
}

/**
 * Whether members the import creates get an "Imported from ..." line in
 * their note. `app` is null where the file says which app wrote it
 * (PluralPort), and the line is never added for a file Sheaf wrote.
 */
export function ProvenanceField({
  app,
  checked,
  onChange,
}: {
  app: string | null;
  checked: boolean;
  onChange: (v: boolean) => void;
}) {
  return (
    <label className="flex items-start gap-2 text-sm cursor-pointer">
      <input
        type="checkbox"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
        className="mt-0.5 h-4 w-4 shrink-0 rounded border-input"
      />
      <span>
        Note where each new member came from
        <span className="block text-xs text-muted-foreground">
          Adds &quot;Imported from {app ?? "the app that wrote the file"} on
          today&apos;s date&quot; to the note of each member this import
          creates.
          {app === null && " Not added for a file exported from Sheaf."} Members
          you already have are not touched.
        </span>
      </span>
    </label>
  );
}
