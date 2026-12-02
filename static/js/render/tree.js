// Folder list / file tree rendering.
//
// Keyed reconciliation: renders update existing <li> elements in place
// instead of tearing the list down and rebuilding it. The hover/active
// pseudo-states stay attached to live nodes, mid-click mousedown→mouseup
// pairs land on the same target, and the UI feels OS-native under heavy
// indexing.
//
// Cache keys:
//   "root:<folder_id>"            — top-level folder row
//   "dir:<folder_id>:<rel_dir>"   — subdirectory row inside an expanded folder
//   "file:<file_id>"              — leaf file row
//   "empty"                       — the "No folders yet" placeholder
//
// Rows are created via build*Row(); their mutable bits (text, status
// classes, selected state, chevron rotation, switch checked-ness) are
// reapplied via update*Row() on every render. Event handlers attach
// once at create time and read fresh state from module-level stores +
// dataset attributes — never closed-over render-time props.

import { api } from "../api.js";
import { reconcileChildren, setIfChanged } from "../dom/reconcile.js";
import { buildSwitch } from "../dom/switch.js";
import {
    iconForDirKind,
    iconForFile,
    iconForFolder,
    iconForSource,
    lockBadgeIcon,
    sourceNeedsLockBadge,
} from "./icons.js";

// Helper — set the <img> src in place if and only if it changed.
// Bypasses iconForX → string → src loops, and stops the browser from
// re-decoding the SVG on every reconcile pass.
function setIconSrc(img, src) {
    if (img.getAttribute("src") !== src) img.setAttribute("src", src);
}

// Show / hide a small lock badge layered over the source glyph.
// Used for the "github_private" data source — the octocat plus a
// padlock corner is the visual cue most users already know from
// GitHub itself. The badge is a separate <img> appended on first
// activation; subsequent updates only toggle its hidden state.
function _applyLockBadge(glyphSpan, on) {
    let badge = glyphSpan.querySelector(".source-lock");
    if (on) {
        if (!badge) {
            badge = document.createElement("img");
            badge.className = "source-lock";
            badge.alt = "";
            badge.src = lockBadgeIcon();
            glyphSpan.append(badge);
        }
        badge.hidden = false;
    } else if (badge) {
        badge.hidden = true;
    }
}
import {
    getLocation,
    getSelectedArtifact,
    getSelectedFileId,
    getSelectedFolderId,
    getSelectedRelDir,
    isExpanded,
    isFileExpanded,
    isMultiSelected,
    leaveMissingLocation,
    openLocation,
    rangeMulti,
    removeGhostDir,
    selectArtifact,
    selectNode,
    toggleExpanded,
    toggleFileExpanded,
    toggleMulti,
} from "../flows/selection.js";
import { scheduleFullRender } from "./render-loop.js";
import {
    buildTree,
    summariseSubtree,
    userStateLabel,
} from "../flows/tree-model.js";
import { activeFolders, connStatus, files, folders, me, syncSources } from "../store.js";
import { openShareModal } from "../modals/share.js";
import { confirmRemoval } from "../modals/confirm-remove.js";

const $ = (sel) => document.querySelector(sel);

let _folderFilter = "";

export function setFolderFilter(q) { _folderFilter = q; }

// ----- Root ordering --------------------------------------------------------
// User-picked, persisted per browser. Falls back to name A–Z (the old
// implicit by-id order read as random). id is the tiebreak so equal keys
// keep a stable order across renders.
const _SORT_KEY = "voitta.folder-sort";
const _SORTS = {
    "name-asc": (a, b) =>
        a.display_name.localeCompare(b.display_name, undefined, { sensitivity: "base" }) || a.id - b.id,
    "name-desc": (a, b) =>
        b.display_name.localeCompare(a.display_name, undefined, { sensitivity: "base" }) || b.id - a.id,
    "created-desc": (a, b) => (b.created_at || 0) - (a.created_at || 0) || b.id - a.id,
    "created-asc": (a, b) => (a.created_at || 0) - (b.created_at || 0) || a.id - b.id,
};
let _folderSort = "name-asc";
try {
    const saved = localStorage.getItem(_SORT_KEY);
    if (saved && _SORTS[saved]) _folderSort = saved;
} catch { /* private mode / blocked storage — keep the default */ }

export function getFolderSort() { return _folderSort; }

export function setFolderSort(v) {
    if (!_SORTS[v]) return;
    _folderSort = v;
    try { localStorage.setItem(_SORT_KEY, v); } catch { /* best-effort */ }
}

// The search box filters what the list shows. Inside an open folder the
// current level's entries are matched by name (renderFolderContents). At
// the top level it matches folder names AND paths inside them (subfolders
// and file names ride on rel_path): a folder whose own name misses but
// whose contents hit is shown with its subtree pruned to the matches.
export function renderFoldersFiltered() {
    const q = _folderFilter.trim().toLowerCase();
    const inFolder = getLocation().folderId !== null;
    if (!q || inFolder) {
        renderFolders(folders.get());
        return;
    }
    const allFiles = files.get();
    const matched = new Set();
    for (const f of folders.get()) {
        if (f.display_name.toLowerCase().includes(q)) matched.add(f.id);
    }
    for (const file of allFiles) {
        if (matched.has(file.folder_id) || file.state === "deleted") continue;
        if (file.rel_path.toLowerCase().includes(q)) matched.add(file.folder_id);
    }
    renderFolders(folders.get().filter((f) => matched.has(f.id)));
}

const rowCache = new Map();

// File types whose page renders are exposed as artifact children.
// Types whose expand view can surface artifacts. xlsx/xlsm carry embedded
// pictures (harvested from xl/media at parse time), so they're expandable like
// docx. .xls (legacy BIFF) is text-only — never any images — so it's left out
// rather than always showing "No previews".
const _EXPANDABLE_EXTS = new Set([".pdf", ".pptx", ".ppt", ".docx", ".doc", ".odp", ".odt", ".xlsx", ".xlsm"]);

// A file is expandable only if its expand view would actually show something.
// PDFs always do (per-page layout + renders). Other office types are
// expandable only when they have at least one extracted image — so a docx /
// xlsx with no pictures simply shows no chevron, instead of expanding to an
// empty "No previews". ``image_count`` rides along on the file payload.
function _isExpandable(file) {
    const lower = (file.rel_path || "").toLowerCase();
    const dot = lower.lastIndexOf(".");
    if (dot < 0 || !_EXPANDABLE_EXTS.has(lower.slice(dot))) return false;
    if (_isPdf(lower)) return true;
    return (file.image_count || 0) > 0;
}

function _isPdf(relPath) {
    return relPath.toLowerCase().endsWith(".pdf");
}

// Lazy artifact caches: fileId → undefined (unfetched) | "loading" | item[]
const _imageCache = new Map();
const _layoutCache = new Map();

// Drop a file's cached artifacts so the next render refetches them. Called
// from ws.js when a file reaches "indexed" (its images/layout just changed —
// an expanded row would otherwise keep showing the pre-index fetch, e.g.
// "No previews", until a full page reload) and on file.deleted (free memory).
export function invalidateFileArtifacts(fileId) {
    _imageCache.delete(fileId);
    _layoutCache.delete(fileId);
}

function _loadArtifacts(fileId, relPath) {
    if (!_imageCache.has(fileId)) {
        _imageCache.set(fileId, "loading");
        api.fileImages(fileId)
            // Re-render on both paths so the row never sticks on "…": success
            // shows the real count (or removes it when empty), error clears it.
            .then((imgs) => { _imageCache.set(fileId, imgs); renderFoldersFiltered(); })
            .catch(() => { _imageCache.set(fileId, []); renderFoldersFiltered(); });
    }
    if (!_layoutCache.has(fileId)) {
        // Page layout (page_layout.json) is emitted only by the PDF parser, so
        // for every other expandable type (pptx/docx/doc/odp/odt) the fetch is
        // guaranteed empty — skip it instead of flashing an always-empty
        // "Layout …" row that then vanishes.
        if (_isPdf(relPath)) {
            _layoutCache.set(fileId, "loading");
            api.fileLayout(fileId)
                .then((blocks) => { _layoutCache.set(fileId, blocks); renderFoldersFiltered(); })
                .catch(() => { _layoutCache.set(fileId, []); renderFoldersFiltered(); });
        } else {
            _layoutCache.set(fileId, []);
        }
    }
}

// ---------------------------------------------------------------------------
// Row builders (created once per identity, kept across renders)
// ---------------------------------------------------------------------------

function buildFolderRoot(folderId) {
    const li = document.createElement("li");
    li.className = "tree-row folder-root";
    li.dataset.folderId = String(folderId);
    li.dataset.relDir = "";

    const nameCell = document.createElement("span");
    nameCell.className = "name-cell";
    const chevron = document.createElement("span");
    chevron.className = "chevron";
    chevron.textContent = "▸";
    chevron.addEventListener("click", onChevronClick);
    const label = document.createElement("span");
    label.className = "label";
    const glyph = document.createElement("span");
    glyph.className = "glyph";
    const img = document.createElement("img");
    img.className = "icon-img";
    img.alt = "";
    // Initial src — overwritten on first updateTreeRow once the
    // sync_source_kind is known.
    img.src = iconForSource("regular");
    glyph.append(img);
    const text = document.createElement("span");
    label.append(glyph, text);
    nameCell.append(chevron, label);

    const fileCount = document.createElement("span");
    fileCount.className = "num";
    const indexedCount = document.createElement("span");
    indexedCount.className = "num";
    const tag = document.createElement("span");
    tag.className = "status-tag";
    const slot1 = document.createElement("span");
    const slot2 = document.createElement("span");

    // Super-admin "view as owner" chip — lives in the SHARE column (slot2)
    // on a shared (someone-else's) folder, where an owned folder's share
    // pill would otherwise sit. Swapped into slot2 by updateRootSwitches
    // once the folder is known.
    const impBtn = _buildImpersonateBtn(() => onImpersonateOwner(li));

    li.append(nameCell, fileCount, indexedCount, tag, slot1, slot2);
    li.addEventListener("click", onRowClick);

    li._refs = { nameCell, chevron, label, glyph, img, text, fileCount, indexedCount, tag, slot1, slot2, impBtn };
    li._activeSwitch = null;
    li._sharePill = null;
    li._slot2Mode = null;
    li._isRoot = true;
    li._sourceKind = null;
    return li;
}

function _buildDeleteBtn(onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tree-delete-btn";
    btn.title = "Delete";
    btn.textContent = "×";
    btn.addEventListener("click", (e) => { e.stopPropagation(); onClick(); });
    return btn;
}

function _buildImpersonateBtn(onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tree-impersonate-btn";
    btn.title = "View as this folder's owner to re-sync it";
    btn.textContent = "⇄ owner";
    btn.hidden = true;
    btn.addEventListener("click", (e) => { e.stopPropagation(); onClick(); });
    return btn;
}

function buildDirRow(folderId, relDir) {
    const li = document.createElement("li");
    li.className = "tree-row dir";
    li.dataset.folderId = String(folderId);
    li.dataset.relDir = relDir;

    const nameCell = document.createElement("span");
    nameCell.className = "name-cell";
    const chevron = document.createElement("span");
    chevron.className = "chevron";
    chevron.textContent = "▸";
    chevron.addEventListener("click", onChevronClick);
    const label = document.createElement("span");
    label.className = "label";
    const glyph = document.createElement("span");
    glyph.className = "glyph";
    const img = document.createElement("img");
    img.className = "icon-img";
    img.alt = "";
    img.src = iconForFolder();
    glyph.append(img);
    const text = document.createElement("span");
    label.append(glyph, text);
    nameCell.append(chevron, label);

    const fileCount = document.createElement("span");
    fileCount.className = "num";
    const indexedCount = document.createElement("span");
    indexedCount.className = "num";
    const tag = document.createElement("span");
    tag.className = "status-tag";

    const spacer1 = document.createElement("span");
    spacer1.style.visibility = "hidden";
    const spacer2 = document.createElement("span");
    spacer2.style.visibility = "hidden";
    const delBtn = _buildDeleteBtn(() => onDeleteDir(li));
    delBtn.hidden = true;

    // spacer1 + spacer2 keep the 6-column grid aligned with root rows.
    // delBtn is position:absolute so it doesn't add a 7th grid column.
    li.append(nameCell, fileCount, indexedCount, tag, spacer1, spacer2, delBtn);
    li.addEventListener("click", onRowClick);

    li._refs = { nameCell, chevron, glyph, img, text, fileCount, indexedCount, tag, delBtn };
    li._isRoot = false;
    li._dirKind = null;
    li._canDelete = false;
    return li;
}

function buildFileRow(fileId) {
    const li = document.createElement("li");
    li.className = "tree-row file";
    li.dataset.fileId = String(fileId);

    const nameCell = document.createElement("span");
    nameCell.className = "name-cell";
    const chevron = document.createElement("span");
    chevron.className = "chevron leaf";
    chevron.textContent = "·";
    chevron.addEventListener("click", onChevronClick);
    const label = document.createElement("span");
    label.className = "label";
    const glyph = document.createElement("span");
    glyph.className = "glyph";
    const img = document.createElement("img");
    img.className = "icon-img";
    img.alt = "";
    glyph.append(img);
    const text = document.createElement("span");
    label.append(glyph, text);
    nameCell.append(chevron, label);

    const blank1 = document.createElement("span");
    const blank2 = document.createElement("span");
    const tag = document.createElement("span");
    tag.className = "status-tag";
    const delBtn = _buildDeleteBtn(() => onDeleteFile(li));
    delBtn.hidden = true;

    li.append(nameCell, blank1, blank2, tag, delBtn);
    li.addEventListener("click", onRowClick);

    li._refs = { nameCell, chevron, label, glyph, img, text, tag, delBtn };
    li._fileExtKey = null;
    li._canDelete = false;
    return li;
}

// One summary row per artifact type (images / layout) — clicking opens
// the detail view in the preview pane rather than flooding the tree.
function buildArtifactSummaryRow(fileId, type) {
    const li = document.createElement("li");
    li.className = `tree-row artifact artifact-${type}`;
    li.dataset.fileId = String(fileId);
    li.dataset.artifactType = type;

    const nameCell = document.createElement("span");
    nameCell.className = "name-cell";
    const chevron = document.createElement("span");
    chevron.className = "chevron leaf";
    chevron.textContent = "·";
    const label = document.createElement("span");
    label.className = "label artifact-label";
    const icon = document.createElement("span");
    icon.className = "artifact-summary-icon";
    icon.textContent = type === "images" ? "📷" : "⊞";
    const text = document.createElement("span");
    text.className = "artifact-summary-text";
    label.append(icon, text);
    nameCell.append(chevron, label);
    li.append(nameCell);
    li.addEventListener("click", onArtifactClick);
    li._refs = { nameCell, icon, text };
    return li;
}

// Click handlers read fresh data from the DOM/stores so closures captured
// at create time never go stale across renders.
function onChevronClick(e) {
    e.stopPropagation();
    const li = e.currentTarget.closest(".tree-row");
    if (!li) return;
    if (e.currentTarget.classList.contains("leaf")) return;
    if (li.dataset.fileId) {
        toggleFileExpanded(Number(li.dataset.fileId));
    } else {
        const folderId = Number(li.dataset.folderId);
        const relDir = li.dataset.relDir || "";
        toggleExpanded(folderId, relDir);
    }
    renderFoldersFiltered();
}

function onArtifactClick(e) {
    const li = e.currentTarget;
    const fileId = Number(li.dataset.fileId);
    const type = li.dataset.artifactType;
    const folderId = Number(li.dataset.folderId);
    const relDir = li.dataset.relDir || "";
    selectArtifact(folderId, relDir, fileId, type);
}

// The item a tree row stands for, or null for a folder root / artifact row.
function rowItem(li) {
    const folderId = Number(li.dataset.folderId);
    if (li.dataset.fileId) {
        const f = files.get().find((x) => x.id === Number(li.dataset.fileId));
        return f ? { folderId, path: f.rel_path, isDir: false } : null;
    }
    if (li._isRoot || !li.dataset.relDir) return null;
    return { folderId, path: li.dataset.relDir, isDir: true };
}

// The current single selection as an item (seed for a Cmd/Ctrl-click).
function currentItem() {
    const folderId = getSelectedFolderId();
    if (folderId === null) return null;
    const fid = getSelectedFileId();
    if (fid !== null) {
        const f = files.get().find((x) => x.id === fid);
        return f ? { folderId, path: f.rel_path, isDir: false } : null;
    }
    const rel = getSelectedRelDir();
    return rel ? { folderId, path: rel, isDir: true } : null;
}

function onRowClick(e) {
    const li = e.currentTarget;
    // Cmd/Ctrl-click toggles a row in the multi-selection; Shift-click
    // selects the range from the last clicked row. Folder roots can't be
    // part of it (the actions work inside one folder).
    if (e.metaKey || e.ctrlKey || e.shiftKey) {
        const item = rowItem(li);
        if (item) {
            e.preventDefault();
            if (e.shiftKey) {
                const ordered = [...li.parentElement.querySelectorAll(".tree-row.file, .tree-row.dir")]
                    .filter((row) => Number(row.dataset.folderId) === item.folderId)
                    .map(rowItem)
                    .filter(Boolean);
                rangeMulti(item, ordered);
            } else {
                toggleMulti(item, currentItem());
            }
            return;
        }
    }
    if (li.dataset.fileId) {
        const fileId = Number(li.dataset.fileId);
        // Link-only files (native Google Docs that weren't indexed — they have
        // no local content to preview) open their source URL in a new tab
        // instead of selecting an empty preview pane.
        const f = files.get().find((x) => x.id === fileId);
        if (f && f.source_url && f.state !== "indexed") {
            window.open(f.source_url, "_blank", "noopener");
            return;
        }
        selectNode(Number(li.dataset.folderId), li.dataset.relDir || "", fileId);
    } else {
        openLocation(Number(li.dataset.folderId), li.dataset.relDir || "");
    }
}

// ---------------------------------------------------------------------------
// Row updaters (mutate in place across renders)
// ---------------------------------------------------------------------------

function updateTreeRow(li, { folder, displayName, depth, isOpen, hasChildren, isSelected, summary, sharedReadonly, dirKind, canDelete }) {
    const r = li._refs;
    const kindClass = dirKind ? ` dir-kind-${dirKind}` : "";
    const baseClass = (li._isRoot ? "tree-row folder-root" : "tree-row dir") + kindClass;
    const isMulti = !li._isRoot && !!li.dataset.relDir
        && isMultiSelected(folder.id, li.dataset.relDir, true);
    const cls =
        baseClass +
        (isSelected ? " selected" : "") +
        (isMulti ? " multi-selected" : "") +
        (sharedReadonly ? " shared-readonly" : "");
    setIfChanged(li, "className", cls);

    const pad = depth > 0 ? `${depth * 14}px` : "";
    if (r.nameCell.style.paddingLeft !== pad) r.nameCell.style.paddingLeft = pad;

    let chevCls = "chevron";
    if (isOpen) chevCls += " open";
    if (!hasChildren) chevCls += " leaf";
    setIfChanged(r.chevron, "className", chevCls);

    // Source kind icon on top-level rows; dir-kind / folder on
    // nested ones. Update via src swap so the browser keeps the
    // <img> cached and the DOM node never moves.
    if (li._isRoot) {
        const sk = folder.sync_source_kind || "regular";
        if (li._sourceKind !== sk) {
            setIconSrc(r.img, iconForSource(sk));
            li._sourceKind = sk;
            _applyLockBadge(r.glyph, sourceNeedsLockBadge(sk));
        }
    } else if (li._dirKind !== (dirKind || null)) {
        const dirIcon = iconForDirKind(dirKind) || iconForFolder();
        setIconSrc(r.img, dirIcon);
        li._dirKind = dirKind || null;
    }

    setIfChanged(r.text, "textContent", displayName);

    const total = summary.total || 0;
    setIfChanged(r.fileCount, "textContent", total ? String(total) : "");
    setIfChanged(
        r.indexedCount,
        "textContent",
        total ? `${summary.indexed}${summary.errored ? ` · ${summary.errored}!` : ""}` : "",
    );
    setIfChanged(r.tag, "className", `status-tag ${summary.status}`);
    setIfChanged(r.tag, "textContent", summary.status);

    if (li._isRoot) {
        updateRootSwitches(li, folder);
    } else if (li._refs.delBtn) {
        const show = !!canDelete;
        if (li._refs.delBtn.hidden === show) li._refs.delBtn.hidden = !show;
        li._canDelete = show;
        // Subfolders drag like files (flows/drag-move.js).
        if (li.draggable !== show) li.draggable = show;
    }
}

function updateRootSwitches(li, folder) {
    const r = li._refs;

    // MCP-search toggle (slot1) — present on every root, regardless of ownership.
    if (!li._activeSwitch) {
        const sw = buildSwitch({
            title: "",
            checked: folder.active,
            disabled: false,
            onChange: (next) => toggleFolderActive(folder, next),
        });
        r.slot1.replaceWith(sw);
        r.slot1 = sw;
        li._activeSwitch = sw.querySelector("input");
    }
    setIfChanged(li._activeSwitch, "checked", !!folder.active);
    const activeTitle = folder.active
        ? "Included in AI search — assistants connected to Voitta can find this folder's content. Click to exclude it."
        : "Excluded from AI search — assistants connected to Voitta cannot see this folder. Click to include it.";
    if (r.slot1.title !== activeTitle) r.slot1.title = activeTitle;

    // SHARE column (slot2) — one of three mutually-exclusive occupants:
    //   • owned folder → share pill (opens the share modal)
    //   • super-admin viewing a shared, not-owned folder → "⇄ owner" chip
    //     (impersonate the owner to re-sync); fills the same cell the pill
    //     would occupy on an owned row, so the column stays consistent
    //   • otherwise → hidden spacer
    // Ownership is stable per row, so the occupant is swapped only when the
    // mode actually changes; the pill's own state is then updated in place.
    const _me = me.get();
    const canImpersonate =
        !!(_me?.is_super_admin) && !!folder.shared && !folder.owned &&
        folder.owner_id != null;
    li._ownerId = canImpersonate ? folder.owner_id : null;
    const mode = (folder.owned && !_me?.single_user) ? "pill"
        : canImpersonate ? "imp"
        : (!folder.owned && !_me?.single_user) ? "guest"
        : "spacer";

    if (li._slot2Mode !== mode) {
        let el;
        if (mode === "pill") {
            // Structured pill — dot + label + chevron as separate spans so
            // every state has IDENTICAL geometry (text glyphs like ○/●/◐
            // render at different widths/weights across fonts; a CSS dot
            // and a CSS-triangle chevron don't).
            const pill = document.createElement("button");
            pill.className = "share-pill";
            const dot = document.createElement("span");
            dot.className = "share-pill-dot";
            const label = document.createElement("span");
            label.className = "share-pill-label";
            const chev = document.createElement("span");
            chev.className = "share-pill-chevron";
            pill.append(dot, label, chev);
            pill.addEventListener("click", (e) => {
                e.stopPropagation();
                openShareModal(folder);
            });
            el = pill;
            li._sharePill = pill;
            li._sharePillLabel = label;
        } else if (mode === "imp") {
            el = r.impBtn;
            r.impBtn.hidden = false;
        } else if (mode === "guest") {
            // Non-owned folder: a muted, non-interactive marker explaining
            // why this row has no share pill (feedback: its absence read as
            // a bug rather than "not yours to share"). Title is set below —
            // it names the owner, which can arrive after the chip exists.
            const chip = document.createElement("span");
            chip.className = "share-chip-guest";
            chip.textContent = "Shared";
            el = chip;
        } else {
            const spacer = document.createElement("span");
            spacer.className = "folder-switch";
            spacer.style.visibility = "hidden";
            el = spacer;
        }
        r.slot2.replaceWith(el);
        r.slot2 = el;
        li._slot2Mode = mode;
        if (mode !== "pill") { li._sharePill = null; li._sharePillLabel = null; }
    }

    if (mode === "pill") {
        // Color encodes the widest active layer: gray = private, green =
        // audience share (Clerk org / native-everyone), blue = targeted only
        // (groups / people); a green pill also carries the targeted counts.
        const g = folder.share_groups || 0;
        const p = folder.share_people || 0;
        const gTxt = g ? `${g} group${g === 1 ? "" : "s"}` : "";
        const pTxt = p ? `${p} ${p === 1 ? "person" : "people"}` : "";
        const targetedLong = [gTxt, pTxt].filter(Boolean).join(" and ");
        const targeted = [g ? `${g} grp` : "", p ? `${p} ppl` : ""].filter(Boolean).join("·");
        let text, cls, title;
        if (folder.shared) {
            const aud = _me?.company_id ? "Org" : "All";
            text = targeted ? `${aud} +${g + p}` : aud;
            cls = "share-pill share-pill-audience";
            title = "Shared with " + (_me?.company_id ? "your whole organization" : "all native users")
                + (targetedLong ? `, plus ${targetedLong}` : "") + ". Click to configure.";
        } else if (targeted) {
            text = targeted;
            cls = "share-pill share-pill-targeted";
            title = `Shared with ${targetedLong}. Click to configure.`;
        } else {
            text = "Private";
            cls = "share-pill share-pill-private";
            title = "Private — click to share.";
        }
        if (li._sharePillLabel.textContent !== text) li._sharePillLabel.textContent = text;
        if (li._sharePill.className !== cls) li._sharePill.className = cls;
        if (li._sharePill.title !== title) li._sharePill.title = title;
    } else if (mode === "guest") {
        const who = folder.owner_name ? `by ${folder.owner_name}` : "by its owner";
        const t = `Shared with you ${who} — only the owner can change who has access.`;
        if (r.slot2.title !== t) r.slot2.title = t;
    }
}

// Non-clickable muted child shown when an expanded file has no images and no
// layout — so the row stays visibly open instead of appearing to self-collapse.
function buildArtifactEmptyRow(fileId) {
    const li = document.createElement("li");
    li.className = "tree-row artifact artifact-empty";
    li.dataset.fileId = String(fileId);
    const nameCell = document.createElement("span");
    nameCell.className = "name-cell";
    const chevron = document.createElement("span");
    chevron.className = "chevron leaf";
    chevron.textContent = "·";
    const label = document.createElement("span");
    label.className = "label artifact-label";
    label.style.opacity = "0.6";
    label.style.fontStyle = "italic";
    label.textContent = "No previews";
    nameCell.append(chevron, label);
    li.append(nameCell);
    li._refs = { nameCell };
    return li;
}

function updateArtifactEmptyRow(li, { depth }) {
    const pad = `${depth * 14}px`;
    if (li._refs.nameCell.style.paddingLeft !== pad) li._refs.nameCell.style.paddingLeft = pad;
}

function updateArtifactSummaryRow(li, { file, type, count, depth }) {
    const r = li._refs;
    const pad = `${depth * 14}px`;
    if (r.nameCell.style.paddingLeft !== pad) r.nameCell.style.paddingLeft = pad;
    const label = count == null ? "…"
        : type === "images" ? `Images · ${count}`
        : `Layout · ${count} block${count === 1 ? "" : "s"}`;
    setIfChanged(r.text, "textContent", label);
    const sel = getSelectedArtifact();
    const isSelected = file.id === getSelectedFileId() && sel?.type === type;
    setIfChanged(li, "className", `tree-row artifact artifact-${type}${isSelected ? " selected" : ""}`);
}

function updateFileRow(li, { file, depth }) {
    const r = li._refs;
    const pad = depth > 0 ? `${depth * 14}px` : "";
    if (r.nameCell.style.paddingLeft !== pad) r.nameCell.style.paddingLeft = pad;
    const isSelected = file.id === getSelectedFileId() && getSelectedArtifact() === null;
    const isMulti = isMultiSelected(file.folder_id, file.rel_path, false);
    setIfChanged(
        li,
        "className",
        `tree-row file${isSelected ? " selected" : ""}${isMulti ? " multi-selected" : ""}`,
    );

    const expandable = _isExpandable(file);
    const fileOpen = expandable && isFileExpanded(file.id);
    let chevCls = "chevron";
    if (!expandable) chevCls += " leaf";
    else if (fileOpen) chevCls += " open";
    setIfChanged(r.chevron, "className", chevCls);
    setIfChanged(r.chevron, "textContent", expandable ? "▸" : "·");

    const basename = file.rel_path.split("/").pop();
    setIfChanged(r.text, "textContent", basename);

    // The extension is the only thing affecting the icon — gate
    // innerHTML writes on it so renames within the same extension
    // (rare) don't churn DOM.
    const lower = file.rel_path.toLowerCase();
    const dot = lower.lastIndexOf(".");
    let extKey = dot >= 0 ? lower.slice(dot) : "";
    if (lower.endsWith(".tar.gz") || lower.endsWith(".tar.bz2") || lower.endsWith(".tar.xz")) {
        extKey = ".tar.gz";
    }
    if (li._fileExtKey !== extKey) {
        setIconSrc(r.img, iconForFile(file.rel_path));
        li._fileExtKey = extKey;
    }
    if (r.label.title !== file.rel_path) r.label.title = file.rel_path;
    const stateLabel = userStateLabel(file.state);
    setIfChanged(r.tag, "className", `status-tag ${stateLabel}`);
    setIfChanged(r.tag, "textContent", stateLabel);
    const tagTitle = `state=${file.state}, pending_embeds=${file.pending_embeds}`;
    if (r.tag.title !== tagTitle) r.tag.title = tagTitle;

    // Delete button — only for owned regular folders.
    const canDel = !!(li._canDelete);
    if (r.delBtn.hidden === canDel) r.delBtn.hidden = !canDel;
    // Drag-to-move (flows/drag-move.js) — same condition as delete:
    // writable regular folder.
    if (li.draggable !== canDel) li.draggable = canDel;
}

// Super-admin: view as a shared folder's owner, then re-sync from that
// identity. Reuses the generic impersonate-by-user-id endpoint (owner_id is a
// users.id) and hard-reloads so every store re-keys to the owner — where the
// toolbar Re-sync button is available. Gated server-side too: the endpoint is
// admin-only and out-of-scope targets 404 (a super-admin sees all).
async function onImpersonateOwner(li) {
    const ownerId = li._ownerId;
    if (ownerId == null) return;
    const name = li._refs.text.textContent;
    if (!confirm(
        `View the app as the owner of "${name}"?\n\n` +
        "You'll switch into their account so you can re-sync this folder. " +
        "Use \"Stop viewing as\" to return to your own identity.",
    )) return;
    try {
        await api.adminImpersonate(ownerId);
        window.location.reload();
    } catch (err) {
        alert(err.message || "Could not view as the folder owner.");
    }
}

// ---------------------------------------------------------------------------
// Delete handlers (files + subdirs, regular folders only)
// ---------------------------------------------------------------------------

async function onDeleteFile(li) {
    const fileId = Number(li.dataset.fileId);
    const folderId = Number(li.dataset.folderId);
    const name = li._refs.text.textContent;
    if (!await confirmRemoval({
        title: "Delete file",
        body: `Delete "${name}"?`,
    })) return;
    try {
        await api.deleteFile(folderId, fileId);
        files.update((list) => list.filter((f) => f.id !== fileId));
        scheduleFullRender();
    } catch (err) {
        alert(err.message);
    }
}

async function onDeleteDir(li) {
    const folderId = Number(li.dataset.folderId);
    const rel = li.dataset.relDir;
    const name = li._refs.text.textContent;
    if (!await confirmRemoval({
        title: "Delete folder",
        body: `Delete folder "${name}" and all its contents?`,
    })) return;
    try {
        await api.deleteSubdir(folderId, rel);
        removeGhostDir(folderId, rel);
        const prefix = rel.endsWith("/") ? rel : rel + "/";
        files.update((list) => list.filter(
            (f) => f.folder_id !== folderId || (f.rel_path !== rel && !f.rel_path.startsWith(prefix))
        ));
        scheduleFullRender();
    } catch (err) {
        alert(err.message);
    }
}

// ---------------------------------------------------------------------------
// Folder-side switches (active in MCP search, shared with everyone)
// ---------------------------------------------------------------------------

async function toggleFolderActive(folder, active) {
    try {
        const updated = await api.setFolderActive(folder.id, active);
        const next = folders.get().map((f) => (f.id === folder.id ? updated : f));
        folders.set(next);
    } catch (err) {
        alert(err.message);
        renderFoldersFiltered(); // restore the original visual state
    }
}

// ---------------------------------------------------------------------------
// Render entry point + helpers
// ---------------------------------------------------------------------------

function ensureEmptyRow() {
    let el = rowCache.get("empty");
    if (!el) {
        el = document.createElement("li");
        el.className = "tree-row";
        el.style.gridTemplateColumns = "1fr";
        el.style.color = "var(--color-text-secondary)";
        el.textContent = "No folders yet — create or add one above.";
        rowCache.set("empty", el);
    }
    return el;
}

// Placeholder shown while the WebSocket baseline snapshot is still in
// flight (initial load / slow network), so the folder list reads as
// "loading" rather than flashing the "No folders yet" empty state before
// the real folders arrive. Reuses the global ``voitta-spin`` keyframe.
function ensureLoadingRow() {
    let el = rowCache.get("loading");
    if (!el) {
        el = document.createElement("li");
        el.className = "tree-row";
        el.style.gridTemplateColumns = "auto 1fr";
        el.style.alignItems = "center";
        el.style.gap = "8px";
        el.style.color = "var(--color-text-secondary)";
        const spinner = document.createElement("span");
        spinner.style.cssText =
            "width:12px;height:12px;border-radius:50%;display:inline-block;" +
            "border:2px solid var(--color-border,#ccc);" +
            "border-top-color:var(--color-text-secondary);" +
            "animation:voitta-spin 0.8s linear infinite;";
        const label = document.createElement("span");
        label.textContent = "Loading folders…";
        el.append(spinner, label);
        rowCache.set("loading", el);
    }
    return el;
}

export function renderFolders(list) {
    const ul = $("#folder-list");
    const loc = getLocation();
    if (loc.folderId !== null) {
        const folder = folders.get().find((f) => f.id === loc.folderId);
        if (folder) {
            renderBreadcrumb(folder, loc.relDir);
            renderFolderContents(ul, folder, loc.relDir);
            return;
        }
        // Only trust "gone" once the baseline snapshot is in; before that
        // the store is merely not loaded yet.
        if (connStatus.get() === "connected") leaveMissingLocation();
    }
    renderBreadcrumb(null, "");
    const sorted = [...list].sort(_SORTS[_folderSort] || _SORTS["name-asc"]);
    if (sorted.length === 0) {
        // An empty list is ambiguous: either the folder snapshot hasn't
        // landed yet (initial load / slow network) or the user genuinely
        // has no folders. connStatus only reaches "connected" after the WS
        // delivers its baseline snapshot + "synced" sentinel, so until then
        // show a loading indicator instead of "No folders yet". (A filter
        // that matches nothing happens post-connect, so it correctly falls
        // through to the empty row.)
        const loaded = connStatus.get() === "connected";
        rowCache.delete(loaded ? "loading" : "empty");
        const key = loaded ? "empty" : "loading";
        const row = loaded ? ensureEmptyRow() : ensureLoadingRow();
        reconcileChildren(ul, [row], new Set([key]), rowCache);
        return;
    }
    rowCache.delete("empty");
    rowCache.delete("loading");
    const allFiles = files.get();
    // Server-pushed set of folder_ids currently having queued/running
    // work. Read once per render so the snapshot is stable across the
    // tree traversal below; subscribers in boot.js trigger a re-render
    // when the set changes.
    const activeFolderSet = activeFolders.get();
    // Live sync-source overlay (folder.sync_source_changed deltas) with the
    // boot-truth sync_status on the folder row as fallback. Root rows show
    // "syncing" while a sync runs even when the job queue is empty.
    const syncMap = syncSources.get();
    const targetRows = [];
    const seenKeys = new Set();

    const q = _folderFilter.trim().toLowerCase();
    for (const folder of sorted) {
        let folderFiles = allFiles.filter((x) => x.folder_id === folder.id);
        // During a search, a folder whose own name misses the query is in
        // the list because its CONTENTS matched — prune the subtree to the
        // matching paths and auto-open it so the hits are visible. Bounded,
        // so a broad query can't explode a huge folder into the DOM.
        let forceOpen = false;
        if (q && !folder.display_name.toLowerCase().includes(q)) {
            folderFiles = folderFiles.filter((x) =>
                x.rel_path.toLowerCase().includes(q));
            forceOpen = folderFiles.length > 0 && folderFiles.length <= 200;
        }
        const tree = buildTree(folderFiles, folder.id);
        const syncStatus =
            syncMap.get(folder.id)?.sync_status ?? folder.sync_status ?? "idle";
        emitTreeRow({
            targetRows,
            seenKeys,
            folder,
            node: tree,
            relDir: "",
            displayName: folder.display_name,
            depth: 0,
            isRoot: true,
            folderActive: activeFolderSet.has(folder.id),
            folderSyncing: syncStatus === "syncing",
            forceOpen,
        });
    }
    reconcileChildren(ul, targetRows, seenKeys, rowCache);
}

// The open folder's contents: its subdirectories and files at depth 0,
// each expandable in place.
function renderFolderContents(ul, folder, relDir) {
    rowCache.delete("empty");
    rowCache.delete("loading");
    const folderFiles = files.get().filter((x) => x.folder_id === folder.id);
    let node = buildTree(folderFiles, folder.id);
    for (const part of relDir.split("/").filter(Boolean)) {
        node = node?.dirs.get(part);
    }
    const q = _folderFilter.trim().toLowerCase();
    const targetRows = [];
    const seenKeys = new Set();
    if (node) {
        emitChildRows({
            targetRows,
            seenKeys,
            folder,
            node,
            relDir,
            depth: 0,
            folderActive: activeFolders.get().has(folder.id),
            match: q ? (name) => name.toLowerCase().includes(q) : null,
        });
    }
    if (targetRows.length === 0) {
        // Also covers a subdirectory deleted from elsewhere while open.
        const row = ensureFolderEmptyRow(q ? "Nothing in this folder matches the search." : "This folder is empty.");
        targetRows.push(row);
        seenKeys.add("folder-empty");
    }
    reconcileChildren(ul, targetRows, seenKeys, rowCache);
}

function ensureFolderEmptyRow(text) {
    let el = rowCache.get("folder-empty");
    if (!el) {
        el = document.createElement("li");
        el.className = "tree-row tree-row-empty";
        rowCache.set("folder-empty", el);
    }
    setIfChanged(el, "textContent", text);
    return el;
}

// "All folders › Folder › sub › dir" above the list; every crumb opens its
// location. Rebuilt only when the location (or the folder's name) changes.
let _crumbKey = null;

function renderBreadcrumb(folder, relDir) {
    const nav = $("#tree-breadcrumb");
    if (!nav) return;
    const key = folder ? `${folder.id}:${folder.display_name}:${relDir}` : "";
    nav.closest(".folder-list-container")?.classList.toggle("in-folder", !!folder);
    const search = $("#folder-search");
    if (search) search.placeholder = folder ? "Search this folder…" : "Search folders & files…";
    if (key === _crumbKey) return;
    _crumbKey = key;

    const crumbs = [{ label: "All folders", folderId: null, relDir: "" }];
    if (folder) {
        crumbs.push({ label: folder.display_name, folderId: folder.id, relDir: "" });
        let acc = "";
        for (const part of relDir.split("/").filter(Boolean)) {
            acc = acc ? `${acc}/${part}` : part;
            crumbs.push({ label: part, folderId: folder.id, relDir: acc });
        }
    }
    const parts = [];
    crumbs.forEach((c, i) => {
        if (i > 0) {
            const sep = document.createElement("span");
            sep.className = "crumb-sep";
            sep.textContent = "›";
            sep.setAttribute("aria-hidden", "true");
            parts.push(sep);
        }
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "crumb";
        btn.textContent = c.label;
        btn.title = c.folderId === null ? "Show all folders" : (c.relDir || c.label);
        if (i === crumbs.length - 1) btn.setAttribute("aria-current", "location");
        btn.addEventListener("click", () => openLocation(c.folderId, c.relDir));
        parts.push(btn);
    });
    nav.replaceChildren(...parts);
}

function emitTreeRow({ targetRows, seenKeys, folder, node, relDir, displayName, depth, isRoot, folderActive, folderSyncing, forceOpen }) {
    // Sync is a folder-level operation — only the root row wears "syncing";
    // child dirs keep their file-state pills.
    const summary = summariseSubtree(node, !!folderActive, isRoot && !!folderSyncing);
    const hasChildren = node.dirs.size > 0 || node.files.length > 0;
    const isOpen = !!forceOpen || isExpanded(folder.id, relDir);
    // Dir/root row counts as "selected" only when no file is selected.
    // Otherwise clicking a file inside this dir would highlight both the
    // file row and its parent dir row, which looks like two competing
    // selections.
    const isSelected = folder.id === getSelectedFolderId()
        && relDir === getSelectedRelDir()
        && getSelectedFileId() === null;
    const sharedReadonly = isRoot && folder.shared && !folder.writable;

    const cacheKey = isRoot ? `root:${folder.id}` : `dir:${folder.id}:${relDir}`;
    let li = rowCache.get(cacheKey);
    if (!li) {
        li = isRoot ? buildFolderRoot(folder.id) : buildDirRow(folder.id, relDir);
        rowCache.set(cacheKey, li);
    }
    // Roots use the folder badge regardless of descendants; only
    // nested dirs adopt the Google-Workspace icon when their .md
    // descendants identify a Drive-native source. (A root folder
    // can be the Drive mount itself — labelling it "spreadsheet"
    // because one of its files came from Sheets would be wrong.)
    const dirKind = isRoot ? null : (node.kind || null);
    const canDelete = !isRoot && !!(folder.writable) && (folder.sync_source_kind || "regular") === "regular";
    updateTreeRow(li, { folder, displayName, depth, isOpen, hasChildren, isSelected, summary, sharedReadonly, dirKind, canDelete });
    targetRows.push(li);
    seenKeys.add(cacheKey);

    if (!isOpen) return;
    emitChildRows({ targetRows, seenKeys, folder, node, relDir, depth: depth + 1, folderActive, forceOpen });
}

// The subdirectories and files directly under ``node`` (plus whatever of
// them is expanded), at ``depth``. ``match`` optionally filters them by name.
function emitChildRows({ targetRows, seenKeys, folder, node, relDir, depth, folderActive, match = null, forceOpen = false }) {
    for (const [name, child] of [...node.dirs.entries()].sort()) {
        if (match && !match(name)) continue;
        emitTreeRow({
            targetRows,
            seenKeys,
            folder,
            node: child,
            relDir: relDir ? `${relDir}/${name}` : name,
            displayName: name,
            depth,
            isRoot: false,
            folderActive,
            forceOpen,
        });
    }
    const fileCanDelete = !!(folder.writable) && (folder.sync_source_kind || "regular") === "regular";
    for (const f of [...node.files].sort((a, b) => a.rel_path.localeCompare(b.rel_path))) {
        if (match && !match(f.rel_path.slice(f.rel_path.lastIndexOf("/") + 1))) continue;
        const fkey = `file:${f.id}`;
        let fli = rowCache.get(fkey);
        if (!fli) {
            fli = buildFileRow(f.id);
            rowCache.set(fkey, fli);
        }
        fli.dataset.folderId = String(folder.id);
        // relDir = parent dir of the file (empty string at folder root).
        const slashIdx = f.rel_path.lastIndexOf("/");
        fli.dataset.relDir = slashIdx >= 0 ? f.rel_path.slice(0, slashIdx) : "";
        fli._canDelete = fileCanDelete;
        updateFileRow(fli, { file: f, depth });
        targetRows.push(fli);
        seenKeys.add(fkey);

        // Emit summary artifact rows for expandable files (one per type).
        if (_isExpandable(f) && isFileExpanded(f.id)) {
            _loadArtifacts(f.id, f.rel_path);
            const imgs = _imageCache.get(f.id);
            const blocks = _layoutCache.get(f.id);

            // Images summary row — always emit while expanded so user can see
            // "…" loading state, but skip once loaded if there are no images.
            const imgLoading = !Array.isArray(imgs);
            if (imgLoading || (Array.isArray(imgs) && imgs.length > 0)) {
                const akey = `artifact:images:${f.id}`;
                let ali = rowCache.get(akey);
                if (!ali) { ali = buildArtifactSummaryRow(f.id, "images"); rowCache.set(akey, ali); }
                ali.dataset.folderId = String(folder.id);
                ali.dataset.relDir = fli.dataset.relDir;
                updateArtifactSummaryRow(ali, { file: f, type: "images", count: imgLoading ? null : imgs.length, depth: depth + 1 });
                targetRows.push(ali);
                seenKeys.add(akey);
            }

            // Layout summary row — same logic.
            const layoutLoading = !Array.isArray(blocks);
            if (layoutLoading || (Array.isArray(blocks) && blocks.length > 0)) {
                const akey = `artifact:layout:${f.id}`;
                let ali = rowCache.get(akey);
                if (!ali) { ali = buildArtifactSummaryRow(f.id, "layout"); rowCache.set(akey, ali); }
                ali.dataset.folderId = String(folder.id);
                ali.dataset.relDir = fli.dataset.relDir;
                updateArtifactSummaryRow(ali, { file: f, type: "layout", count: layoutLoading ? null : blocks.length, depth: depth + 1 });
                targetRows.push(ali);
                seenKeys.add(akey);
            }

            // Empty state — both artifact types fetched and came back empty
            // (e.g. a docx with no embedded figures). Without this the file
            // renders zero children while still flagged "expanded", which
            // reads as "it collapsed by itself". A muted row keeps it visibly
            // open and explains why there's nothing to drill into.
            const imgsEmpty = Array.isArray(imgs) && imgs.length === 0;
            const blocksEmpty = Array.isArray(blocks) && blocks.length === 0;
            if (imgsEmpty && blocksEmpty) {
                const akey = `artifact:empty:${f.id}`;
                let ali = rowCache.get(akey);
                if (!ali) { ali = buildArtifactEmptyRow(f.id); rowCache.set(akey, ali); }
                ali.dataset.folderId = String(folder.id);
                ali.dataset.relDir = fli.dataset.relDir;
                updateArtifactEmptyRow(ali, { depth: depth + 1 });
                targetRows.push(ali);
                seenKeys.add(akey);
            }
        }
    }
}
