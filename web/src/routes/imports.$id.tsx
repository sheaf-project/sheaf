/**
 * Import job detail page — /imports/:id.
 *
 * Polls the job while it's non-terminal so an in-flight import shows
 * live counts, then settles into the final report: a summary card of
 * what was imported plus a per-record events table grouped by level.
 */
import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { memberKeys, useMembers } from "@/hooks/use-members";
import type { Member } from "@/types/api";
import { PageHeader } from "@/components/page-header";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import {
  type ImportJobEvent,
  type ImportJobStatus,
  SOURCE_LABELS,
  deleteImportJob,
  getImportJob,
  isTerminal,
  pollWhileActive,
} from "@/lib/imports";

function StatusBadge({ status }: { status: ImportJobStatus }) {
  const variant =
    status === "failed"
      ? "destructive"
      : status === "cancelled"
        ? "outline"
        : status === "complete"
          ? "default"
          : "secondary";
  return <Badge variant={variant}>{status}</Badge>;
}

/** Render a counts dict as a labelled grid. Keys are snake_case from
 * the backend (members_imported, ...) — humanise them for display. */
function CountsGrid({ counts }: { counts: Record<string, number> }) {
  const entries = Object.entries(counts).filter(([, v]) => v !== 0);
  if (entries.length === 0) {
    return (
      <p className="text-sm text-muted-foreground">
        Nothing imported yet.
      </p>
    );
  }
  return (
    <div className="grid grid-cols-2 gap-2 text-sm">
      {entries.map(([key, value]) => (
        <div key={key}>
          {key.replace(/_/g, " ")}: <strong>{value.toLocaleString()}</strong>
        </div>
      ))}
    </div>
  );
}

const LEVEL_ORDER: Record<ImportJobEvent["level"], number> = {
  error: 0,
  warning: 1,
  info: 2,
};

const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi;

function MemberLink({ member }: { member: Member }) {
  return (
    <Link
      to={`/members?member=${member.id}`}
      className="font-medium underline underline-offset-2"
    >
      {member.name}
    </Link>
  );
}

/**
 * A report line with any member ids in it shown as the member's name.
 *
 * The report is stored in plaintext and member names are not, so the
 * importer refers to members by id and the name is filled in here, from the
 * roster this browser already has, as a link to that member. An id that is
 * not on the roster (a member deleted since) is left as it was written.
 *
 * The importer labels what it lists ("ids a, b", "id a"), which is right for
 * an id and reads wrongly in front of a name, so the label goes with the id.
 */
function withMemberNames(text: string, roster: Map<string, Member>): ReactNode {
  const out: ReactNode[] = [];
  let last = 0;
  for (const found of text.matchAll(UUID)) {
    const member = roster.get(found[0].toLowerCase());
    if (!member) continue;
    out.push(text.slice(last, found.index).replace(/\bids? $/, ""));
    out.push(<MemberLink key={found.index} member={member} />);
    last = found.index + found[0].length;
  }
  if (out.length === 0) return text;
  out.push(text.slice(last));
  return out;
}

const MATCHED_BY: Record<string, string> = {
  decision: "as you chose in the review",
  identity: "by its id in the app it came from",
  cross_reference: "by an id it has in another app",
  name: "by name",
};

const ADDED_BECAUSE: Record<string, string> = {
  name_shared_in_file:
    "more than one member in the file has this name",
  name_shared_in_system: "more than one of your members has this name",
  same_id_other_account:
    "one of your members has the same id under a different account",
};

/** How many rows of one kind the members card shows before "Show all". */
const MATCH_ROWS_SHOWN = 8;

function MatchList({
  title,
  events,
  roster,
  rosterLoading,
  describe,
}: {
  title: string;
  events: ImportJobEvent[];
  roster: Map<string, Member>;
  /** The roster is being fetched: a member not on it may just not be here yet. */
  rosterLoading: boolean;
  describe: (event: ImportJobEvent) => string;
}) {
  const [all, setAll] = useState(false);
  if (events.length === 0) return null;
  const shown = all ? events : events.slice(0, MATCH_ROWS_SHOWN);
  return (
    <section className="space-y-1">
      <h3 className="text-sm font-medium">
        {title} ({events.length})
      </h3>
      <ul className="text-sm">
        {shown.map((event, i) => {
          const member = event.member_id ? roster.get(event.member_id) : undefined;
          return (
            <li key={i} className="border-b border-border/50 py-1.5 last:border-0">
              {member ? (
                <MemberLink member={member} />
              ) : rosterLoading ? (
                <Skeleton className="inline-block h-4 w-24 align-middle" />
              ) : (
                <span className="text-muted-foreground">
                  A member no longer in your system
                </span>
              )}
              <span className="ml-2 text-muted-foreground">{describe(event)}</span>
            </li>
          );
        })}
      </ul>
      {events.length > MATCH_ROWS_SHOWN && (
        <Button
          variant="ghost"
          size="sm"
          className="h-7 text-xs"
          onClick={() => setAll(!all)}
        >
          {all ? "Show fewer" : `Show all ${events.length}`}
        </Button>
      )}
    </section>
  );
}

/** What the import did about members that were, or might have been, ones
 *  already in the system. Built from the `member_match` events. */
function MemberMatches({
  events,
  roster,
  rosterLoading,
}: {
  events: ImportJobEvent[];
  roster: Map<string, Member>;
  rosterLoading: boolean;
}) {
  if (events.length === 0) return null;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Members</CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <MatchList
          title="Added as new, because the match wasn't clear"
          events={events.filter((e) => !e.matched)}
          roster={roster}
          rosterLoading={rosterLoading}
          describe={(e) => ADDED_BECAUSE[e.reason ?? ""] ?? ""}
        />
        <MatchList
          title="Matched to members you already had"
          events={events.filter((e) => e.matched)}
          roster={roster}
          rosterLoading={rosterLoading}
          describe={(e) => MATCHED_BY[e.evidence ?? ""] ?? ""}
        />
      </CardContent>
    </Card>
  );
}

function EventRow({
  event,
  roster,
}: {
  event: ImportJobEvent;
  roster: Map<string, Member>;
}) {
  const color =
    event.level === "error"
      ? "text-destructive"
      : event.level === "warning"
        ? "text-amber-600 dark:text-amber-500"
        : "text-muted-foreground";
  return (
    <div className="flex gap-2 border-b border-border/50 py-1.5 text-sm last:border-0">
      <span className={`w-16 shrink-0 font-medium ${color}`}>{event.level}</span>
      <span className="w-24 shrink-0 text-muted-foreground">{event.stage}</span>
      <span className="flex-1">
        {withMemberNames(event.message, roster)}
        {event.record_ref ? (
          <span className="ml-1 text-muted-foreground">({event.record_ref})</span>
        ) : null}
      </span>
    </div>
  );
}

export function ImportDetailPage() {
  const { id = "" } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const qc = useQueryClient();

  const { data: job, isLoading, isError } = useQuery({
    queryKey: ["import-job", id],
    queryFn: () => getImportJob(id),
    refetchInterval: (query) => pollWhileActive(query.state.data?.status),
  });

  const mutate = useMutation({
    mutationFn: () => deleteImportJob(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["import-job", id] });
      qc.invalidateQueries({ queryKey: ["import-jobs"] });
    },
    onError: (e) =>
      toast.error(e instanceof Error ? e.message : "Action failed"),
  });

  const { data: members, isFetching: rosterLoading } = useMembers();
  const roster = useMemo(
    () => new Map((members ?? []).map((m) => [m.id, m])),
    [members],
  );

  // An import writes behind the cache's back: the members it created are
  // not on the roster this browser fetched before it ran, and the report
  // names members from that roster. So a finished job means fetching again.
  // If it finished while this page was watching, everything else the app has
  // cached (groups, fronts, fields, ...) is as out of date as the roster, and
  // is marked stale too; a report opened later only needs the roster.
  const status = job?.status;
  const watched = useRef<{ id: string; active: boolean }>({ id, active: false });
  useEffect(() => {
    if (watched.current.id !== id) watched.current = { id, active: false };
    if (status === undefined) return;
    if (!isTerminal(status)) {
      watched.current.active = true;
      return;
    }
    if (watched.current.active) {
      watched.current.active = false;
      qc.invalidateQueries();
    } else {
      qc.invalidateQueries({ queryKey: memberKeys.all });
    }
  }, [id, status, qc]);

  // One event per member the import matched (or could not settle). They
  // get a card of their own, by name, so they are kept out of the table.
  const matchEvents = useMemo(
    () => (job?.events ?? []).filter((e) => e.stage === "member_match"),
    [job],
  );
  // Errors first, then warnings, then info - failures belong up top, not
  // buried under a wall of info lines.
  const sortedEvents = useMemo(() => {
    if (!job) return [];
    return job.events
      .filter((e) => e.stage !== "member_match")
      .sort((a, b) => LEVEL_ORDER[a.level] - LEVEL_ORDER[b.level]);
  }, [job]);

  if (isLoading) {
    return (
      <>
        <PageHeader title="Import" />
        <Skeleton className="h-48 max-w-2xl" />
      </>
    );
  }

  if (isError || !job) {
    return (
      <>
        <PageHeader title="Import" />
        <Card className="max-w-lg">
          <CardContent className="py-6 text-sm text-muted-foreground">
            Import not found. It may have been deleted, or the link is wrong.
            <div className="mt-4">
              <Button variant="outline" size="sm" asChild>
                <Link to="/imports">Back to imports</Link>
              </Button>
            </div>
          </CardContent>
        </Card>
      </>
    );
  }

  const terminal = isTerminal(job.status);
  const errorCount = job.events.filter((e) => e.level === "error").length;
  const warningCount = job.events.filter((e) => e.level === "warning").length;

  return (
    <>
      <PageHeader title={`Import — ${SOURCE_LABELS[job.source]}`}>
        <Button variant="outline" size="sm" asChild>
          <Link to="/imports">All imports</Link>
        </Button>
      </PageHeader>

      <div className="grid max-w-2xl gap-4">
        <Card>
          <CardHeader className="flex-row items-center justify-between">
            <CardTitle className="text-base">Status</CardTitle>
            <StatusBadge status={job.status} />
          </CardHeader>
          <CardContent className="space-y-3">
            {!terminal && (
              <p className="text-sm text-muted-foreground">
                {job.status === "pending"
                  ? "Queued — the importer will pick this up shortly."
                  : "Importing… this page updates automatically."}
              </p>
            )}
            {job.status === "failed" && job.last_error && (
              <p className="text-sm text-destructive">{job.last_error}</p>
            )}
            <CountsGrid counts={job.counts} />
            {terminal && (errorCount > 0 || warningCount > 0) && (
              <p className="text-sm text-muted-foreground">
                {errorCount > 0 && `${errorCount} error(s)`}
                {errorCount > 0 && warningCount > 0 && ", "}
                {warningCount > 0 && `${warningCount} warning(s)`}
                {" — see the report below."}
              </p>
            )}
            <div className="flex gap-2 pt-1">
              {job.status === "pending" && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => mutate.mutate()}
                  disabled={mutate.isPending}
                >
                  Cancel
                </Button>
              )}
              {terminal && !job.archived_at && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() =>
                    mutate.mutate(undefined, {
                      onSuccess: () => navigate("/imports"),
                    })
                  }
                  disabled={mutate.isPending}
                >
                  Archive
                </Button>
              )}
              <Button variant="outline" size="sm" asChild>
                <Link to="/import">New import</Link>
              </Button>
            </div>
          </CardContent>
        </Card>

        <MemberMatches
          events={matchEvents}
          roster={roster}
          rosterLoading={rosterLoading}
        />

        {sortedEvents.length > 0 && (
          <Card>
            <CardHeader>
              <CardTitle className="text-base">
                Report ({sortedEvents.length} event
                {sortedEvents.length === 1 ? "" : "s"})
              </CardTitle>
            </CardHeader>
            <CardContent>
              {sortedEvents.map((event, i) => (
                <EventRow key={i} event={event} roster={roster} />
              ))}
            </CardContent>
          </Card>
        )}
      </div>
    </>
  );
}
