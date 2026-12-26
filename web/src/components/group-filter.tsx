import { Badge } from "@/components/ui/badge";
import { ColorDot } from "@/components/color-dot";
import { cn } from "@/lib/utils";
import {
  buildGroupTree,
  flattenGroupTree,
  getDescendantIds,
} from "@/lib/group-tree";
import type { Group } from "@/types/api";

/**
 * Pick one group to filter a member list by: "All groups", then a badge per
 * group, nested groups indented under their parent.
 *
 * A group stands for itself and everything nested under it (see
 * `getSubtreeMemberIds`), so the groups under the active one are ringed.
 * Clicking the active group clears the filter.
 *
 * Shared by the member picker in the front dialogs and the Members page, so
 * the filter looks and behaves the same in both.
 */
export function GroupFilterBadges({
  groups,
  activeGroupId,
  onChange,
}: {
  groups: Group[];
  activeGroupId: string | null;
  onChange: (groupId: string | null) => void;
}) {
  const activeSubtreeIds =
    activeGroupId !== null ? getDescendantIds(activeGroupId, groups) : null;
  return (
    <div className="flex flex-wrap gap-1.5">
      <Badge
        variant={activeGroupId === null ? "default" : "outline"}
        className="cursor-pointer select-none"
        onClick={() => onChange(null)}
      >
        All groups
      </Badge>
      {flattenGroupTree(buildGroupTree(groups), new Set()).map(
        ({ group: g, depth }) => {
          const inActiveSubtree = activeSubtreeIds?.has(g.id) ?? false;
          return (
            <Badge
              key={g.id}
              variant={activeGroupId === g.id ? "default" : "outline"}
              style={
                depth > 0
                  ? { marginLeft: Math.min(depth, 4) * 10 }
                  : undefined
              }
              className={cn(
                "cursor-pointer select-none gap-1.5",
                inActiveSubtree && "ring-1 ring-primary/50",
              )}
              onClick={() => onChange(activeGroupId === g.id ? null : g.id)}
            >
              {g.color && <ColorDot color={g.color} />}
              {g.name}
            </Badge>
          );
        },
      )}
    </div>
  );
}
