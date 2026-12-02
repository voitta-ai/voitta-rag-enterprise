// Top toolbar buttons + per-folder actions.
//
// Owns ``updateToolbarState`` (called from the render loop) and wires
// every toolbar button click. Modal openers (New folder, Sync) come
// from their respective modal modules; this module just wires the
// click handlers.

import { api } from "../api.js";
import { closeModal, isRootConfigured, openModal, openSubfolderModal } from "../modals/new-folder.js";
import { confirmRemoval } from "../modals/confirm-remove.js";
import { openRenameModal } from "../modals/rename-folder.js";
import { currentTargets, deleteMultiSelection, openItemRename, updateFileActionButtons } from "./file-actions.js";
import { getLocation, getMultiSelection, getSelectedFileId, getSelectedFolderId, getSelectedRelDir, openLocation, removeGhostDir, setSelection } from "./selection.js";
import { scheduleFullRender } from "../render/render-loop.js";
import { files, folders, jobs } from "../store.js";

const $ = (sel) => document.querySelector(sel);

export function updateToolbarState() {
    const folder = folders.get().find((f) => f.id === getSelectedFolderId());
    const isRoot = !!folder && getSelectedRelDir() === "";
    // Content writes (upload, mkdir, reindex, delete files/subdirs) follow
    // ``writable`` — the owner, or an admin the folder is shared with.
    // Folder lifecycle (sync, rename, delete folder) stays owner-only.
    // Read-only viewers can still expand the tree and read files.
    const isOwned = !!(folder && folder.owned);
    const canWrite = !!(folder && folder.writable);
    const readOnly = !!folder && !canWrite;
    // Synced folders (git, google drive, …) mirror a remote source: their
    // contents are owned by the sync, so manual uploads/mkdir make no sense
    // (the next sync would clobber or orphan them). Disable those buttons
    // and explain why in the tooltip.
    const isRegular = (folder?.sync_source_kind || "regular") === "regular";
    const syncBlocked = !!folder && !isRegular;
    const syncedTip = "Disabled — this folder is synced from a remote source " +
        "(Git, Google Drive, …). Add files at the source and re-sync instead.";

    // "New folder" is context-aware: at the top level it creates a managed
    // root folder; inside an open folder it creates a subfolder there (the
    // separate "New subfolder" button is gone — the standard flow is "New
    // folder" from inside the folder itself).
    const loc = getLocation();
    const newBtn = $("#btn-new-folder");
    if (loc.folderId === null) {
        // Root folders can't materialise without VOITTA_ROOT_PATH — keep
        // the gate boot.js sets, which every render here would otherwise undo.
        newBtn.disabled = !isRootConfigured();
        newBtn.title = newBtn.disabled
            ? "Disabled — set VOITTA_ROOT_PATH to create managed folders"
            : "Create a managed folder under VOITTA_ROOT_PATH";
    } else {
        const locFolder = folders.get().find((f) => f.id === loc.folderId);
        const locBlocked =
            (locFolder?.sync_source_kind || "regular") !== "regular";
        newBtn.disabled = !locFolder || !locFolder.writable || locBlocked;
        newBtn.title = locBlocked
            ? syncedTip
            : "Create a folder inside this folder";
    }
    $("#btn-upload").disabled = !folder || readOnly || syncBlocked;
    $("#btn-upload").title = syncBlocked
        ? syncedTip
        : "Upload one or more files into the selected managed folder";
    $("#btn-upload-folder").disabled = !folder || readOnly || syncBlocked;
    $("#btn-upload-folder").title = syncBlocked
        ? syncedTip
        : "Upload a folder (with its full subdirectory tree preserved)";
    $("#btn-reindex").disabled = !folder || readOnly;
    // Sync button: only at the folder root. Hidden when the folder is
    // non-empty AND has no sync source — sync can't be configured on an
    // existing folder of files. When a sync source already exists, the
    // same button reads "Config" (re-opens the same modal).
    const syncBtn = $("#btn-sync");
    if (!folder || !isRoot || !isOwned) {
        syncBtn.hidden = true;
        syncBtn.disabled = true;
    } else {
        const hasSync = !!folder.has_sync_source;
        const folderFiles = files.get().filter(
            (x) => x.folder_id === folder.id && x.state !== "deleted",
        );
        const isEmpty = folderFiles.length === 0;
        if (!hasSync && !isEmpty) {
            syncBtn.hidden = true;
            syncBtn.disabled = true;
        } else {
            // The HTML starts with `disabled` so the button doesn't flicker
            // before the first updateToolbarState — clear it whenever the
            // button is meant to be usable.
            syncBtn.hidden = false;
            syncBtn.disabled = false;
            syncBtn.textContent = hasSync ? "🔄 Config" : "🔄 Sync";
            syncBtn.title = hasSync
                ? "Edit the remote sync configuration for this folder"
                : "Configure a remote sync (e.g. GitHub) for this empty folder";
        }
    }
    const selectedFileId = getSelectedFileId();
    const selectedRelDir = getSelectedRelDir();
    // Remove enabled for: top-level folder (owner only), subdir and file
    // (writable + regular — content-scope, so shared-folder admins get it).
    const canRemove = !!folder && (
        (isRoot && isOwned) ||
        (canWrite && !isRoot && !selectedFileId && !!selectedRelDir && isRegular) ||
        (canWrite && !!selectedFileId && isRegular)
    );
    // A multi-selection (Cmd/Ctrl/Shift-click) replaces the single target.
    const multi = getMultiSelection();
    const multiFolder = multi.length
        ? folders.get().find((f) => f.id === multi[0].folderId)
        : null;
    const multiWritable = !!(multiFolder && multiFolder.writable
        && (multiFolder.sync_source_kind || "regular") === "regular");
    $("#btn-remove").disabled = multi.length > 1 ? !multiWritable : !canRemove;
    // Rename: a top-level folder (owner only — it relabels and can move the
    // directory on disk), or a file / subfolder (writable regular folders,
    // via the move API). One item at a time.
    const renameBtn = $("#btn-rename");
    const canRenameItem = canWrite && isRegular && (!!selectedFileId || (!isRoot && !!selectedRelDir));
    renameBtn.disabled = multi.length > 1 || !folder
        || (isRoot ? !isOwned : !canRenameItem);
    renameBtn.title = isRoot
        ? "Rename the selected folder (label and/or directory on disk)"
        : "Rename the selected file or subfolder (the index is kept)";
    updateFileActionButtons();
}

// ---------------------------------------------------------------------------
// Module-load wiring
// ---------------------------------------------------------------------------

$("#btn-new-folder").addEventListener("click", () => {
    const loc = getLocation();
    if (loc.folderId === null) {
        openModal();
        return;
    }
    const folder = folders.get().find((f) => f.id === loc.folderId);
    if (folder) openSubfolderModal(folder, loc.relDir);
});
$("#modal-close").addEventListener("click", closeModal);
$("#modal-backdrop").addEventListener("click", (e) => {
    if (e.target.id === "modal-backdrop") closeModal();
});

// ---------------------------------------------------------------------------
// Reindex scope chooser — opened by the Reindex button. Three checkboxes
// map onto the endpoint's ``states`` filter: errored / skipped map 1:1,
// "healthy" covers everything else non-deleted. All three checked = a
// full reindex (states=null). Default is errored+skipped: the common case
// after a parser fix is retrying failures, not re-parsing the corpus.
// ---------------------------------------------------------------------------

const _HEALTHY_STATES = ["indexed", "pending", "extracted", "embedding"];

function _reindexSubtreeFiles() {
    const folderId = getSelectedFolderId();
    const relDir = getSelectedRelDir();
    const all = files.get().filter(
        (x) => x.folder_id === folderId && x.state !== "deleted",
    );
    return relDir ? all.filter((f) => f.rel_path.startsWith(`${relDir}/`)) : all;
}

function _reindexCounts() {
    const counts = { error: 0, unsupported: 0, healthy: 0 };
    for (const f of _reindexSubtreeFiles()) {
        if (f.state === "error") counts.error += 1;
        else if (f.state === "unsupported") counts.unsupported += 1;
        else counts.healthy += 1;
    }
    return counts;
}

// The states array the current checkbox combination selects, or null for
// a full reindex, or [] when nothing is checked.
function _reindexSelectedStates() {
    const states = [];
    if ($("#reindex-scope-error").checked) states.push("error");
    if ($("#reindex-scope-unsupported").checked) states.push("unsupported");
    const healthy = $("#reindex-scope-healthy").checked;
    if (healthy) states.push(..._HEALTHY_STATES);
    if (states.length === 2 + _HEALTHY_STATES.length) return null; // everything
    return states;
}

function _refreshReindexModal() {
    const counts = _reindexCounts();
    $("#reindex-count-error").textContent = String(counts.error);
    $("#reindex-count-unsupported").textContent = String(counts.unsupported);
    $("#reindex-count-healthy").textContent = String(counts.healthy);
    const selected =
        (counts.error && $("#reindex-scope-error").checked ? counts.error : 0) +
        (counts.unsupported && $("#reindex-scope-unsupported").checked ? counts.unsupported : 0) +
        (counts.healthy && $("#reindex-scope-healthy").checked ? counts.healthy : 0);
    const startBtn = $("#reindex-start");
    startBtn.disabled = selected === 0;
    startBtn.textContent = selected ? `Reindex ${selected} file(s)` : "Reindex";
    $("#reindex-scope-hint").textContent = $("#reindex-scope-healthy").checked
        ? "Selected files are re-parsed and re-embedded from scratch; existing "
          + "chunks stay searchable until replaced. Re-parsing the healthy "
          + "corpus can take a long time."
        : "Only failed/skipped files are retried — the healthy corpus is untouched. "
          + "Files that are genuinely unsupported will simply park as skipped again.";
}

$("#btn-reindex").addEventListener("click", () => {
    if (!getSelectedFolderId()) return;
    const folder = folders.get().find((f) => f.id === getSelectedFolderId());
    if (!folder) return;
    if (_reindexSubtreeFiles().length === 0) {
        alert("No files to reindex in this subtree.");
        return;
    }
    const where = getSelectedRelDir()
        ? `${folder.display_name}/${getSelectedRelDir()}`
        : folder.display_name;
    $("#reindex-where").textContent = `Scope: ${where}`;
    // Reset to the cheap default on every open.
    $("#reindex-scope-error").checked = true;
    $("#reindex-scope-unsupported").checked = true;
    $("#reindex-scope-healthy").checked = false;
    _refreshReindexModal();
    $("#reindex-backdrop").hidden = false;
});

function closeReindexModal() {
    $("#reindex-backdrop").hidden = true;
}

for (const id of ["#reindex-scope-error", "#reindex-scope-unsupported", "#reindex-scope-healthy"]) {
    $(id).addEventListener("change", _refreshReindexModal);
}
$("#reindex-close").addEventListener("click", closeReindexModal);
$("#reindex-cancel").addEventListener("click", closeReindexModal);
$("#reindex-backdrop").addEventListener("click", (e) => {
    if (e.target.id === "reindex-backdrop") closeReindexModal();
});
$("#reindex-start").addEventListener("click", async () => {
    const states = _reindexSelectedStates();
    if (Array.isArray(states) && states.length === 0) return;
    closeReindexModal();
    try {
        const r = await api.reindexFolder(getSelectedFolderId(), getSelectedRelDir(), states);
        if (r.scheduled === 0) alert("No files matched the selected scope.");
    } catch (err) {
        alert(err.message);
    }
});

$("#btn-remove").addEventListener("click", async () => {
    if (await deleteMultiSelection()) return;
    const folderId = getSelectedFolderId();
    if (!folderId) return;
    const folder = folders.get().find((f) => f.id === folderId);
    if (!folder) return;

    const fileId = getSelectedFileId();
    const relDir = getSelectedRelDir();

    try {
        if (fileId) {
            // Delete a single file.
            const fileObj = files.get().find((f) => f.id === fileId);
            const name = fileObj ? fileObj.rel_path.split("/").pop() : `file #${fileId}`;
            if (!await confirmRemoval({
                title: "Delete file",
                body: `Delete "${name}"?`,
            })) return;
            await api.deleteFile(folderId, fileId);
            // Remove from files store immediately; WS event will confirm.
            files.update((list) => list.filter((f) => f.id !== fileId));
            setSelection(folderId, relDir);
            scheduleFullRender();
        } else if (relDir) {
            // Delete a subdirectory.
            const dirName = relDir.split("/").pop();
            if (!await confirmRemoval({
                title: "Delete folder",
                body: `Delete folder "${dirName}" and all its contents?`,
            })) return;
            await api.deleteSubdir(folderId, relDir);
            // Remove dir and all its children from ghost dirs, files store.
            removeGhostDir(folderId, relDir);
            const prefix = relDir.endsWith("/") ? relDir : relDir + "/";
            files.update((list) => list.filter(
                (f) => f.folder_id !== folderId || (f.rel_path !== relDir && !f.rel_path.startsWith(prefix))
            ));
            // The deleted directory is normally the open one: go up to
            // its parent (replacing the history entry for the gone dir).
            const loc = getLocation();
            if (loc.folderId === folderId && (loc.relDir === relDir || loc.relDir.startsWith(prefix))) {
                const slash = relDir.lastIndexOf("/");
                openLocation(folderId, slash >= 0 ? relDir.slice(0, slash) : "", { history: "replace" });
            } else {
                setSelection(folderId, "");
                scheduleFullRender();
            }
        } else {
            // Delete the top-level folder.
            if (!await confirmRemoval({
                title: "Delete folder",
                body: `Delete folder "${folder.display_name}"?`,
                detail: "The folder and all its files will be permanently "
                    + "removed from disk. This cannot be undone.",
            })) return;
            await api.deleteFolder(folderId);
            openLocation(null, "", { history: "replace" });
        }
    } catch (err) {
        alert(err.message);
    }
});

$("#btn-rename").addEventListener("click", () => {
    const folder = folders.get().find((f) => f.id === getSelectedFolderId());
    if (!folder) return;
    const t = currentTargets();
    if (t && t.items.length === 1) {
        openItemRename(t.folder, t.items[0]);
        return;
    }
    openRenameModal(folder);
});

$("#btn-retry-all").addEventListener("click", async () => {
    try {
        const r = await api.retryAllFailed();
        if (r.retried === 0) alert("No failed jobs to retry");
    } catch (err) { alert(err.message); }
});
$("#btn-clear-failed").addEventListener("click", async () => {
    if (!confirm("Permanently delete all failed-job records?")) return;
    try {
        await api.cleanupFailedJobs();
        jobs.set(await api.recentJobs());
    } catch (err) { alert(err.message); }
});
$("#btn-kill-all").addEventListener("click", async () => {
    if (!confirm("Stop the running job and discard everything queued?")) return;
    try {
        const r = await api.cancelAllJobs();
        if (r.cancelled_queued === 0 && r.killed_running === 0) {
            alert("No running or queued jobs to kill");
        }
        // Refresh the panel so the user sees queued rows flip to done.
        jobs.set(await api.recentJobs());
    } catch (err) { alert(err.message); }
});
