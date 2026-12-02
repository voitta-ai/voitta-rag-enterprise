// File-management actions on files and subfolders: rename, move, copy,
// delete (one or many) and download.
//
// "Targets" are the multi-selection when it is not empty (Cmd/Ctrl/Shift-
// click in the tree), else the single selected file or subfolder. A folder
// root is never a target here — the folder-level Rename / Remove buttons
// handle it. All actions work inside regular folders the user can write to
// (copy and download only need read access).
//
// Moves keep the index (same file ids, no re-parse); the server's
// ``file.upserted`` events carry the new paths into the files store.

import { api } from "../api.js";
import { chooseOption } from "../modals/choose.js";
import { confirmRemoval } from "../modals/confirm-remove.js";
import { scheduleFullRender } from "../render/render-loop.js";
import { files, folders } from "../store.js";
import {
    addGhostDir,
    clearMulti,
    getGhostDirs,
    getLocation,
    getMultiSelection,
    getSelectedFileId,
    getSelectedFolderId,
    getSelectedRelDir,
    openLocation,
    removeGhostDir,
    selectNode,
} from "./selection.js";

const $ = (sel) => document.querySelector(sel);

const IN_PLACE_SOURCE_TYPES = new Set(["google_drive_local", "local_link"]);
const isRegular = (folder) => (folder?.sync_source_kind || "regular") === "regular";
const baseName = (p) => p.split("/").pop();
const parentOf = (p) => (p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : "");

// ---------------------------------------------------------------------------
// Targets
// ---------------------------------------------------------------------------

// {folder, items: [{path, isDir, fileId?}]} or null.
export function currentTargets() {
    const multi = getMultiSelection();
    if (multi.length) {
        const folder = folders.get().find((f) => f.id === multi[0].folderId);
        return folder ? { folder, items: multi.map((m) => ({ path: m.path, isDir: m.isDir })) } : null;
    }
    const folder = folders.get().find((f) => f.id === getSelectedFolderId());
    if (!folder) return null;
    const fileId = getSelectedFileId();
    if (fileId !== null) {
        const f = files.get().find((x) => x.id === fileId);
        return f ? { folder, items: [{ path: f.rel_path, isDir: false, fileId }] } : null;
    }
    const rel = getSelectedRelDir();
    return rel ? { folder, items: [{ path: rel, isDir: true }] } : null;
}

function describe(items) {
    if (items.length === 1) return `"${baseName(items[0].path)}"`;
    const dirs = items.filter((i) => i.isDir).length;
    const fileCount = items.length - dirs;
    const parts = [];
    if (fileCount) parts.push(`${fileCount} file${fileCount === 1 ? "" : "s"}`);
    if (dirs) parts.push(`${dirs} folder${dirs === 1 ? "" : "s"}`);
    return parts.join(" and ");
}

// Toolbar enablement for the buttons this module owns (and multi-delete).
export function updateFileActionButtons() {
    const t = currentTargets();
    const canWrite = !!(t && t.folder.writable && isRegular(t.folder));
    const multi = getMultiSelection().length > 1;
    const blockedTip = t && !isRegular(t.folder)
        ? "Disabled — this folder is synced or indexed in place; its files are managed at the source."
        : null;

    const move = $("#btn-move");
    move.disabled = !canWrite;
    move.title = blockedTip || "Move the selected files or subfolders (Cmd/Ctrl-click to select several)";

    // Copy only needs to read the source; the destination is checked in the
    // dialog. In-place folders can't be read safely (cloud placeholders).
    const copy = $("#btn-copy");
    // Same test as the server's ``indexes_in_place`` (services/in_place.py):
    // ``source_type``, not ``sync_source_kind`` — the Drive mount reports
    // the same kind ("google_drive") as API-synced Drive.
    const inPlace = !!t && IN_PLACE_SOURCE_TYPES.has(t.folder.source_type);
    copy.disabled = !t || inPlace || !writableDestinations().length;
    copy.title = "Copy the selected files or subfolders";

    // Download also works at a folder's top level: the whole folder as a zip.
    const root = !t ? selectedRootFolder() : null;
    const dl = $("#btn-download");
    const rootInPlace = root && IN_PLACE_SOURCE_TYPES.has(root.source_type);
    dl.disabled = multi || (t ? inPlace : !root || rootInPlace);
    dl.title = multi
        ? "Download works on one file or folder at a time"
        : "Download the selected file, or the selected folder as a zip";
}

// ---------------------------------------------------------------------------
// Rename a file or subfolder
// ---------------------------------------------------------------------------

let _renameTarget = null;

export function openItemRename(folder, item) {
    _renameTarget = { folder, item };
    $("#item-rename-title").textContent = item.isDir ? "Rename folder" : "Rename file";
    const input = $("#item-rename-name");
    input.value = baseName(item.path);
    $("#item-rename-error").hidden = true;
    $("#item-rename-backdrop").hidden = false;
    input.focus();
    // Select the stem so typing replaces the name but keeps the extension.
    const dot = item.isDir ? -1 : input.value.lastIndexOf(".");
    input.setSelectionRange(0, dot > 0 ? dot : input.value.length);
}

function closeItemRename() {
    $("#item-rename-backdrop").hidden = true;
    _renameTarget = null;
}

async function submitItemRename() {
    if (!_renameTarget) return;
    const { folder, item } = _renameTarget;
    const name = $("#item-rename-name").value.trim();
    if (!name || name === baseName(item.path)) return closeItemRename();
    const btn = $("#item-rename-save");
    btn.disabled = true;
    try {
        const r = await api.moveItems(folder.id, {
            sources: [item.path],
            dest_dir: parentOf(item.path),
            new_name: name,
            on_conflict: "fail",
        });
        closeItemRename();
        afterMove(folder.id, folder.id, r.items);
    } catch (err) {
        showError("#item-rename-error", err);
    } finally {
        btn.disabled = false;
    }
}

$("#item-rename-close").addEventListener("click", closeItemRename);
$("#item-rename-save").addEventListener("click", submitItemRename);
$("#item-rename-name").addEventListener("keydown", (e) => {
    if (e.key === "Enter") submitItemRename();
    if (e.key === "Escape") closeItemRename();
});
$("#item-rename-backdrop").addEventListener("click", (e) => {
    if (e.target.id === "item-rename-backdrop") closeItemRename();
});

// ---------------------------------------------------------------------------
// Move / copy dialog
// ---------------------------------------------------------------------------

let _moveCtx = null; // {mode: "move"|"copy", folder, items}

function writableDestinations() {
    return folders.get()
        .filter((f) => f.writable && isRegular(f))
        .sort((a, b) => a.display_name.localeCompare(b.display_name));
}

// Every directory of a folder the tree knows about: from file paths plus
// the empty "ghost" directories created with New folder.
function dirsOf(folderId) {
    const set = new Set([""]);
    for (const f of files.get()) {
        if (f.folder_id !== folderId || f.state === "deleted") continue;
        let p = parentOf(f.rel_path);
        while (p && !set.has(p)) {
            set.add(p);
            p = parentOf(p);
        }
    }
    for (const d of getGhostDirs().get(folderId) || []) set.add(d);
    return [...set].sort();
}

function fillDirs() {
    const folderId = Number($("#move-folder").value);
    const { folder: src, items, mode } = _moveCtx;
    // Moving a directory into itself (or below) is refused server-side;
    // hide those choices instead.
    const blocked = mode === "move" && folderId === src.id
        ? items.filter((i) => i.isDir).map((i) => i.path)
        : [];
    const sel = $("#move-dir");
    sel.replaceChildren(
        ...dirsOf(folderId)
            .filter((d) => !blocked.some((b) => d === b || d.startsWith(`${b}/`)))
            .map((d) => {
                const o = document.createElement("option");
                o.value = d;
                o.textContent = d ? `/${d}` : "/ (top level)";
                return o;
            }),
    );
    const loc = getLocation();
    if (loc.folderId === folderId && [...sel.options].some((o) => o.value === loc.relDir)) {
        sel.value = loc.relDir;
    }
}

function openMoveDialog(mode) {
    const t = currentTargets();
    if (!t) return;
    _moveCtx = { mode, folder: t.folder, items: t.items };
    const verb = mode === "move" ? "Move" : "Copy";
    $("#move-title").textContent = verb;
    $("#move-submit").textContent = verb;
    $("#move-what").textContent = `${verb} ${describe(t.items)} from "${t.folder.display_name}".`;
    $("#move-hint").textContent = mode === "move"
        ? "Moved files keep their index — no re-indexing (unless an extension changes)."
        : "Copies are indexed from scratch, like a new upload.";
    $("#move-conflict").value = mode === "move" ? "fail" : "rename";
    $("#move-error").hidden = true;

    const dests = writableDestinations();
    $("#move-folder").replaceChildren(
        ...dests.map((f) => {
            const o = document.createElement("option");
            o.value = String(f.id);
            o.textContent = f.display_name;
            return o;
        }),
    );
    $("#move-folder").value = String(
        dests.some((f) => f.id === t.folder.id) ? t.folder.id : dests[0]?.id ?? "",
    );
    fillDirs();
    $("#move-backdrop").hidden = false;
}

function closeMoveDialog() {
    $("#move-backdrop").hidden = true;
    _moveCtx = null;
}

async function submitMove(onConflictOverride = null) {
    if (!_moveCtx) return;
    const { mode, folder, items } = _moveCtx;
    const destFolderId = Number($("#move-folder").value);
    const body = {
        sources: items.map((i) => i.path),
        dest_folder_id: destFolderId,
        dest_dir: $("#move-dir").value,
        on_conflict: onConflictOverride || $("#move-conflict").value,
    };
    const btn = $("#move-submit");
    btn.disabled = true;
    try {
        const r = mode === "move"
            ? await api.moveItems(folder.id, body)
            : await api.copyItems(folder.id, body);
        closeMoveDialog();
        if (mode === "move") afterMove(folder.id, destFolderId, r.items);
        else afterCopy(r.items);
    } catch (err) {
        // A name clash with "Stop and ask": ask, then retry with the answer.
        if (err.status === 409 && /exists/i.test(err.detail || "") && !onConflictOverride) {
            const choice = await chooseOption({
                title: "Name already exists",
                body: err.detail,
                options: [
                    { label: "Keep both", value: "rename", primary: true },
                    { label: "Skip existing", value: "skip" },
                ],
            });
            if (choice) {
                btn.disabled = false;
                return submitMove(choice);
            }
        }
        showError("#move-error", err);
    } finally {
        btn.disabled = false;
    }
}

$("#move-folder").addEventListener("change", fillDirs);
$("#move-close").addEventListener("click", closeMoveDialog);
$("#move-submit").addEventListener("click", () => submitMove());
$("#move-backdrop").addEventListener("click", (e) => {
    if (e.target.id === "move-backdrop") closeMoveDialog();
});

// ---------------------------------------------------------------------------
// Move without the dialog (drag-and-drop)
// ---------------------------------------------------------------------------

// Move ``items`` (paths in ``folder``) into ``destDir`` of ``destFolderId``.
// A name clash asks Keep both / Skip, like the dialog. Errors are alerted.
export async function moveTo(folder, items, destFolderId, destDir) {
    const body = {
        sources: items.map((i) => i.path),
        dest_folder_id: destFolderId,
        dest_dir: destDir,
        on_conflict: "fail",
    };
    for (;;) {
        try {
            const r = await api.moveItems(folder.id, body);
            afterMove(folder.id, destFolderId, r.items);
            return;
        } catch (err) {
            if (err.status === 409 && /exists/i.test(err.detail || "") && body.on_conflict === "fail") {
                const choice = await chooseOption({
                    title: "Name already exists",
                    body: err.detail,
                    options: [
                        { label: "Keep both", value: "rename", primary: true },
                        { label: "Skip existing", value: "skip" },
                    ],
                });
                if (!choice) return;
                body.on_conflict = choice;
                continue;
            }
            alert(err.detail || err.message);
            return;
        }
    }
}

// Whether items in ``folder`` may be moved at all (writable + regular).
export function canMoveFrom(folder) {
    return !!(folder && folder.writable && isRegular(folder));
}

// ---------------------------------------------------------------------------
// After an operation: keep the UI on the moved items
// ---------------------------------------------------------------------------

function afterMove(srcFolderId, dstFolderId, items) {
    const moved = items.filter((i) => i.status === "moved");
    const skipped = items.filter((i) => i.status === "skipped");
    // Ghost (empty) directories travel with their directory.
    for (const it of moved.filter((i) => i.is_dir)) {
        const ghosts = [...(getGhostDirs().get(srcFolderId) || [])];
        for (const g of ghosts) {
            if (g === it.source || g.startsWith(`${it.source}/`)) {
                addGhostDir(dstFolderId, it.path + g.slice(it.source.length));
            }
        }
        removeGhostDir(srcFolderId, it.source);
        addGhostDir(dstFolderId, it.path);
    }
    // Apply new paths at once; the server's file.upserted events confirm.
    const byId = new Map();
    for (const it of moved) {
        for (const id of it.file_ids) byId.set(id, it);
    }
    if (byId.size) {
        // The server's WS events (files.moved / file.upserted) may land
        // BEFORE this HTTP response. Rewrite only entries still carrying
        // the old location; an entry already updated must not be touched
        // (re-cutting the old prefix off a new path corrupts it).
        files.update((list) => list.map((f) => {
            const it = byId.get(f.id);
            if (!it || f.folder_id !== srcFolderId) return f;
            if (it.is_dir) {
                if (!f.rel_path.startsWith(`${it.source}/`)) return f;
                return { ...f, folder_id: dstFolderId, rel_path: it.path + f.rel_path.slice(it.source.length) };
            }
            if (f.rel_path !== it.source) return f;
            return { ...f, folder_id: dstFolderId, rel_path: it.path };
        }));
    }
    clearMulti();
    // Follow a single moved item; otherwise stay where we are.
    if (moved.length === 1) {
        const it = moved[0];
        const loc = getLocation();
        const insideMoved = loc.folderId === srcFolderId
            && (loc.relDir === it.source || loc.relDir.startsWith(`${it.source}/`));
        if (it.is_dir) {
            if (insideMoved) openLocation(dstFolderId, it.path + loc.relDir.slice(it.source.length), { history: "replace" });
            else selectNode(dstFolderId, it.path);
        } else {
            selectNode(dstFolderId, parentOf(it.path), it.file_ids[0] ?? null);
        }
    } else {
        scheduleFullRender();
    }
    if (skipped.length) alert(`Skipped ${skipped.length} item(s) whose name already existed.`);
}

function afterCopy(items) {
    clearMulti();
    scheduleFullRender();
    const skipped = items.filter((i) => i.status === "skipped").length
        + items.reduce((n, i) => n + (i.skipped?.length || 0), 0);
    if (skipped) alert(`Copied; ${skipped} item(s) were skipped.`);
}

// ---------------------------------------------------------------------------
// Delete several items
// ---------------------------------------------------------------------------

// Returns true when it handled the click (a multi-selection); the toolbar's
// own Remove handler covers the single file / subfolder / folder cases.
export async function deleteMultiSelection() {
    const multi = getMultiSelection();
    if (multi.length < 2) return false;
    const folder = folders.get().find((f) => f.id === multi[0].folderId);
    if (!folder) return true;
    if (!await confirmRemoval({
        title: "Delete items",
        body: `Delete ${describe(multi)}?`,
        detail: "Folders are deleted with everything inside them.",
    })) return true;
    try {
        await api.deleteItems(folder.id, multi.map((m) => m.path));
        for (const m of multi.filter((x) => x.isDir)) removeGhostDir(folder.id, m.path);
        const gone = (f) => f.folder_id === folder.id && multi.some((m) =>
            m.isDir ? f.rel_path.startsWith(`${m.path}/`) : f.rel_path === m.path);
        files.update((list) => list.filter((f) => !gone(f)));
        clearMulti();
        selectNode(folder.id, getLocation().folderId === folder.id ? getLocation().relDir : "");
    } catch (err) {
        alert(err.detail || err.message);
    }
    return true;
}

// ---------------------------------------------------------------------------
// Download
// ---------------------------------------------------------------------------

// The selected folder when its top level (not a file / subfolder) is selected.
function selectedRootFolder() {
    if (getSelectedFileId() !== null || getSelectedRelDir()) return null;
    return folders.get().find((f) => f.id === getSelectedFolderId()) || null;
}

function download() {
    const t = currentTargets();
    if (!t) {
        const root = selectedRootFolder();
        if (root) clickDownload(api.archiveUrl(root.id, ""));
        return;
    }
    if (t.items.length !== 1) return;
    const it = t.items[0];
    const url = it.isDir
        ? api.archiveUrl(t.folder.id, it.path)
        : api.fileDownloadUrl(it.fileId ?? files.get().find(
            (f) => f.folder_id === t.folder.id && f.rel_path === it.path)?.id);
    clickDownload(url);
}

// A plain navigation keeps the session cookie and lets the browser
// stream the response straight to disk.
function clickDownload(url) {
    const a = document.createElement("a");
    a.href = url;
    a.download = "";
    document.body.append(a);
    a.click();
    a.remove();
}

// ---------------------------------------------------------------------------
// Wiring
// ---------------------------------------------------------------------------

function showError(sel, err) {
    const el = $(sel);
    el.textContent = err.detail || err.message || String(err);
    el.hidden = false;
}

$("#btn-move").addEventListener("click", () => openMoveDialog("move"));
$("#btn-copy").addEventListener("click", () => openMoveDialog("copy"));
$("#btn-download").addEventListener("click", download);
