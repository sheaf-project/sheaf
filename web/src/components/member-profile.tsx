import { lazy, Suspense, useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { useCustomFields, useMemberFieldValues } from "@/hooks/use-custom-fields";
import { useDateFormatters } from "@/hooks/use-date-formatters";
import { useMembers } from "@/hooks/use-members";
import { unwrapValue } from "@/lib/custom-fields";
import { getMemberTags } from "@/lib/members";
import { formatSliderValue, sliderOptions } from "@/lib/slider-fields";
import { getMySystem } from "@/lib/systems";
import { ColorDot } from "@/components/color-dot";
import { PrivacyLevelTag } from "@/components/privacy-level-select";
import { RelationshipsEditor } from "@/components/relationships-editor";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import type { Member, Tag } from "@/types/api";

const MarkdownPreview = lazy(() =>
  import("@/components/bio-editor").then((m) => ({ default: m.MarkdownPreview })),
);

/*
 * A member's profile, read-only, in the pieces the Members page view is made
 * of. That view and the profile popup below are both built from these, so
 * what a member looks like is written once.
 *
 * Each piece renders its blocks as siblings (a fragment), for a parent that
 * spaces its children.
 */

/** Banner, avatar, names and the other header lines, then bio and notes. */
export function MemberProfileIdentity({ member }: { member: Member }) {
  const { data: system } = useQuery({
    queryKey: ["system", "me"],
    queryFn: getMySystem,
  });
  const { formatBirthday, formatDate } = useDateFormatters();

  return (
    <>
      {member.banner_url && (
        <img
          src={member.banner_url}
          alt=""
          className="aspect-[3/1] w-full rounded-md object-cover"
        />
      )}
      {/* Header: avatar + name + pronouns */}
      <div className="flex items-center gap-4">
        <Avatar className="size-16">
          {member.avatar_url && <AvatarImage src={member.avatar_url} />}
          <AvatarFallback
            className="text-xl"
            style={member.color ? { backgroundColor: member.color, color: "#fff" } : undefined}
          >
            {member.emoji?.trim() || member.name.charAt(0).toUpperCase()}
          </AvatarFallback>
        </Avatar>
        <div>
          <p className="text-lg font-semibold">
            {member.emoji && <span className="mr-1.5">{member.emoji}</span>}
            {member.display_name || member.name}
            {member.archived_at && (
              <Badge variant="secondary" className="ml-2 align-middle">
                Archived
              </Badge>
            )}
          </p>
          {member.display_name && (
            <p className="text-sm text-muted-foreground">{member.name}</p>
          )}
          {member.pronouns && (
            <p className="text-sm text-muted-foreground">{member.pronouns}</p>
          )}
          {member.birthday && (
            <p className="text-sm text-muted-foreground">
              {formatBirthday(member.birthday)}
            </p>
          )}
          {member.pluralkit_id && (
            <p className="text-xs text-muted-foreground font-mono">
              PK: {member.pluralkit_id}
            </p>
          )}
          {system?.show_member_created_date && (
            <p className="text-xs text-muted-foreground">
              Created {formatDate(member.created_at)}
            </p>
          )}
        </div>
      </div>

      {/* Bio */}
      {member.description && (
        <div className="rounded-md border bg-muted/30 px-3 py-2">
          <Suspense fallback={<p className="text-sm text-muted-foreground">Loading...</p>}>
            <MarkdownPreview content={member.description} />
          </Suspense>
        </div>
      )}

      {/* Notes - scratchpad surface, deliberately separate from bio */}
      {member.note && (
        <div className="rounded-md border border-dashed bg-muted/20 px-3 py-2">
          <p className="mb-1 text-xs font-medium uppercase tracking-wide text-muted-foreground">
            Notes
          </p>
          <Suspense fallback={<p className="text-sm text-muted-foreground">Loading...</p>}>
            <MarkdownPreview content={member.note} />
          </Suspense>
        </div>
      )}
    </>
  );
}

/** Custom field values, then relationships (read-only). */
export function MemberProfileDetails({ member }: { member: Member }) {
  const { data: fields } = useCustomFields();
  const { data: values } = useMemberFieldValues(member.id);
  const { data: allMembers } = useMembers();

  const fieldDisplay = useMemo(() => {
    if (!fields || !values) return [];
    const byField = new Map(fields.map((f) => [f.id, f]));
    const valMap: Record<string, string> = {};
    for (const v of values) {
      const field = byField.get(v.field_id);
      const raw = unwrapValue(v.value);
      if (field?.field_type === "slider") {
        // The same reading the public profile shows ("62%", "172.5 cm").
        valMap[v.field_id] = formatSliderValue(raw, sliderOptions(field.options));
        continue;
      }
      valMap[v.field_id] = Array.isArray(raw)
        ? raw.map(String).join(", ")
        : typeof raw === "object" && raw !== null
          ? ""
          : String(raw ?? "");
    }
    return fields
      .filter((f) => valMap[f.id])
      .map((f) => ({ name: f.name, value: valMap[f.id], privacy: f.privacy }));
  }, [fields, values]);

  return (
    <>
      {/* Custom fields */}
      {fieldDisplay.length > 0 && (
        <div className="space-y-1">
          {fieldDisplay.map((f) => (
            <div key={f.name} className="flex items-baseline gap-2 text-sm">
              <span className="text-muted-foreground">{f.name}:</span>
              <span className="min-w-0 wrap-anywhere">{f.value}</span>
              {/* Same read-only level tag the editor shows, so the two
                  views of a member never disagree about who can see a
                  field. */}
              <PrivacyLevelTag level={f.privacy} />
            </div>
          ))}
        </div>
      )}

      {/* Relationships (read-only; managed from the editor) */}
      <RelationshipsEditor
        nodeId={member.id}
        scope="member"
        readOnly
        nodes={(allMembers ?? [])
          .filter((m) => m.id !== member.id)
          .map((m) => ({ id: m.id, name: m.display_name || m.name }))}
      />
    </>
  );
}

/** A member's tags as badges. */
export function MemberTagBadges({ tags }: { tags: Tag[] }) {
  return (
    <>
      {tags.map((t) => (
        <Badge key={t.id} variant="outline" className="gap-1.5">
          <ColorDot color={t.color} />
          {t.name}
        </Badge>
      ))}
    </>
  );
}

function MemberProfileTags({ memberId }: { memberId: string }) {
  const { data: tags } = useQuery({
    queryKey: ["member", memberId, "tags"],
    queryFn: () => getMemberTags(memberId),
  });
  if (!tags || tags.length === 0) return null;
  return (
    <div className="space-y-2">
      <Label className="text-xs text-muted-foreground">Tags</Label>
      <div className="flex flex-wrap gap-1.5">
        <MemberTagBadges tags={tags} />
      </div>
    </div>
  );
}

/**
 * A member's profile in a popup, for looking someone up without leaving
 * what you are doing (the import review uses it to tell members apart).
 *
 * The same profile the Members page view shows, minus everything that edits
 * or navigates away: no Edit, Journal, Wall or History, tags are shown but
 * not editable, and the notify-on-front settings are left out.
 */
export function MemberProfileDialog({
  member,
  caption,
  onClose,
}: {
  member: Member;
  /** A line above the profile saying whose it is, where that needs saying. */
  caption?: string;
  onClose: () => void;
}) {
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle className="sr-only">{member.name}</DialogTitle>
          {caption && <DialogDescription>{caption}</DialogDescription>}
        </DialogHeader>
        <div className="space-y-4">
          <MemberProfileIdentity member={member} />
          <MemberProfileDetails member={member} />
          <MemberProfileTags memberId={member.id} />
        </div>
      </DialogContent>
    </Dialog>
  );
}
