import { useId, useState } from "react";
import { ChevronDown, ChevronRight, Search } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ColorDot } from "@/components/color-dot";
import { GroupFilterBadges } from "@/components/group-filter";
import type { Group } from "@/types/api";

/**
 * The search box and group filter above the Members page roster.
 *
 * The search box is always there. The group filter is the same control the
 * member picker in the front dialogs uses, kept behind a toggle so a system
 * with many groups does not push the roster down the page; while it is
 * closed the toggle names the group in use, so a filter is never applied
 * out of sight. What is typed and picked lasts as long as the page is open:
 * a browsing convenience, not a preference.
 */
export function MemberFilterBar({
  search,
  onSearchChange,
  groups,
  activeGroupId,
  onGroupChange,
  shown,
  total,
}: {
  search: string;
  onSearchChange: (value: string) => void;
  groups: Group[];
  /** The group filtered by, or null. Must be one of `groups`. */
  activeGroupId: string | null;
  onGroupChange: (groupId: string | null) => void;
  /** How many of `total` the filters leave. Shown only while filtering. */
  shown: number;
  total: number;
}) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const activeGroup = groups.find((g) => g.id === activeGroupId) ?? null;
  const filtering = search.trim() !== "" || activeGroup !== null;

  return (
    <div className="mb-4 space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative w-full sm:w-72">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={search}
            onChange={(e) => onSearchChange(e.target.value)}
            placeholder="Search by name or pronouns"
            aria-label="Search members"
            className="pl-9"
          />
        </div>
        {groups.length > 0 && (
          <Button
            type="button"
            variant="outline"
            aria-expanded={open}
            aria-controls={panelId}
            onClick={() => setOpen((v) => !v)}
            className="min-w-0 max-w-full"
          >
            {open ? (
              <ChevronDown className="text-muted-foreground" />
            ) : (
              <ChevronRight className="text-muted-foreground" />
            )}
            {activeGroup ? (
              <>
                <span className="text-muted-foreground">Group:</span>
                {activeGroup.color && <ColorDot color={activeGroup.color} />}
                <span className="truncate">{activeGroup.name}</span>
              </>
            ) : (
              "Filter by group"
            )}
          </Button>
        )}
        {filtering && (
          <>
            <p className="text-sm text-muted-foreground" aria-live="polite">
              Showing {shown} of {total}
            </p>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => {
                onSearchChange("");
                onGroupChange(null);
              }}
            >
              Clear
            </Button>
          </>
        )}
      </div>
      {open && groups.length > 0 && (
        <div id={panelId}>
          <GroupFilterBadges
            groups={groups}
            activeGroupId={activeGroup?.id ?? null}
            onChange={onGroupChange}
          />
        </div>
      )}
    </div>
  );
}
