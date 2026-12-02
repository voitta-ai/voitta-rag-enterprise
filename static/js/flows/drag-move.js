// Drag-and-drop moves in the folder tree.
//
// Drag a file or subfolder row (or any row of a multi-selection — the whole
// selection moves) onto a subfolder row or a folder's top row. Both ends
// must be regular folders you can write to; dropping a folder into itself
// or into the directory it already sits in is not offered. The move itself
// goes through ``moveTo`` (same conflict prompt and follow-up as Move…).
//
// Wired by delegation on #folder-list, so rows rebuilt by the renderer need
// nothing but their ``draggable`` flag (set in render/tree.js).

import { files, folders } from "../store.js";
import { canMoveFrom, moveTo } from "./file-actions.js";
import { getMultiSelection, isMultiSelected } from "./selection.js";

const MIME = "application/x-voitta-items";
const list = document.querySelector("#folder-list");

let _drag = null; // {folder, items: [{path, isDir}]} while dragging

const parentOf = (p) => (p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : "");
const folderById = (id) => folders.get().find((f) => f.id === id);

// The item a row stands for (file or subfolder), or null.
function rowItem(li) {
    const folderId = Number(li.dataset.folderId);
    if (li.classList.contains("artifact")) return null;
    if (li.dataset.fileId) {
        const f = files.get().find((x) => x.id === Number(li.dataset.fileId));
        return f ? { folderId, path: f.rel_path, isDir: false } : null;
    }
    if (li.classList.contains("folder-root") || !li.dataset.relDir) return null;
    return { folderId, path: li.dataset.relDir, isDir: true };
}

// Where a drop on this row lands: {folderId, dir}, or null.
function dropTarget(li) {
    if (!li || li.dataset.fileId || li.classList.contains("artifact")) return null;
    const folderId = Number(li.dataset.folderId);
    if (!folderId) return null;
    return { folderId, dir: li.classList.contains("folder-root") ? "" : (li.dataset.relDir || "") };
}

function dropAllowed(target) {
    if (!_drag || !target) return false;
    if (!canMoveFrom(folderById(target.folderId))) return false;
    if (target.folderId !== _drag.folder.id) return true;
    return _drag.items.every((it) =>
        // not into itself / below itself, and not where it already is
        !(it.isDir && (target.dir === it.path || target.dir.startsWith(`${it.path}/`)))
        && parentOf(it.path) !== target.dir);
}

let _hover = null;
function setHover(li) {
    if (_hover === li) return;
    _hover?.classList.remove("drop-target");
    _hover = li;
    _hover?.classList.add("drop-target");
}

list.addEventListener("dragstart", (e) => {
    const li = e.target.closest?.(".tree-row");
    const item = li && rowItem(li);
    const folder = item && folderById(item.folderId);
    if (!item || !canMoveFrom(folder)) {
        e.preventDefault();
        return;
    }
    // Dragging a row of the multi-selection drags the whole selection.
    const multi = getMultiSelection();
    const items = multi.length > 1 && isMultiSelected(item.folderId, item.path, item.isDir)
        ? multi.map((m) => ({ path: m.path, isDir: m.isDir }))
        : [{ path: item.path, isDir: item.isDir }];
    _drag = { folder, items };
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData(MIME, JSON.stringify({ folderId: folder.id, items }));
    e.dataTransfer.setData("text/plain", items.map((i) => i.path).join("\n"));
    li.classList.add("dragging");
});

list.addEventListener("dragover", (e) => {
    if (!_drag) return; // OS files etc. — not ours
    const li = e.target.closest?.(".tree-row");
    const target = dropTarget(li);
    if (dropAllowed(target)) {
        e.preventDefault();
        e.dataTransfer.dropEffect = "move";
        setHover(li);
    } else {
        setHover(null);
    }
});

list.addEventListener("dragleave", (e) => {
    if (_hover && !_hover.contains(e.relatedTarget)) setHover(null);
});

list.addEventListener("drop", (e) => {
    if (!_drag) return;
    const li = e.target.closest?.(".tree-row");
    const target = dropTarget(li);
    setHover(null);
    if (!dropAllowed(target)) return;
    e.preventDefault();
    const { folder, items } = _drag;
    _drag = null;
    moveTo(folder, items, target.folderId, target.dir);
});

list.addEventListener("dragend", (e) => {
    e.target.closest?.(".tree-row")?.classList.remove("dragging");
    setHover(null);
    _drag = null;
});
