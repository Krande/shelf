import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
} from "react";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useNavigate, useSearchParams } from "react-router";
import {
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  ArrowUpDown,
  ChevronDown,
  ChevronRight,
  Download,
  FolderClosed,
  Loader2,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  RotateCcw,
  Search,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import {
  canEdit,
  fetchInherited,
  fetchMySpaces,
  updateSpaceProfile,
  type Space,
} from "@/api/spaces";
import {
  BUILTIN_COLUMNS,
  columnLabel,
  fieldColumnHint,
  fieldColumns,
  fieldOf,
  isFieldColumn,
  readOverride,
  resolveProfile,
  sourceKey,
  sourceName,
  toggleColumn,
  writeOverride,
  type ColumnKey,
} from "@/lib/libraryColumns";
import {
  PREF_SUBCOLLECTION_AUTO_EXPAND_BELOW,
  usePref,
} from "@/auth/prefs";
import {
  baseAfter,
  editTarget,
  saveErrorText,
  saveItem,
  type EditTarget,
} from "@/lib/saveItem";
import { buildSubcollectionGroups } from "@/lib/subcollections";
import {
  ALL_SEARCH_SCOPES,
  createItem,
  deleteItem,
  getItem,
  isBuiltinScope,
  isDefaultScope,
  isSearchScope,
  listItems,
  permanentDeleteItem,
  restoreItem,
  scopeLabel,
  scopeRankOrder,
  type Item,
  type ItemFields,
  type ItemSort,
  type ItemStatus,
  type SearchScope,
  type SortDirection,
} from "@/api/items";
import { errorText } from "@/api/client";
import {
  addItemToCollection,
  listCollections,
  updateCollection,
  type Collection,
} from "@/api/collections";
import { fetchPins } from "@/api/standards";
import {
  listTags,
  tagNames,
  type Tag,
} from "@/api/tags";
import {
  type ArchiveOptions,
  downloadItemPdfsZip,
  listAttachments,
  opensInReader,
  UPLOAD_ACCEPT,
  UPLOAD_EXTENSION,
  uploadAttachment,
  UploadUnconfirmedError,
} from "@/api/attachments";
import { itemTypeLabel } from "@/api/itemFields";
import { useDebounce } from "@/hooks/useDebounce";
import { carriesFiles, useFileDrag } from "@/hooks/useFileDrag";
import { useResizableWidth } from "@/hooks/useResizableWidth";
import {
  useColumnWidths,
  type ColumnWidths,
} from "@/hooks/useColumnWidths";
import AppShell from "@/components/layout/AppShell";
import ItemForm, {
  type ItemFormSubmission,
} from "@/components/library/ItemForm";
import ItemDetail from "@/components/library/ItemDetail";
import TagChips from "@/components/library/TagChips";
import CollectionRail, {
  ITEM_DRAG_TYPE,
} from "@/components/library/CollectionRail";
import ArchiveDownloadDialog from "@/components/library/ArchiveDownloadDialog";
import BulkAddToCollection from "@/components/library/BulkAddToCollection";
import BulkCopyToSpace from "@/components/library/BulkCopyToSpace";
import SearchScopePopover from "@/components/library/SearchScopePopover";
import ColumnPicker from "@/components/library/ColumnPicker";
import FulltextHitsRow from "@/components/library/FulltextHitsRow";

function formatDate(s: string): string {
  return new Date(s).toLocaleString();
}

function itemTitle(item: Item): string {
  const t = item.data?.title;
  return typeof t === "string" && t.trim() ? t : "(untitled)";
}

function creatorSummary(item: Item): string {
  const cs = item.data.creators;
  if (!cs || cs.length === 0) return "";
  const first = cs[0];
  const name =
    first.name || [first.firstName, first.lastName].filter(Boolean).join(" ");
  return cs.length > 1 ? `${name} et al.` : name;
}

type View = "library" | "trash";

function primaryScopeMatch(
  item: Item,
  needle: string,
  enabled: Set<SearchScope>,
): SearchScope | null {
  if (
    enabled.has("title") &&
    typeof item.data.title === "string" &&
    item.data.title.toLowerCase().includes(needle)
  ) {
    return "title";
  }
  if (
    enabled.has("designation") &&
    typeof item.data.designation === "string" &&
    item.data.designation.toLowerCase().includes(needle)
  ) {
    return "designation";
  }
  if (enabled.has("creators")) {
    const creators = item.data.creators ?? [];
    const blob = creators
      .map((c) =>
        [c.firstName, c.lastName, c.name].filter(Boolean).join(" "),
      )
      .join(" ")
      .toLowerCase();
    if (blob.includes(needle)) return "creators";
  }
  if (
    enabled.has("abstract") &&
    typeof item.data.abstractNote === "string" &&
    item.data.abstractNote.toLowerCase().includes(needle)
  ) {
    return "abstract";
  }
  if (
    enabled.has("extra") &&
    typeof item.data.extra === "string" &&
    item.data.extra.toLowerCase().includes(needle)
  ) {
    return "extra";
  }
  // Opted-in metadata fields, below the built-ins as the server ranks them.
  for (const s of enabled) {
    if (isBuiltinScope(s)) continue;
    const v = (item.data as Record<string, unknown>)[s.slice("field:".length)];
    const text =
      typeof v === "string" ? v : typeof v === "number" ? String(v) : "";
    if (text.toLowerCase().includes(needle)) return s;
  }
  return null;
}


/**
 * The grab strip on a column's right edge.
 *
 * Absolutely positioned so it costs the header no layout, and it stops
 * its own events: every sortable column is a click-to-sort target, and
 * taking hold of its edge is not a request to re-sort.
 */
function ColumnResizer({
  columnKey,
  columns,
}: {
  columnKey: string;
  columns: ColumnWidths;
}) {
  return (
    <span
      role="separator"
      aria-orientation="vertical"
      aria-label={`Resize column`}
      tabIndex={0}
      onPointerDown={columns.onPointerDown(columnKey)}
      onKeyDown={columns.onKeyDown(columnKey)}
      onClick={(e) => e.stopPropagation()}
      onDoubleClick={(e) => {
        e.stopPropagation();
        columns.onKeyDown(columnKey)({
          key: "Home",
          preventDefault: () => {},
          stopPropagation: () => {},
        } as React.KeyboardEvent);
      }}
      className="absolute right-0 top-0 h-full w-1.5 cursor-col-resize select-none"
      style={{
        backgroundColor:
          columns.resizing === columnKey
            ? "var(--color-accent)"
            : "transparent",
      }}
    />
  );
}

function SortHeader({
  label,
  column,
  activeSort,
  direction,
  onClick,
  columnKey,
  columns,
}: {
  label: string;
  column: ItemSort;
  activeSort: ItemSort;
  direction: SortDirection;
  onClick: (col: ItemSort) => void;
  columnKey: string;
  columns: ColumnWidths;
}) {
  const active = activeSort === column;
  const Icon = active
    ? direction === "asc"
      ? ArrowUp
      : ArrowDown
    : ArrowUpDown;
  return (
    <th
      onClick={() => onClick(column)}
      className="relative cursor-pointer select-none overflow-hidden px-4 py-2 hover:opacity-80"
      style={{ width: columns.width(columnKey) }}
    >
      <span className="flex min-w-0 items-center gap-1">
        <span className="truncate">{label}</span>
        <Icon
          className="h-3 w-3 shrink-0"
          style={{
            color: active ? "var(--color-accent)" : "var(--color-text-muted)",
            opacity: active ? 1 : 0.5,
          }}
        />
      </span>
      <ColumnResizer columnKey={columnKey} columns={columns} />
    </th>
  );
}

// Starting widths, near enough to what the auto layout produced that
// turning the table fixed is not itself a visible change. A metadata
// field column has no entry and starts at the hook's 160.
const COLUMN_DEFAULTS: Record<string, number> = {
  title: 420,
  creator: 200,
  type: 140,
  space: 180,
  collection: 240,
  tags: 220,
  updated: 180,
};

/** A metadata field's value as table text. Most are strings; a page
 *  count may be a number, and anything structured is left out rather
 *  than shown as [object Object]. */
function fieldText(item: Item, field: string): string {
  const v = (item.data as Record<string, unknown>)[field];
  if (typeof v === "string") return v;
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  return "";
}

interface BulkResult {
  total: number;
  /** Ids whose request failed. */
  failed: string[];
  /** Why, each reason once. */
  reasons: string[];
}

/** One request per item, each succeeding or failing on its own. */
async function runForEach(
  ids: string[],
  run: (id: string) => Promise<unknown>,
): Promise<BulkResult> {
  const results = await Promise.allSettled(ids.map((id) => run(id)));
  const failed: string[] = [];
  const reasons = new Set<string>();
  results.forEach((r, i) => {
    if (r.status === "fulfilled") return;
    failed.push(ids[i]);
    reasons.add(errorText(r.reason));
  });
  return { total: ids.length, failed, reasons: [...reasons] };
}

/** Say how much failed and why. `#` in `what` is where the count goes. */
function alertFailures(what: string, { total, failed, reasons }: BulkResult) {
  window.alert(
    `Could not ${what.replace("#", `${failed.length} of ${total} items`)}:` +
      `\n\n${reasons.join("\n")}`,
  );
}

const RAIL_PREF_KEY = "shelf:rail-open";

function initialRailOpen(): boolean {
  if (typeof window === "undefined") return true;
  const stored = window.localStorage.getItem(RAIL_PREF_KEY);
  if (stored !== null) return stored === "true";
  // First visit: default open on tablet+, closed on phones so the
  // 224px rail doesn't eat the whole screen.
  return window.matchMedia("(min-width: 768px)").matches;
}

export default function LibraryPage() {
  const qc = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const nav = useNavigate();

  const [railOpen, setRailOpen] = useState<boolean>(initialRailOpen);
  useEffect(() => {
    window.localStorage.setItem(RAIL_PREF_KEY, String(railOpen));
  }, [railOpen]);

  // Sub-md viewports drive a different layout: the detail panel
  // takes over full-screen on row tap rather than living in a
  // side aside, since the aside is hidden under md.
  const [isMobile, setIsMobile] = useState<boolean>(() => {
    if (typeof window === "undefined") return false;
    return !window.matchMedia("(min-width: 768px)").matches;
  });
  useEffect(() => {
    const mq = window.matchMedia("(min-width: 768px)");
    const onChange = () => setIsMobile(!mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const view: View =
    searchParams.get("view") === "trash" ? "trash" : "library";
  const status: ItemStatus = view === "trash" ? "trashed" : "active";

  // ?collection=<id|"unfiled"> when set; null = "All Items".
  const collectionParam = searchParams.get("collection");

  const sortParam = searchParams.get("sort");
  const sort: ItemSort =
    sortParam === "title" ||
    sortParam === "type" ||
    sortParam === "created" ||
    sortParam === "updated"
      ? sortParam
      : "updated";
  const dirParam = searchParams.get("dir");
  const direction: SortDirection = dirParam === "asc" ? "asc" : "desc";

  function applySort(next: ItemSort) {
    if (next === sort) {
      const flipped: SortDirection = direction === "asc" ? "desc" : "asc";
      if (flipped === "desc" && next === "updated") {
        searchParams.delete("dir");
      } else {
        searchParams.set("dir", flipped);
      }
    } else {
      const def: SortDirection =
        next === "title" || next === "type" ? "asc" : "desc";
      if (next === "updated") searchParams.delete("sort");
      else searchParams.set("sort", next);
      if (def === "desc") searchParams.delete("dir");
      else searchParams.set("dir", "asc");
    }
    setSearchParams(searchParams);
  }

  const spaces = useQuery({
    queryKey: ["spaces"],
    queryFn: () => fetchMySpaces(),
  });
  const personal = useMemo<Space | null>(
    () => spaces.data?.find((s) => s.is_personal) ?? spaces.data?.[0] ?? null,
    [spaces.data],
  );

  // ?space=<slug> opens the library on a space other than the personal
  // one — how the landing page hands over a search it ran against a
  // single space, so "see all" shows the results the dropdown just did
  // rather than silently switching libraries. Only honoured while the
  // user hasn't picked a space in the switcher, which is a deliberate
  // action and outranks the URL that got them here. Ignored when it names
  // a space they can't work in, so a stale link degrades to their shelf.
  const spaceParam = searchParams.get("space");
  const requestedSpace = useMemo<Space | null>(
    () => spaces.data?.find((s) => s.slug === spaceParam) ?? null,
    [spaces.data, spaceParam],
  );

  const [activeSlug, setActiveSlug] = useState<string | null>(null);
  const slug = activeSlug ?? requestedSpace?.slug ?? personal?.slug ?? null;

  // A space shared read-only. Hiding the write controls is cosmetic —
  // the API returns 403 either way — but offering a button that always
  // fails is worse than not offering it.
  const activeSpace = useMemo(
    () => spaces.data?.find((s) => s.slug === slug) ?? null,
    [spaces.data, slug],
  );
  const writable = canEdit(activeSpace);

  const collections = useQuery({
    queryKey: ["collections", slug],
    queryFn: () => listCollections(slug!),
    enabled: !!slug,
  });

  // All tags for the active space. Used for: rendering tag-name
  // chips on items (from item.tag_ids), TagsInput typeahead options,
  // and filter-chip ↔ tag-id reconciliation. Cheap to keep
  // resident — tag rows are small and the count is bounded by user
  // habits, not document volume.
  const tagsQuery = useQuery({
    queryKey: ["tags", slug],
    queryFn: () => listTags(slug!),
    enabled: !!slug,
  });
  const tagsById = useMemo(() => {
    const map = new Map<string, Tag>();
    for (const t of tagsQuery.data ?? []) map.set(t.id, t);
    return map;
  }, [tagsQuery.data]);
  const tagNamesById = useCallback(
    (ids: string[]): string[] =>
      ids
        .map((id) => tagsById.get(id)?.name)
        .filter((n): n is string => typeof n === "string"),
    [tagsById],
  );

  const [searchInput, setSearchInput] = useState(searchParams.get("q") ?? "");
  const debouncedQuery = useDebounce(searchInput, 250);
  const filterTags = useMemo(
    () => searchParams.getAll("tag").filter((t) => t.trim().length > 0),
    [searchParams],
  );

  // Search scope: when no `scope=` is on the URL, the default built-ins
  // are active. Empty array means "narrowed past every scope" — which
  // the backend treats as a guaranteed no-match — so we surface that
  // explicitly instead of falling back to the default silently.
  const searchScope = useMemo<SearchScope[]>(() => {
    const raw = searchParams.getAll("scope");
    if (raw.length === 0) return [...ALL_SEARCH_SCOPES];
    return raw.filter(isSearchScope);
  }, [searchParams]);

  function setSearchScope(next: SearchScope[]) {
    searchParams.delete("scope");
    if (next.length > 0 && !isDefaultScope(next)) {
      for (const s of next) searchParams.append("scope", s);
    } else if (next.length === 0) {
      // Encode the user's deliberate "search nothing" as a single
      // sentinel scope=none entry so reload preserves it. The
      // useMemo above filters unknown values out → behaves like
      // "no scopes enabled", returning zero results.
      searchParams.append("scope", "none");
    }
    setSearchParams(searchParams);
  }

  useEffect(() => {
    const trimmed = debouncedQuery.trim();
    const current = searchParams.get("q") ?? "";
    if (trimmed === current) return;
    if (trimmed) searchParams.set("q", trimmed);
    else searchParams.delete("q");
    setSearchParams(searchParams, { replace: true });
  }, [debouncedQuery, searchParams, setSearchParams]);

  function setSelection(s: { view: View; collection: string | null }) {
    if (s.view === "trash") searchParams.set("view", "trash");
    else searchParams.delete("view");
    if (s.collection) searchParams.set("collection", s.collection);
    else searchParams.delete("collection");
    // Dropped in the same write as the view change rather than through
    // setSelectedId, which would follow up with a second, replacing
    // navigation and swallow this one's history entry.
    searchParams.delete("item");
    setSearchParams(searchParams);
    setCheckedIds(new Set());
  }

  const addTag = useCallback(
    (tag: string) => {
      const v = tag.trim().toLowerCase();
      if (!v) return;
      if (filterTags.includes(v)) return;
      searchParams.append("tag", v);
      setSearchParams(searchParams);
    },
    [filterTags, searchParams, setSearchParams],
  );

  const removeTag = useCallback(
    (tag: string) => {
      const remaining = filterTags.filter((t) => t !== tag);
      searchParams.delete("tag");
      for (const t of remaining) searchParams.append("tag", t);
      setSearchParams(searchParams);
    },
    [filterTags, searchParams, setSearchParams],
  );

  // Standards this space has pinned an edition of. Only used to decide
  // whether the "show all revisions" control is worth rendering — a
  // space with no pins has nothing hidden, so the toggle would be noise.
  const pins = useQuery({
    queryKey: ["pins", slug],
    queryFn: () => fetchPins(slug!),
    enabled: !!slug,
  });
  const pinnedCount = pins.data?.length ?? 0;

  // Whether to show every edition of a standard this space has pinned
  // one of. Off by default, matching the server: a project library
  // should answer "which edition do we build to", not list five. Lives
  // in the URL so the widened view survives a reload and can be linked.
  const showAllRevisions = searchParams.get("revisions") === "all";
  const toggleAllRevisions = useCallback(() => {
    if (showAllRevisions) searchParams.delete("revisions");
    else searchParams.set("revisions", "all");
    setSearchParams(searchParams);
  }, [showAllRevisions, searchParams, setSearchParams]);

  // Page size is the server's default; small enough that the first
  // chunk feels instant on mobile, large enough that scroll-to-load
  // doesn't fire constantly. The server caps at 200.
  const ITEMS_PAGE_SIZE = 100;
  const items = useInfiniteQuery({
    queryKey: [
      "items",
      slug,
      status,
      sort,
      direction,
      debouncedQuery.trim(),
      filterTags,
      collectionParam,
      searchScope,
      showAllRevisions,
    ],
    queryFn: ({ pageParam }) =>
      listItems(slug!, {
        limit: ITEMS_PAGE_SIZE,
        offset: pageParam,
        status,
        q: debouncedQuery,
        tags: filterTags,
        sort,
        direction,
        collection: collectionParam ?? undefined,
        scope: searchScope,
        revisions: showAllRevisions ? "all" : "pinned",
      }),
    initialPageParam: 0,
    getNextPageParam: (lastPage, allPages) => {
      const loaded = allPages.reduce((n, p) => n + p.items.length, 0);
      return loaded < lastPage.total ? loaded : undefined;
    },
    enabled: !!slug,
  });
  // Flat array view of the items loaded across every page so the
  // existing render + grouping code keeps working unchanged. ``total``
  // drives the header count and the "fetch more?" decision.
  const flatItems = useMemo(
    () => items.data?.pages.flatMap((p) => p.items) ?? [],
    [items.data],
  );
  const itemsTotal = items.data?.pages[0]?.total ?? null;

  // IntersectionObserver-driven infinite scroll: when the sentinel
  // below the table enters the viewport (or the scroll container's
  // viewport, since the observer uses the nearest scroll ancestor by
  // default) and we haven't already exhausted ``total``, kick off the
  // next page. ``hasNextPage`` + ``isFetchingNextPage`` from
  // useInfiniteQuery dedup overlapping triggers while a fetch is in
  // flight.
  const loadMoreRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const node = loadMoreRef.current;
    if (!node) return;
    if (!items.hasNextPage || items.isFetchingNextPage) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          items.fetchNextPage();
        }
      },
      // 600px lead so we kick off the next fetch before the user
      // actually reaches the bottom — feels seamless on a fast scroll.
      { rootMargin: "600px 0px" },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [items.hasNextPage, items.isFetchingNextPage, items.fetchNextPage, flatItems.length]);

  // What is filed under the open collection's subcollections, shown in
  // a collapsible section below its own documents. A separate query
  // rather than a widened filter: the two listings stay distinct, and
  // nothing is fetched at all for a folder with no children.
  const openCollection =
    collectionParam && collectionParam !== "unfiled" ? collectionParam : null;
  const hasSubcollections = useMemo(
    () =>
      !!openCollection &&
      (collections.data ?? []).some((c) => c.parent_id === openCollection),
    [collections.data, openCollection],
  );
  // Expanded by default when the folder holds little of its own — there
  // is room to show what is below it, and an empty folder that only
  // says "no items" while its subcollections hold the documents is the
  // case this whole section exists for. The override is what a click
  // sets, and it is dropped when the rail selection changes because the
  // previous folder's expansion says nothing about this one.
  const [autoExpandBelow] = usePref(PREF_SUBCOLLECTION_AUTO_EXPAND_BELOW);
  const [subOpenOverride, setSubOpenOverride] = useState<boolean | null>(null);
  useEffect(() => {
    setSubOpenOverride(null);
  }, [openCollection]);
  const subOpen =
    subOpenOverride ?? (itemsTotal ?? 0) < autoExpandBelow;

  const subItemsQuery = useQuery({
    queryKey: ["items", slug, "subcollections", openCollection, status],
    queryFn: () =>
      listItems(slug!, {
        limit: ITEMS_PAGE_SIZE,
        status,
        collection: openCollection!,
        collectionScope: "subcollections",
      }),
    enabled: !!slug && !!openCollection && hasSubcollections,
  });
  const subItems = subItemsQuery.data?.items ?? [];
  const subTotal = subItemsQuery.data?.total ?? 0;

  // Every item the page holds, wherever it is rendered. Id lookups go
  // through this so a row from the subcollection section resolves like
  // any other -- otherwise selecting one would re-fetch it by id and
  // the "selection vanished from the list" cleanup would clear it.
  const loadedItems = useMemo(
    () => [...flatItems, ...subItems],
    [flatItems, subItems],
  );
  // What "select all" and the bulk toolbar act on: the rows actually on
  // screen. A collapsed section is not on screen, so its items are not
  // swept into a bulk action nobody can see the scope of.
  const selectableItems = useMemo(
    () => (subOpen ? loadedItems : flatItems),
    [subOpen, loadedItems, flatItems],
  );

  // Compute which scope each item primarily matched in, so the
  // results can be grouped into "Title hits" / "Creator hits" / etc.
  // sections. Priority order matches user expectation: a hit in the
  // title outweighs a hit elsewhere. The `fulltext` bucket is the
  // fallback for items the server returned but whose match isn't on
  // any locally-readable field — i.e. the match is in PDF body text
  // we don't ship to the client.
  const groupedItems = useMemo(() => {
    const trimmed = debouncedQuery.trim().toLowerCase();
    if (!trimmed || flatItems.length === 0) {
      return null;
    }
    const enabled = new Set(searchScope);
    // A Map, since opted-in field scopes make the set of groups open.
    const groups = new Map<SearchScope, Item[]>();
    const add = (s: SearchScope, it: Item) => {
      const list = groups.get(s);
      if (list) list.push(it);
      else groups.set(s, [it]);
    };
    for (const it of flatItems) {
      const where = primaryScopeMatch(it, trimmed, enabled);
      if (where) add(where, it);
      else if (enabled.has("fulltext")) add("fulltext", it);
    }
    return groups;
  }, [flatItems, debouncedQuery, searchScope]);

  // Which item's detail panel is open. Kept in the URL, not component
  // state, so it survives a round trip through the reader: Back pops to
  // this entry with the panel and the filters intact. Same `?item=` the
  // landing page already deep-links to.
  const selectedId = searchParams.get("item");
  const setSelectedId = useCallback(
    (id: string | null) => {
      const next = new URLSearchParams(searchParams);
      if (id) next.set("item", id);
      else next.delete("item");
      // Replace, not push: clicking down a list of items shouldn't bury
      // the screen you arrived from under a dozen history entries.
      setSearchParams(next, { replace: true });
    },
    [searchParams, setSearchParams],
  );
  const [checkedIds, setCheckedIds] = useState<Set<string>>(new Set());

  // Width of the desktop detail pane. Null until someone drags it, so
  // the existing responsive width stays the default.
  const detailWidth = useResizableWidth("shelf.detailPanelWidth");
  // Column widths, dragged from the header and remembered per browser.
  const columns = useColumnWidths("shelf.libraryColumns", COLUMN_DEFAULTS);

  // Spaces including the ones this space inherits, purely to answer
  // "may I edit this item?" — the answer depends on the caller's role in
  // the space the item actually *lives* in, which for an inherited item
  // isn't the one being browsed. Kept as its own query rather than
  // widening ["spaces"], because that one feeds the space switcher and
  // an inherited space isn't somewhere you switch to.
  const spacesWithInherited = useQuery({
    queryKey: ["spaces", "with-inherited"],
    queryFn: () => fetchMySpaces({ includeInherited: true }),
  });

  // What the browsed space inherits. Only its length matters here: the
  // Space column earns its width when items can come from more than one
  // space, and is noise when they can't.
  const inherits = useQuery({
    queryKey: ["inherits", slug],
    queryFn: () => fetchInherited(slug!),
    enabled: !!slug,
  });
  const inheritsAny =
    (inherits.data?.length ?? 0) > 0 ||
    loadedItems.some((i) => i.is_inherited);

  // ── Columns ───────────────────────────────────────────────────────────
  //
  // The open collection's profile (or its nearest ancestor's, or its
  // space's) says which columns to show; the reader's own choice, kept
  // in this browser per profile, sits on top. See lib/libraryColumns.
  const profile = useMemo(
    () =>
      resolveProfile(
        openCollection,
        collections.data ?? [],
        spacesWithInherited.data ?? [],
        activeSpace,
      ),
    [openCollection, collections.data, spacesWithInherited.data, activeSpace],
  );
  const profileKey = sourceKey(profile.source);
  // Held in state only to re-render on change; localStorage is the
  // record. Keyed so switching profile re-reads rather than carrying
  // one folder's choice into another's.
  const [overrideState, setOverrideState] = useState<{
    key: string;
    columns: ColumnKey[] | null;
  } | null>(null);
  const override =
    overrideState?.key === profileKey
      ? overrideState.columns
      : readOverride(profile.source);
  const chosenColumns = override ?? profile.columns;
  const setOverride = useCallback(
    (columns: ColumnKey[] | null) => {
      writeOverride(profile.source, columns);
      setOverrideState({ key: sourceKey(profile.source), columns });
    },
    [profile.source],
  );

  const visibleColumns = useMemo<ColumnKey[]>(() => {
    // Space only earns its width when items can come from more than
    // one space.
    const cols = chosenColumns.filter((k) => k !== "space" || inheritsAny);
    // Title is how a row opens; a profile can't take it away.
    return cols.includes("title") ? cols : ["title", ...cols];
  }, [chosenColumns, inheritsAny]);
  // Checkbox and filler cells on either side of the sized columns.
  const colCount = visibleColumns.length + 2;

  // Item types on screen: their fields are offered first when picking
  // columns, so a Standards library leads with Designation, not DOI.
  const itemTypesOnScreen = useMemo(
    () => [...new Set(loadedItems.map((i) => i.item_type))],
    [loadedItems],
  );

  // Where "Save as default" can write: the profile in effect, the open
  // collection when it's a different one, and the space. Each only when
  // the caller edits the space that holds it.
  const saveTargets = useMemo(() => {
    const spaceById = new Map(
      (spacesWithInherited.data ?? []).map((s) => [s.id, s] as const),
    );
    const collById = new Map(
      (collections.data ?? []).map((c) => [c.id, c] as const),
    );
    const targets: { kind: "collection" | "space"; id: string; name: string }[] = [];
    const addCollection = (id: string | null) => {
      const c = id ? collById.get(id) : undefined;
      if (!c || !canEdit(spaceById.get(c.space_id))) return;
      if (!targets.some((t) => t.id === c.id)) {
        targets.push({ kind: "collection", id: c.id, name: c.name });
      }
    };
    addCollection(openCollection);
    if (profile.source.kind === "collection") addCollection(profile.source.id);
    if (activeSpace && canEdit(activeSpace)) {
      targets.push({ kind: "space", id: activeSpace.id, name: activeSpace.name });
    }
    return targets;
  }, [
    spacesWithInherited.data,
    collections.data,
    openCollection,
    profile.source,
    activeSpace,
  ]);

  const saveColumns = useMutation({
    mutationFn: async (target: { kind: "collection" | "space"; id: string }) => {
      if (target.kind === "collection") {
        await updateCollection(target.id, { columns: chosenColumns });
      } else {
        await updateSpaceProfile(slug!, { columns: chosenColumns });
      }
    },
    onSuccess: async () => {
      // The saved list is now the profile, so the personal copy has
      // nothing left to say. Cleared before the refetch lands, which may
      // resolve to a different profile (saving on the open collection
      // when its parent's was in effect).
      setOverride(null);
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["collections", slug] }),
        qc.invalidateQueries({ queryKey: ["spaces"] }),
      ]);
    },
    onError: (e: Error) => window.alert(`Could not save the columns: ${e.message}`),
  });

  const spaceNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const s of spacesWithInherited.data ?? []) map.set(s.id, s.name);
    return map;
  }, [spacesWithInherited.data]);

  // "Parent › Child" for every collection this space can see, its
  // inherited ones included, so an inherited item's folders resolve too.
  const collectionPathById = useMemo(() => {
    const byId = new Map<string, Collection>();
    for (const c of collections.data ?? []) byId.set(c.id, c);
    const paths = new Map<string, string>();
    const pathOf = (c: Collection, depth = 0): string => {
      const cached = paths.get(c.id);
      if (cached !== undefined) return cached;
      const parent = c.parent_id ? byId.get(c.parent_id) : undefined;
      // The depth cap only guards against a malformed cycle.
      const path =
        parent && depth < 32 ? `${pathOf(parent, depth + 1)} › ${c.name}` : c.name;
      paths.set(c.id, path);
      return path;
    };
    for (const c of byId.values()) pathOf(c);
    return paths;
  }, [collections.data]);
  const collectionPaths = useCallback(
    (item: Item): string[] =>
      item.collection_ids
        .map((id) => collectionPathById.get(id))
        .filter((p): p is string => !!p)
        .sort(),
    [collectionPathById],
  );

  /** One item's cell for any column but Title, whose cell carries the
   *  row's full-text toggle and is built where the row is. */
  function renderCell(key: ColumnKey, it: Item) {
    const muted = "truncate px-4 py-2 text-xs";
    const style = { color: "var(--color-text-muted)" };
    if (isFieldColumn(key)) {
      const text = fieldText(it, fieldOf(key));
      return (
        <td key={key} className={muted} style={style} title={text}>
          {text}
        </td>
      );
    }
    switch (key) {
      case "creator":
        return (
          <td key={key} className={muted} style={style} title={creatorSummary(it)}>
            {creatorSummary(it)}
          </td>
        );
      case "type":
        return (
          <td key={key} className={muted} style={style}>
            {itemTypeLabel(it.item_type)}
          </td>
        );
      case "space":
        return (
          <td
            key={key}
            className={muted}
            style={style}
            title={spaceNameById.get(it.space_id)}
          >
            {spaceNameById.get(it.space_id) ?? ""}
          </td>
        );
      case "collection":
        return (
          <td
            key={key}
            className={muted}
            style={style}
            title={collectionPaths(it).join("\n")}
          >
            {collectionPaths(it).join("; ")}
          </td>
        );
      case "tags":
        return (
          <td key={key} className="overflow-hidden px-4 py-2">
            <TagChips
              tags={tagNamesById(it.tag_ids)}
              max={3}
              size="xs"
              onClick={(t) => addTag(t)}
            />
          </td>
        );
      case "updated":
        return (
          <td key={key} className={muted} style={style}>
            {formatDate(
              view === "trash" ? it.deleted_at ?? it.updated_at : it.updated_at,
            )}
          </td>
        );
      default:
        return <td key={key} />;
    }
  }

  // ?item=<id> may name an item outside the current page of list results
  // — arriving from the landing-page search dropdown, or coming back
  // from the reader after the list has moved on. Fetch it directly so
  // the panel can open on it regardless.
  const deepLinkedItem = useQuery({
    queryKey: ["item", selectedId],
    queryFn: () => getItem(selectedId!),
    enabled:
      !!selectedId &&
      !!items.data &&
      !loadedItems.some((i) => i.id === selectedId),
  });

  const selected =
    loadedItems.find((i) => i.id === selectedId) ??
    (deepLinkedItem.data && deepLinkedItem.data.id === selectedId
      ? deepLinkedItem.data
      : null);

  // The space the selected item actually lives in, which for an
  // inherited item is not the one being browsed. Whether its metadata
  // and files can be changed follows from the caller's role *there* —
  // the same rule the API applies — so someone who owns the Standards
  // space edits its documents from anywhere they can see them, and a
  // subscriber who can only read gets a consistently read-only panel.
  const selectedItemSpace = useMemo(
    () =>
      selected
        ? (spacesWithInherited.data ?? []).find(
            (s) => s.id === selected.space_id,
          )
        : undefined,
    [selected, spacesWithInherited.data],
  );
  const canEditSelected = canEdit(selectedItemSpace);
  // Its tags and collections are that space's too. The same queries as
  // the browsed space's, so nothing extra is fetched when it is that one.
  const homeSlug = selectedItemSpace?.slug ?? slug;
  const homeCollections = useQuery({
    queryKey: ["collections", homeSlug],
    queryFn: () => listCollections(homeSlug!),
    enabled: !!homeSlug,
  });
  const homeTags = useQuery({
    queryKey: ["tags", homeSlug],
    queryFn: () => listTags(homeSlug!),
    enabled: !!homeSlug,
  });
  const selectedTagNames = useMemo(
    () => tagNames(selected?.tag_ids ?? [], homeTags.data),
    [selected?.tag_ids, homeTags.data],
  );

  // Track which items have their full-text hit list expanded. Cleared
  // whenever the search query changes so old expansions don't leak
  // into a new search context.
  const [expandedFulltextIds, setExpandedFulltextIds] = useState<Set<string>>(
    new Set(),
  );
  useEffect(() => {
    setExpandedFulltextIds(new Set());
  }, [debouncedQuery]);
  const toggleFulltextExpanded = useCallback((id: string) => {
    setExpandedFulltextIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  // The table body, as data. Hoisted out of the JSX because arrow-key
  // navigation has to walk the rows in the order they're painted, and
  // two constructions of that order would drift apart.
  const ownEntries = useMemo(
    () =>
      groupedItems
        ? scopeRankOrder(searchScope)
            .filter((s) => (groupedItems.get(s)?.length ?? 0) > 0)
            .flatMap((s) => [
              {
                kind: "header" as const,
                scope: s,
                count: groupedItems.get(s)!.length,
              },
              ...groupedItems.get(s)!.flatMap((it) => {
                const row = {
                  kind: "row" as const,
                  item: it,
                  scope: s,
                  rowKey: it.id,
                };
                // Only the fulltext bucket gets the expansion. Other
                // groups already display their match in-band (title /
                // creators / etc.).
                if (s === "fulltext" && expandedFulltextIds.has(it.id)) {
                  return [row, { kind: "hits" as const, itemId: it.id }];
                }
                return [row];
              }),
            ])
        : flatItems.map((it) => ({
            kind: "row" as const,
            item: it,
            scope: null,
            rowKey: it.id,
          })),
    [groupedItems, flatItems, expandedFulltextIds, searchScope],
  );

  // The subcollection tree, as the rail draws it. Built in lib so the
  // pruning rules are testable without a rendered page.
  const subGroups = useMemo(
    () =>
      openCollection
        ? buildSubcollectionGroups(
            openCollection,
            collections.data ?? [],
            subItems,
          )
        : [],
    [collections.data, subItems, openCollection],
  );

  // The section, appended below the folder's own rows. Its rows are
  // ordinary rows, so selection, ctrl+click and the arrow keys reach
  // them without knowing they came from somewhere else.
  const listEntries = useMemo(() => {
    if (!hasSubcollections || subTotal === 0) return ownEntries;
    return [
      ...ownEntries,
      { kind: "subheader" as const, count: subTotal, loaded: subItems.length },
      ...(subOpen
        ? subGroups.flatMap((g) => [
            {
              kind: "subgroup" as const,
              collection: g.collection,
              path: g.path,
              count: g.items.length,
            },
            ...g.items.map((it) => ({
              kind: "row" as const,
              item: it,
              scope: null,
              // The same document can sit under two subcollections, so
              // the item id alone is not unique within this listing.
              rowKey: `${g.collection.id}:${it.id}`,
            })),
          ])
        : []),
    ];
  }, [
    ownEntries,
    hasSubcollections,
    subTotal,
    subItems.length,
    subGroups,
    subOpen,
  ]);

  /** Just the item rows, in painted order — what the arrow keys walk. */
  const navigableItems = useMemo(
    () =>
      listEntries.flatMap((e) => (e.kind === "row" ? [e.item] : [])),
    [listEntries],
  );

  useEffect(() => {
    if (!items.data) return;
    const present = new Set(loadedItems.map((i) => i.id));
    // Don't clear selectedId for deep-linked items that fell back to
    // the direct getItem fetch — they're legitimately not in the
    // current list page but still expected to remain selected.
    if (
      selectedId &&
      !present.has(selectedId) &&
      deepLinkedItem.data?.id !== selectedId &&
      !deepLinkedItem.isFetching
    ) {
      setSelectedId(null);
    }
    setCheckedIds((prev) => {
      const next = new Set([...prev].filter((id) => present.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [items.data, selectedId, deepLinkedItem.data, deepLinkedItem.isFetching]);

  const [formOpen, setFormOpen] = useState(false);

  // What the form was opened on; null for a new item.
  const [editing, setEditing] = useState<EditTarget | null>(null);
  // The item a failed "New item" did create before a later step failed.
  // Saving again continues with it instead of creating a second one.
  const createdItem = useRef<{ item: Item; base: ItemFields } | null>(null);

  const save = useMutation({
    mutationFn: ({
      target,
      form,
    }: {
      target: EditTarget | null;
      form: ItemFormSubmission;
    }) =>
      saveItem({
        slug: target?.slug ?? slug!,
        item: target?.item ?? createdItem.current?.item ?? null,
        base: target?.base ?? createdItem.current?.base,
        form,
        // A later step can still fail; what was sent is saved by then.
        onWritten: (item, base) => {
          if (target) setEditing((now) => now && { ...now, base });
          else createdItem.current = { item, base };
        },
      }),
    onError: (e, { target }) => {
      const created = createdItem.current;
      if (target) {
        setEditing((now) => now && { ...now, base: baseAfter(e, now.base) });
      } else if (created) created.base = baseAfter(e, created.base);
    },
    onSuccess: ({ item, createdTags }, { target }) => {
      if (createdTags.length > 0) {
        // Push the new tag rows into the cache so the next render
        // resolves their names without an extra round-trip.
        qc.setQueryData<Tag[]>(["tags", target?.slug ?? slug], (prev) => [
          ...(prev ?? []),
          ...createdTags,
        ]);
      }
      setFormOpen(false);
      if (!target) setSelectedId(item.id);
    },
    // After a failure too: part of it may have been written.
    onSettled: (_data, _error, { target }) => {
      qc.invalidateQueries({ queryKey: ["items"] });
      qc.invalidateQueries({ queryKey: ["tags", target?.slug ?? slug] });
      if (target) qc.invalidateQueries({ queryKey: ["item", target.item.id] });
    },
  });

  function openForm(target: EditTarget | null) {
    createdItem.current = null;
    save.reset();
    setEditing(target);
    setFormOpen(true);
  }
  function onEditSelected() {
    if (selected && homeSlug) {
      openForm(editTarget(selected, homeSlug, homeTags.data));
    }
  }

  // Switching space drops the filters that are scoped to the space being
  // left. A collection id means nothing in another space, and leaving it
  // in the URL filters the new space's listing by a folder it does not
  // have -- an empty library that looks like the items are missing. The
  // selected item id goes for the same reason.
  const switchSpace = useCallback(
    (nextSlug: string) => {
      setActiveSlug(nextSlug);
      setCheckedIds(new Set());
      // One write, rather than setSelectedId() plus a second navigation.
      const next = new URLSearchParams(searchParams);
      next.delete("collection");
      next.delete("item");
      setSearchParams(next, { replace: true });
    },
    [searchParams, setSearchParams],
  );

  // Documents dragged from the table onto a folder in the rail, or
  // picked for one with the bulk "Add to collection" action. Additive:
  // it files them there, it does not move them out of the others. Every
  // one is sent, also those this page lists there already: its list may
  // be out of date, and adding twice does nothing.
  const fileIntoCollection = useMutation({
    mutationFn: ({
      collectionId,
      itemIds,
    }: {
      collectionId: string;
      itemIds: string[];
    }) => runForEach(itemIds, (id) => addItemToCollection(id, collectionId)),
    onSuccess: (result) => {
      qc.invalidateQueries({ queryKey: ["items", slug] });
      qc.invalidateQueries({ queryKey: ["collections", slug] });
      const { failed } = result;
      if (failed.length === 0) return;
      // A dragged row needn't be part of the selection; then that stays.
      setCheckedIds((prev) =>
        failed.every((id) => prev.has(id)) ? new Set(failed) : prev,
      );
      alertFailures("add # to the collection", result);
    },
  });

  /** Ids this drag carries: the whole checked set when the dragged row
   *  is part of it, otherwise just the row. Dragging an unchecked row
   *  while a selection exists should move that row, not the selection. */
  function dragPayload(itemId: string): string[] {
    return checkedIds.has(itemId) ? [...checkedIds] : [itemId];
  }

  // Ctrl/Cmd-click a row, or Enter on it, to open the PDF directly.
  // Selecting before navigating is what makes Back work: the selection
  // is in the URL, so the history pop restores the panel. An item with
  // no PDF just stays selected.
  const openInReader = useCallback(
    async (item: Item) => {
      setSelectedId(item.id);
      try {
        const atts = await listAttachments(item.id);
        const pdf = atts.find(opensInReader);
        if (pdf) nav(`/reader/${encodeURIComponent(pdf.id)}`);
      } catch {
        // Nothing to add — they're on the detail panel either way.
      }
    },
    [nav, setSelectedId],
  );

  // Up/Down move the selection, Enter opens the selected PDF. Bound to
  // the window because rows have no tabindex and never hold focus; the
  // guards below keep it from stealing keys that belong to a field or a
  // focused control.
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.altKey || e.ctrlKey || e.metaKey) return;
      // An open item form owns the keyboard — Enter there submits.
      if (formOpen) return;
      const el = e.target as HTMLElement | null;
      if (
        el instanceof HTMLInputElement ||
        el instanceof HTMLTextAreaElement ||
        el instanceof HTMLSelectElement ||
        el?.isContentEditable
      ) {
        return;
      }
      // Enter on a focused button or link is that control's own Enter,
      // not ours. Arrows over one are still fair game, since a button
      // does nothing with them.
      const onControl =
        el instanceof HTMLButtonElement || el instanceof HTMLAnchorElement;

      if (e.key === "Enter") {
        if (onControl) return;
        const item = navigableItems.find((i) => i.id === selectedId);
        if (!item) return;
        e.preventDefault();
        openInReader(item);
        return;
      }

      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      if (navigableItems.length === 0) return;
      e.preventDefault();
      const at = navigableItems.findIndex((i) => i.id === selectedId);
      let next: number;
      if (at === -1) {
        // Nothing selected yet — enter the list from the end the key
        // points at, rather than always from the top.
        next = e.key === "ArrowDown" ? 0 : navigableItems.length - 1;
      } else {
        // Clamped, not wrapped: running off the bottom of a long list
        // and landing back at the top loses your place silently.
        next = Math.min(
          Math.max(at + (e.key === "ArrowDown" ? 1 : -1), 0),
          navigableItems.length - 1,
        );
      }
      setSelectedId(navigableItems[next].id);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [navigableItems, selectedId, setSelectedId, openInReader, formOpen]);

  // Keep the selected row on screen. "nearest" so a row already in view
  // isn't yanked to centre on every keypress.
  const listRef = useRef<HTMLTableSectionElement>(null);
  useEffect(() => {
    if (!selectedId) return;
    listRef.current
      ?.querySelector(`[data-item-row="${CSS.escape(selectedId)}"]`)
      ?.scrollIntoView({ block: "nearest" });
  }, [selectedId]);

  // One-tap upload: mint a bare "document" item titled from the
  // filename, then attach the file. PDFs, or anything the worker renders
  // to one (Word, PowerPoint, spreadsheets, images). No metadata form in between — the
  // profile can be filled in afterwards from the detail panel. Accepts a
  // whole selection; each file becomes its own document.
  const pdfInput = useRef<HTMLInputElement>(null);
  // Which file of how many is in flight, for the button's label. Null
  // between batches; `useMutation`'s own isPending says nothing about
  // where in the batch we are.
  const [pdfProgress, setPdfProgress] = useState<{
    done: number;
    total: number;
  } | null>(null);

  /** Where the page's own uploads go: the collection in view, mirroring
   *  what "New item" does. "Unfiled" isn't one. */
  const openCollectionId =
    collectionParam && collectionParam !== "unfiled" ? collectionParam : null;
  const filesHeld = useFileDrag();
  const [filesOverList, setFilesOverList] = useState(false);
  // An inherited collection belongs to another space, which refuses it.
  const listTakesFiles =
    !!slug &&
    writable &&
    view === "library" &&
    !collections.data?.find((c) => c.id === openCollectionId)?.is_inherited;
  const openCollectionName = collections.data?.find(
    (c) => c.id === openCollectionId,
  )?.name;

  /** Create one document item from one file, rolling the item back if the
   *  upload half fails. */
  async function uploadOnePdf(file: File, collectionId: string | null) {
    const title = file.name.replace(UPLOAD_EXTENSION, "") || file.name;
    const item = await createItem(slug!, {
      item_type: "document",
      data: { title },
    });
    // The item is created before the rest, so a failure would otherwise
    // leave an empty document behind. Roll it back, then
    // rethrow so the caller can report it. Not when the file did arrive
    // and only its confirmation failed: the document isn't empty then.
    try {
      if (collectionId) await addItemToCollection(item.id, collectionId);
      await uploadAttachment(item.id, file);
    } catch (e) {
      if (e instanceof UploadUnconfirmedError) throw e;
      try {
        await deleteItem(item.id);
      } catch {
        // best-effort — the orphan sweep is the backstop
      }
      throw e;
    }
    return item;
  }

  const uploadPdf = useMutation({
    // One batch at a time: files dropped during an upload wait for it.
    scope: { id: "upload-documents" },
    mutationFn: async ({
      files,
      collectionId,
      refused = [],
    }: {
      files: File[];
      collectionId: string | null;
      /** Lines on files that aren't uploaded, for the report at the end. */
      refused?: string[];
    }) => {
      const created: Item[] = [];
      const failed: string[] = [...refused];
      setPdfProgress({ done: 0, total: files.length });
      // Sequential: each file is three round trips plus a PUT to object
      // storage, and a parallel burst mainly makes "which one failed"
      // harder to answer.
      for (const [i, file] of files.entries()) {
        try {
          created.push(await uploadOnePdf(file, collectionId));
        } catch (e) {
          // One bad file shouldn't strand the rest of the batch — the
          // others have nothing to do with it. Collect and carry on.
          failed.push(`${file.name}: ${(e as Error).message}`);
        }
        setPdfProgress({ done: i + 1, total: files.length });
      }
      return { created, failed };
    },
    onSettled: () => setPdfProgress(null),
    onSuccess: ({ created, failed }) => {
      qc.invalidateQueries({ queryKey: ["items", slug] });
      qc.invalidateQueries({ queryKey: ["collections", slug] });
      // Open the last one that landed — for a single file that's the
      // familiar "upload then look at it".
      const last = created.at(-1);
      if (last) setSelectedId(last.id);
      if (failed.length > 0) {
        window.alert(
          `${failed.length} of ${created.length + failed.length} uploads ` +
            `failed:\n\n` +
            failed.join("\n"),
        );
      }
    },
    onError: (e: Error) => window.alert(`Upload failed: ${e.message}`),
  });

  function onPickPdf(e: ChangeEvent<HTMLInputElement>) {
    const files = Array.from(e.target.files ?? []);
    // Cleared before the upload starts so picking the same file again
    // still fires a change event.
    e.target.value = "";
    if (files.length > 0) {
      uploadPdf.mutate({ files, collectionId: openCollectionId });
    }
  }

  /** Upload files dropped on a folder, or (null) outside any. Unlike the
   *  file picker, a drop can hold anything, folders included. */
  function onDropFiles(collectionId: string | null, dropped: File[]) {
    if (dropped.length === 0) return;
    const files = dropped.filter((f) => UPLOAD_EXTENSION.test(f.name));
    const refused = dropped
      .filter((f) => !files.includes(f))
      .map((f) => `${f.name}: not a type of file Shelf takes`);
    uploadPdf.mutate({ files, collectionId, refused });
  }

  // Bulk-download the PDFs of every checked document as a single ZIP.
  // Asks which optional parts to include first.
  const [askDownload, setAskDownload] = useState(false);
  const downloadPdfs = useMutation({
    mutationFn: (options: ArchiveOptions) =>
      downloadItemPdfsZip(slug!, [...checkedIds], options),
    onSuccess: ({ files }) => {
      if (files === 0) {
        window.alert("Nothing to download — no PDFs in the selection.");
      }
    },
    onError: (e: Error) => window.alert(`Download failed: ${e.message}`),
  });

  const trashOne = useMutation({
    mutationFn: (id: string) => deleteItem(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["items", slug] }),
    onError: (e) => window.alert(`Could not move to trash: ${errorText(e)}`),
  });

  const restoreOne = useMutation({
    mutationFn: (id: string) => restoreItem(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["items", slug] }),
    onError: (e) => window.alert(`Could not restore: ${errorText(e)}`),
  });

  const permanentOne = useMutation({
    mutationFn: (id: string) => permanentDeleteItem(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["items", slug] }),
    onError: (e) => window.alert(`Could not delete permanently: ${errorText(e)}`),
  });

  /** Refresh, leave what failed selected so it can be tried again, and
   *  say how much that was. */
  function onBulkDone(what: string, result: BulkResult) {
    qc.invalidateQueries({ queryKey: ["items", slug] });
    setCheckedIds(new Set(result.failed));
    if (result.failed.length > 0) alertFailures(what, result);
  }
  const bulkTrash = useMutation({
    mutationFn: (ids: string[]) => runForEach(ids, deleteItem),
    onSuccess: (r) => onBulkDone("move # to trash", r),
  });
  const bulkRestore = useMutation({
    mutationFn: (ids: string[]) => runForEach(ids, restoreItem),
    onSuccess: (r) => onBulkDone("restore #", r),
  });
  const bulkPermanent = useMutation({
    mutationFn: (ids: string[]) => runForEach(ids, permanentDeleteItem),
    onSuccess: (r) => onBulkDone("permanently delete #", r),
  });

  function onDeleteSelected() {
    if (!selected) return;
    if (
      view === "library" &&
      !window.confirm(`Move "${itemTitle(selected)}" to trash?`)
    ) {
      return;
    }
    trashOne.mutate(selected.id);
  }

  function onRestoreSelected() {
    if (!selected) return;
    restoreOne.mutate(selected.id);
  }

  function onPermanentSelected() {
    if (!selected) return;
    if (
      !window.confirm(
        `Permanently delete "${itemTitle(selected)}"? This cannot be undone.`,
      )
    ) {
      return;
    }
    permanentOne.mutate(selected.id);
  }

  function toggleChecked(id: string) {
    setCheckedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function toggleAll() {
    // Only toggles across rows currently loaded — selecting "all"
    // when there are 5000 unloaded items would otherwise mean a
    // confusing "checked but not yet visible" state.
    if (selectableItems.length === 0) return;
    if (checkedIds.size === selectableItems.length) {
      setCheckedIds(new Set());
    } else {
      setCheckedIds(new Set(selectableItems.map((i) => i.id)));
    }
  }

  function bulkTrashChecked() {
    const ids = [...checkedIds];
    if (ids.length === 0) return;
    if (!window.confirm(`Move ${ids.length} item${ids.length === 1 ? "" : "s"} to trash?`)) {
      return;
    }
    bulkTrash.mutate(ids);
  }
  function bulkRestoreChecked() {
    const ids = [...checkedIds];
    if (ids.length === 0) return;
    bulkRestore.mutate(ids);
  }
  function bulkPermanentChecked() {
    const ids = [...checkedIds];
    if (ids.length === 0) return;
    if (
      !window.confirm(
        `Permanently delete ${ids.length} item${ids.length === 1 ? "" : "s"}? This cannot be undone.`,
      )
    ) {
      return;
    }
    bulkPermanent.mutate(ids);
  }

  const filtersActive =
    !!debouncedQuery.trim() ||
    filterTags.length > 0 ||
    !!collectionParam;
  const allChecked =
    selectableItems.length > 0 &&
    checkedIds.size === selectableItems.length;
  const someChecked = checkedIds.size > 0 && !allChecked;
  const bulkBusy =
    bulkTrash.isPending || bulkRestore.isPending || bulkPermanent.isPending;

  // Heading text reflects the rail selection so users know what slice
  // they're looking at.
  const headerLabel = useMemo(() => {
    if (view === "trash") return "Trash";
    if (collectionParam === "unfiled") return "Unfiled";
    if (collectionParam) {
      const c = collections.data?.find((c) => c.id === collectionParam);
      return c?.name ?? "Collection";
    }
    // The space being browsed, which is only the personal one until the
    // switcher says otherwise.
    return activeSpace?.name ?? personal?.name ?? "Library";
  }, [view, collectionParam, collections.data, activeSpace, personal]);

  // Description strip below the title: the open collection's own, or at
  // the library root, the space's. Deliberately not inherited — it says
  // what one place is for.
  const headerDescription = useMemo<string | null>(() => {
    if (view === "trash" || collectionParam === "unfiled") return null;
    if (!collectionParam) return activeSpace?.description?.trim() || null;
    const c = collections.data?.find((c) => c.id === collectionParam);
    return c?.description?.trim() || null;
  }, [view, collectionParam, collections.data, activeSpace]);

  // Ancestor chain — root → … → direct parent. Drives the
  // "↑ A / B / C" breadcrumb above the current collection title.
  // Empty when at the library root or viewing a top-level collection.
  const ancestorChain = useMemo<Collection[]>(() => {
    if (view === "trash" || !collectionParam || collectionParam === "unfiled") {
      return [];
    }
    const byId = new Map(
      (collections.data ?? []).map((c) => [c.id, c] as const),
    );
    const chain: Collection[] = [];
    let cursor = byId.get(collectionParam)?.parent_id ?? null;
    const seen = new Set<string>();
    while (cursor && !seen.has(cursor)) {
      seen.add(cursor);
      const node = byId.get(cursor);
      if (!node) break;
      chain.unshift(node);
      cursor = node.parent_id;
    }
    return chain;
  }, [view, collectionParam, collections.data]);

  // Last child of the shell in both layouts below, so turning a tablet
  // with the form open doesn't mount it anew.
  const itemForm = (
    <ItemForm
      open={formOpen}
      itemId={editing?.item.id}
      title={editing ? "Edit Item" : "New Item"}
      slug={editing?.slug ?? slug}
      initial={editing?.initial}
      loading={save.isPending}
      error={save.error && saveErrorText(save.error)}
      onSubmit={(form) => save.mutate({ target: editing, form })}
      onClose={() => setFormOpen(false)}
    />
  );

  // On mobile, when a row is tapped the detail takes over the whole
  // viewport. The desktop aside (hidden md:block) is the desktop
  // path; this branch is the mobile path.
  if (isMobile && selected) {
    return (
      <AppShell>
        <div className="flex h-full flex-col">
          <div
            className="flex items-center gap-2 border-b px-3 py-2"
            style={{ borderColor: "var(--color-border)" }}
          >
            <button
              onClick={() => setSelectedId(null)}
              className="flex items-center gap-1 rounded px-2 py-1 text-xs hover:opacity-80"
              style={{ color: "var(--color-text-muted)" }}
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              Back
            </button>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto">
            <ItemDetail
              item={selected}
              collections={homeCollections.data ?? []}
              tagNames={selectedTagNames}
              spaceSlug={slug}
              spaceIsOwned={activeSpace?.is_owner ?? false}
              canWrite={canEditSelected}
              homeSpaceName={selectedItemSpace?.name ?? null}
              onEdit={onEditSelected}
              onDelete={onDeleteSelected}
              onRestore={view === "trash" ? onRestoreSelected : undefined}
              onPermanentDelete={
                view === "trash" ? onPermanentSelected : undefined
              }
              onTagClick={addTag}
              onCollectionClick={(id) =>
                setSelection({ view: "library", collection: id })
              }
              onSelectItem={setSelectedId}
            />
          </div>
        </div>

        {itemForm}
      </AppShell>
    );
  }

  return (
    <AppShell>
      <div className="flex h-full">
        {railOpen && (
          <CollectionRail
            slug={slug}
            itemTypes={itemTypesOnScreen}
            selection={{ view, collection: collectionParam }}
            onSelect={(s) => {
              setSelection(s);
              // On phones the rail steals the whole screen; auto-
              // close after picking so the user lands on the table.
              if (
                window.matchMedia &&
                !window.matchMedia("(min-width: 768px)").matches
              ) {
                setRailOpen(false);
              }
            }}
            onDropItems={(collectionId, itemIds) =>
              fileIntoCollection.mutate({ collectionId, itemIds })
            }
            filesHeld={filesHeld}
            onDropFiles={slug && writable ? onDropFiles : undefined}
          />
        )}

        <div className="flex min-w-0 flex-1 flex-col">
          <div
            className="flex flex-wrap items-center gap-3 border-b px-4 py-2"
            style={{ borderColor: "var(--color-border)" }}
          >
            <button
              onClick={() => setRailOpen((v) => !v)}
              aria-label={railOpen ? "Hide collections" : "Show collections"}
              title={railOpen ? "Hide collections" : "Show collections"}
              className="rounded p-1 hover:opacity-70"
              style={{ color: "var(--color-text-muted)" }}
            >
              {railOpen ? (
                <PanelLeftClose className="h-4 w-4" />
              ) : (
                <PanelLeftOpen className="h-4 w-4" />
              )}
            </button>
            <div className="min-w-0">
              {ancestorChain.length > 0 && (
                <div
                  className="flex max-w-full items-center gap-1 text-xs"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  <ArrowUp className="h-3 w-3 shrink-0" />
                  {ancestorChain.map((a, i) => (
                    <span key={a.id} className="flex min-w-0 items-center gap-1">
                      {i > 0 && <span className="shrink-0 opacity-60">/</span>}
                      <button
                        onClick={() =>
                          setSelection({
                            view: "library",
                            collection: a.id,
                          })
                        }
                        className="truncate rounded hover:opacity-80"
                        title={`Go to ${a.name}`}
                      >
                        {a.name}
                      </button>
                    </span>
                  ))}
                </div>
              )}
              <h1 className="text-base font-semibold">{headerLabel}</h1>
              {headerDescription && (
                <p
                  className="truncate text-xs italic"
                  style={{ color: "var(--color-text-muted)" }}
                  title={headerDescription}
                >
                  {headerDescription}
                </p>
              )}
              <p
                className="text-xs"
                style={{ color: "var(--color-text-muted)" }}
              >
                {itemsTotal ?? 0} item
                {itemsTotal === 1 ? "" : "s"}
                {filtersActive ? " · filtered" : ""}
                {spaces.data && spaces.data.length > 1
                  ? ` · ${spaces.data.length} spaces`
                  : ""}
              </p>
            </div>

            <div
              className="flex min-w-[220px] flex-1 items-center gap-2 rounded border px-2"
              style={{
                backgroundColor: "var(--color-surface)",
                borderColor: "var(--color-border)",
              }}
            >
              <Search
                className="h-4 w-4"
                style={{ color: "var(--color-text-muted)" }}
              />
              <input
                type="search"
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
                placeholder={view === "trash" ? "Search trash…" : "Search…"}
                className="flex-1 bg-transparent py-1 text-sm outline-none"
                style={{ color: "var(--color-text)" }}
              />
              {searchInput && (
                <button
                  onClick={() => setSearchInput("")}
                  aria-label="Clear search"
                  className="rounded p-0.5 hover:opacity-70"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              )}
              <SearchScopePopover
                scope={searchScope}
                onChange={setSearchScope}
                preferTypes={itemTypesOnScreen}
              />
            </div>

            <div className="flex items-center gap-2">
              {spaces.data && spaces.data.length > 1 && (
                <select
                  value={slug ?? ""}
                  onChange={(e) => switchSpace(e.target.value)}
                  className="rounded border px-2 py-1 text-sm"
                  style={{
                    backgroundColor: "var(--color-surface)",
                    borderColor: "var(--color-border)",
                    color: "var(--color-text)",
                  }}
                >
                  {spaces.data.map((s) => (
                    <option key={s.id} value={s.slug}>
                      {s.name}
                    </option>
                  ))}
                </select>
              )}
              <ColumnPicker
                table={BUILTIN_COLUMNS.filter(
                  (k) => k !== "space" || inheritsAny,
                ).map((k) => ({
                  key: k,
                  label:
                    k === "updated" && view === "trash"
                      ? "Trashed"
                      : columnLabel(k),
                  checked: visibleColumns.includes(k),
                  locked: k === "title",
                  hint:
                    k === "space"
                      ? "Where an inherited item lives"
                      : k === "collection"
                        ? "Full folder path; can be long"
                        : undefined,
                }))}
                fields={fieldColumns(itemTypesOnScreen).map((k) => ({
                  key: k,
                  label: columnLabel(k),
                  checked: visibleColumns.includes(k),
                  hint: fieldColumnHint(k),
                }))}
                onToggle={(key) =>
                  setOverride(
                    toggleColumn(
                      chosenColumns,
                      key as ColumnKey,
                      profile.columns,
                    ),
                  )
                }
                sourceLabel={sourceName(profile.source)}
                customised={override !== null}
                onReset={() => setOverride(null)}
                saveTargets={saveTargets.map((t) => ({
                  key: `${t.kind}:${t.id}`,
                  label: `Save as default for ${t.name}`,
                  onSave: () => saveColumns.mutate(t),
                }))}
                saving={saveColumns.isPending}
              />
              {view === "library" && (
                <>
                  {checkedIds.size > 0 && (
                    <button
                      disabled={!slug || downloadPdfs.isPending}
                      onClick={() => setAskDownload(true)}
                      className="flex items-center gap-1 rounded border px-3 py-1.5 text-sm font-medium disabled:opacity-50"
                      style={{
                        borderColor: "var(--color-border)",
                        color: "var(--color-text)",
                      }}
                      title={`Download the PDFs of ${checkedIds.size} selected document${
                        checkedIds.size === 1 ? "" : "s"
                      } as a ZIP`}
                    >
                      {downloadPdfs.isPending ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      ) : (
                        <Download className="h-4 w-4" />
                      )}
                      <span className="hidden sm:inline">
                        {downloadPdfs.isPending ? "Zipping…" : "Download PDFs"}
                      </span>
                      <span>({checkedIds.size})</span>
                    </button>
                  )}
                  {askDownload && (
                    <ArchiveDownloadDialog
                      title={`Download ${checkedIds.size} document${
                        checkedIds.size === 1 ? "" : "s"
                      }`}
                      onCancel={() => setAskDownload(false)}
                      onConfirm={(options) => {
                        setAskDownload(false);
                        downloadPdfs.mutate(options);
                      }}
                    />
                  )}
                  <button
                    disabled={!slug || !writable || uploadPdf.isPending}
                    onClick={() => pdfInput.current?.click()}
                    className="flex items-center gap-1 rounded border px-3 py-1.5 text-sm font-medium disabled:opacity-50"
                    style={{
                      borderColor: "var(--color-border)",
                      color: "var(--color-text)",
                    }}
                    title={
                      "Upload one or more files, one new document each — " +
                      "PDFs, or Word, PowerPoint, spreadsheets and images, " +
                      "which are converted to PDF"
                    }
                  >
                    {uploadPdf.isPending ? (
                      <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                      <Upload className="h-4 w-4" />
                    )}
                    <span className="hidden sm:inline">
                      {uploadPdf.isPending
                        ? pdfProgress && pdfProgress.total > 1
                          ? // done counts finished files; the one in
                            // flight is the next, clamped so the last
                            // doesn't read "4/3".
                            `Uploading ${Math.min(
                              pdfProgress.done + 1,
                              pdfProgress.total,
                            )}/${pdfProgress.total}…`
                          : "Uploading…"
                        : "Upload"}
                    </span>
                  </button>
                  <input
                    ref={pdfInput}
                    type="file"
                    multiple
                    accept={UPLOAD_ACCEPT}
                    onChange={onPickPdf}
                    className="hidden"
                  />
                  <button
                    disabled={!slug || !writable}
                    onClick={() => openForm(null)}
                    title={
                      writable
                        ? undefined
                        : "You have read-only access to this space"
                    }
                    className="flex items-center gap-1 rounded px-3 py-1.5 text-sm font-medium text-white disabled:opacity-50"
                    style={{ backgroundColor: "var(--color-accent)" }}
                  >
                    <Plus className="h-4 w-4" />
                    <span className="hidden sm:inline">New item</span>
                  </button>
                </>
              )}
            </div>
          </div>

          {activeSpace && !writable && (
            <div
              className="border-b px-4 py-1.5 text-xs"
              style={{
                borderColor: "var(--color-border)",
                color: "var(--color-text-muted)",
              }}
            >
              Shared with you as a viewer — you can read and export this
              space, but not change it.
            </div>
          )}

          {pinnedCount > 0 && (
            <div
              className="flex flex-wrap items-center gap-2 border-b px-4 py-1.5 text-xs"
              style={{
                borderColor: "var(--color-border)",
                color: "var(--color-text-muted)",
              }}
            >
              <span>
                {showAllRevisions
                  ? `Showing every edition of ${pinnedCount} pinned standard${pinnedCount === 1 ? "" : "s"}.`
                  : `${pinnedCount} standard${pinnedCount === 1 ? "" : "s"} pinned to one edition; the others are hidden.`}
              </span>
              <button
                onClick={toggleAllRevisions}
                className="rounded border px-2 py-0.5 text-xs hover:opacity-80"
                style={{ borderColor: "var(--color-border)" }}
              >
                {showAllRevisions
                  ? "Show pinned only"
                  : "Show all revisions"}
              </button>
            </div>
          )}

          {filterTags.length > 0 && (
            <div
              className="flex flex-wrap items-center gap-2 border-b px-4 py-2 text-xs"
              style={{ borderColor: "var(--color-border)" }}
            >
              <span style={{ color: "var(--color-text-muted)" }}>
                Filtering by:
              </span>
              {filterTags.map((t) => (
                <span
                  key={t}
                  className="inline-flex items-center gap-1 rounded-full px-2 py-0.5"
                  style={{
                    backgroundColor:
                      "color-mix(in srgb, var(--color-accent) 15%, transparent)",
                    color: "var(--color-accent)",
                  }}
                >
                  {t}
                  <button
                    onClick={() => removeTag(t)}
                    aria-label={`Remove ${t} filter`}
                    className="rounded-full hover:opacity-70"
                  >
                    <X className="h-3 w-3" />
                  </button>
                </span>
              ))}
            </div>
          )}

          {checkedIds.size > 0 && (
            <div
              className="flex flex-wrap items-center gap-3 border-b px-4 py-2"
              style={{
                borderColor: "var(--color-border)",
                backgroundColor:
                  "color-mix(in srgb, var(--color-accent) 8%, transparent)",
              }}
            >
              <span className="text-xs">{checkedIds.size} selected</span>
              {view === "library" ? (
                <>
                  <BulkAddToCollection
                    count={checkedIds.size}
                    collections={collections.data ?? []}
                    busy={fileIntoCollection.isPending}
                    onPick={(collectionId) =>
                      fileIntoCollection.mutate({
                        collectionId,
                        itemIds: [...checkedIds],
                      })
                    }
                  />
                  <BulkCopyToSpace
                    items={loadedItems.filter((i) => checkedIds.has(i.id))}
                    slug={slug}
                  />
                  <button
                    onClick={bulkTrashChecked}
                    disabled={bulkBusy}
                    className="flex items-center gap-1 rounded px-2 py-1 text-xs hover:bg-red-500/10 disabled:opacity-50"
                    style={{ color: "var(--color-text)" }}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    Move to trash
                  </button>
                </>
              ) : (
                <>
                  <button
                    onClick={bulkRestoreChecked}
                    disabled={bulkBusy}
                    className="flex items-center gap-1 rounded px-2 py-1 text-xs hover:opacity-70 disabled:opacity-50"
                    style={{ color: "var(--color-accent)" }}
                  >
                    <RotateCcw className="h-3.5 w-3.5" />
                    Restore
                  </button>
                  <button
                    onClick={bulkPermanentChecked}
                    disabled={bulkBusy}
                    className="flex items-center gap-1 rounded px-2 py-1 text-xs text-red-500 hover:bg-red-500/10 disabled:opacity-50"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                    Delete permanently
                  </button>
                </>
              )}
              <button
                onClick={() => setCheckedIds(new Set())}
                className="ml-auto text-xs hover:opacity-70"
                style={{ color: "var(--color-text-muted)" }}
              >
                Clear
              </button>
            </div>
          )}

          <div className="flex min-h-0 flex-1">
            <div
              data-testid="document-list"
              className="relative flex min-w-0 flex-1"
              onDragOver={(e) => {
                if (!listTakesFiles || !carriesFiles(e)) return;
                e.preventDefault();
                e.dataTransfer.dropEffect = "copy";
                setFilesOverList(true);
              }}
              onDragLeave={() => setFilesOverList(false)}
              onDrop={(e) => {
                setFilesOverList(false);
                if (!listTakesFiles || !carriesFiles(e)) return;
                e.preventDefault();
                onDropFiles(openCollectionId, Array.from(e.dataTransfer.files));
              }}
            >
            {filesHeld && listTakesFiles && (
              // Lets the pointer through, so the drop reaches the list.
              <div
                className="pointer-events-none absolute inset-1 z-20 flex items-center justify-center rounded border-2 border-dashed"
                style={{
                  borderColor: "var(--color-accent)",
                  backgroundColor: `color-mix(in srgb, var(--color-accent) ${
                    filesOverList ? 18 : 5
                  }%, transparent)`,
                }}
              >
                <span
                  className="rounded border px-3 py-1.5 text-sm font-medium"
                  style={{
                    borderColor: "var(--color-accent)",
                    backgroundColor: "var(--color-surface)",
                    color: "var(--color-text)",
                  }}
                >
                  {openCollectionName
                    ? `Drop to upload to ${openCollectionName}`
                    : "Drop to upload without a collection"}
                </span>
              </div>
            )}
            <div
              className="min-w-0 flex-1 overflow-auto"
              style={{ backgroundColor: "var(--color-surface)" }}
            >
              {items.isLoading && (
                <p
                  className="p-6 text-sm"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  Loading items…
                </p>
              )}
              {items.error && (
                <p className="p-6 text-sm text-red-600">
                  {(items.error as Error).message}
                </p>
              )}
              {/* subTotal, not just itemsTotal: a folder can hold nothing
                  itself and still have documents below it, and telling
                  someone "no items match" above a section listing them
                  is worse than saying nothing. */}
              {!items.isLoading && itemsTotal === 0 && subTotal === 0 && (
                <p
                  className="p-6 text-sm"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  {filtersActive
                    ? "No items match the current filters."
                    : view === "trash"
                    ? "Trash is empty."
                    : "No items yet — click \"New item\" to add one."}
                </p>
              )}
              {listEntries.length > 0 && (
                <table
                  className="w-full table-fixed text-sm"
                  style={{ minWidth: columns.total(visibleColumns) + 32 }}
                >
                  <thead
                    className="sticky top-0 border-b text-left text-xs uppercase tracking-wider"
                    style={{
                      backgroundColor: "var(--color-surface)",
                      color: "var(--color-text-muted)",
                      borderColor: "var(--color-border)",
                    }}
                  >
                    <tr>
                      <th className="w-8 px-2 py-2">
                        <input
                          type="checkbox"
                          checked={allChecked}
                          ref={(el) => {
                            if (el) el.indeterminate = someChecked;
                          }}
                          onChange={toggleAll}
                          aria-label="Select all"
                          className="cursor-pointer"
                        />
                      </th>
                      {visibleColumns.map((key) => {
                        // Sortable where the server can order by it.
                        // Metadata fields can't be yet.
                        const sortable: ItemSort | null =
                          key === "title" || key === "type" || key === "updated"
                            ? key
                            : null;
                        const label =
                          key === "updated"
                            ? view === "trash"
                              ? "Trashed"
                              : "Updated"
                            : columnLabel(key);
                        return sortable ? (
                          <SortHeader
                            key={key}
                            label={label}
                            column={sortable}
                            activeSort={sort}
                            direction={direction}
                            onClick={applySort}
                            columnKey={key}
                            columns={columns}
                          />
                        ) : (
                          <th
                            key={key}
                            className="relative overflow-hidden px-4 py-2"
                            style={{ width: columns.width(key) }}
                          >
                            <span className="block truncate" title={label}>
                              {label}
                            </span>
                            <ColumnResizer columnKey={key} columns={columns} />
                          </th>
                        );
                      })}
                      {/* Swallows whatever the sized columns do not
                          use. Without it a fixed layout shares the
                          surplus out proportionally and every column
                          shifts when one is dragged. */}
                      <th aria-hidden="true" />
                    </tr>
                  </thead>
                  <tbody ref={listRef}>
                    {listEntries.map((entry) => {
                      if (entry.kind === "subheader") {
                        return (
                          <tr key="subcollections">
                            <td colSpan={colCount} className="px-0 py-0">
                              <button
                                type="button"
                                onClick={() => setSubOpenOverride(!subOpen)}
                                aria-expanded={subOpen}
                                className="flex w-full items-center gap-1.5 border-t px-3 py-2 text-left text-xs uppercase tracking-widest hover:opacity-80"
                                style={{
                                  borderColor: "var(--color-border)",
                                  color: "var(--color-text-muted)",
                                }}
                              >
                                {subOpen ? (
                                  <ChevronDown className="h-3.5 w-3.5" />
                                ) : (
                                  <ChevronRight className="h-3.5 w-3.5" />
                                )}
                                In subcollections ({entry.count})
                                {entry.loaded < entry.count && subOpen && (
                                  <span className="normal-case tracking-normal">
                                    — showing the first {entry.loaded}; open
                                    the subcollection to see the rest
                                  </span>
                                )}
                              </button>
                            </td>
                          </tr>
                        );
                      }
                      if (entry.kind === "subgroup") {
                        return (
                          <tr key={`group-${entry.collection.id}`}>
                            <td
                              colSpan={colCount}
                              className="px-3 py-1.5 pl-7 text-xs"
                              style={{ color: "var(--color-text-muted)" }}
                            >
                              <span className="inline-flex items-center gap-1.5">
                                <FolderClosed className="h-3.5 w-3.5 shrink-0" />
                                {/* The whole path on one line, so a
                                    nested folder says where it lives
                                    without spending a row per level. */}
                                {entry.path.join(" › ")} ({entry.count})
                              </span>
                            </td>
                          </tr>
                        );
                      }
                      if (entry.kind === "header") {
                        return (
                          <tr
                            key={`header-${entry.scope}`}
                            className="border-b"
                            style={{
                              borderColor: "var(--color-border)",
                              backgroundColor:
                                "color-mix(in srgb, var(--color-text-muted) 6%, transparent)",
                            }}
                          >
                            <td
                              colSpan={colCount}
                              className="px-4 py-1.5 text-xs uppercase tracking-wider"
                              style={{ color: "var(--color-text-muted)" }}
                            >
                              {scopeLabel(entry.scope)} ·{" "}
                              {entry.count}
                            </td>
                          </tr>
                        );
                      }
                      if (entry.kind === "hits") {
                        return (
                          <FulltextHitsRow
                            key={`hits-${entry.itemId}`}
                            itemId={entry.itemId}
                            query={debouncedQuery}
                            colSpan={colCount}
                            onOpen={setSelectedId}
                          />
                        );
                      }
                      const it = entry.item;
                      const isSelected = it.id === selectedId;
                      const isChecked = checkedIds.has(it.id);
                      const isFulltextRow = entry.scope === "fulltext";
                      const isExpanded = expandedFulltextIds.has(it.id);
                      return (
                        <tr
                          key={entry.rowKey ?? it.id}
                          data-item-row={it.id}
                          draggable
                          onDragStart={(e) => {
                            e.dataTransfer.setData(
                              ITEM_DRAG_TYPE,
                              JSON.stringify(dragPayload(it.id)),
                            );
                            // Copy, not move: filing into a folder adds
                            // a membership, it takes nothing away.
                            e.dataTransfer.effectAllowed = "copy";
                          }}
                          onClick={(e) => {
                            if (e.ctrlKey || e.metaKey) openInReader(it);
                            else setSelectedId(it.id);
                          }}
                          className="cursor-pointer border-b last:border-b-0 hover:opacity-90"
                          style={{
                            borderColor: "var(--color-border)",
                            backgroundColor: isSelected
                              ? "color-mix(in srgb, var(--color-accent) 12%, transparent)"
                              : undefined,
                          }}
                        >
                          <td
                            className="w-8 px-2 py-2"
                            onClick={(e) => e.stopPropagation()}
                          >
                            <input
                              type="checkbox"
                              checked={isChecked}
                              onChange={() => toggleChecked(it.id)}
                              aria-label="Select item"
                              className="cursor-pointer"
                            />
                          </td>
                          {visibleColumns.map((key) =>
                            key !== "title" ? (
                              renderCell(key, it)
                            ) : (
                          <td key="title" className="overflow-hidden px-4 py-2">
                            <div className="flex min-w-0 items-center gap-1.5">
                              {isFulltextRow ? (
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    toggleFulltextExpanded(it.id);
                                  }}
                                  aria-label={
                                    isExpanded
                                      ? "Hide PDF hits"
                                      : "Show PDF hits"
                                  }
                                  aria-expanded={isExpanded}
                                  className="shrink-0 rounded p-0.5 hover:opacity-70"
                                  style={{
                                    color: "var(--color-text-muted)",
                                  }}
                                >
                                  {isExpanded ? (
                                    <ChevronDown className="h-3.5 w-3.5" />
                                  ) : (
                                    <ChevronRight className="h-3.5 w-3.5" />
                                  )}
                                </button>
                              ) : (
                                // Fixed-width spacer so titles in
                                // non-fulltext groups still align with
                                // their fulltext-group siblings.
                                //
                                // `shrink-0` is what makes it hold that
                                // width. Without it the spacer is just
                                // another flex item, so a title too long
                                // for the column shrinks it — by a share
                                // of the overflow, which means every row
                                // gives up a different amount and the
                                // column of titles starts at a different
                                // x on each line.
                                <span className="inline-block w-[18px] shrink-0" />
                              )}
                              <span
                                className="min-w-0 truncate"
                                title={itemTitle(it)}
                              >
                                {itemTitle(it)}
                              </span>
                            </div>
                          </td>
                            ),
                          )}
                          <td aria-hidden="true" />
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
              {/* Infinite-scroll sentinel. Rendered whenever there's
                  still data to fetch; observed via IntersectionObserver
                  to trigger fetchNextPage. The visible footer line is
                  optional polish — useful on slow links where it's
                  obvious work is happening. */}
              {items.hasNextPage && (
                <div
                  ref={loadMoreRef}
                  className="px-6 py-4 text-center text-xs"
                  style={{ color: "var(--color-text-muted)" }}
                >
                  {items.isFetchingNextPage ? "Loading more…" : ""}
                </div>
              )}
            </div>
            </div>

            {/* Drag handle for the detail pane. Sits in the flex row
                rather than inside the pane so it doesn't scroll away
                with the content, and is a `separator` so keyboard users
                get it too. */}
            <div
              role="separator"
              aria-orientation="vertical"
              aria-label="Resize the detail panel"
              tabIndex={0}
              onPointerDown={detailWidth.onPointerDown}
              onKeyDown={detailWidth.onKeyDown}
              onDoubleClick={detailWidth.reset}
              title="Drag to resize · double-click to reset"
              className="hidden w-1 shrink-0 cursor-col-resize md:block"
              style={{
                backgroundColor: detailWidth.dragging
                  ? "var(--color-accent)"
                  : "var(--color-border)",
              }}
            />

            <aside
              ref={detailWidth.paneRef}
              className="hidden w-[360px] shrink-0 border-l md:block lg:w-[420px]"
              style={{
                borderColor: "var(--color-border)",
                backgroundColor: "var(--color-surface)",
                // Unset until dragged, so the responsive default stands.
                ...(detailWidth.width !== null
                  ? { width: detailWidth.width }
                  : {}),
              }}
            >
              <ItemDetail
                item={selected}
                collections={homeCollections.data ?? []}
                tagNames={selectedTagNames}
                spaceSlug={slug}
                spaceIsOwned={activeSpace?.is_owner ?? false}
                canWrite={canEditSelected}
                homeSpaceName={selectedItemSpace?.name ?? null}
                onEdit={onEditSelected}
                onDelete={onDeleteSelected}
                onRestore={view === "trash" ? onRestoreSelected : undefined}
                onPermanentDelete={
                  view === "trash" ? onPermanentSelected : undefined
                }
                onTagClick={addTag}
                onCollectionClick={(id) =>
                  setSelection({ view: "library", collection: id })
                }
                onSelectItem={setSelectedId}
              />
            </aside>
          </div>
        </div>
      </div>

      {itemForm}
    </AppShell>
  );
}
