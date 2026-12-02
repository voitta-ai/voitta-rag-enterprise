// Per-key MCP file access: switch + the folders the key may modify.
//
// Opened from the "File access (MCP)" cell of a key row in Settings → API
// keys. Saving PATCHes /api/auth/keys/{id}/file-access; the server's
// keys.snapshot push then re-renders every open settings table.
//
// Choosable folders: regular folders the user can write (owned, or shared
// to them as admin) — the same rule the server applies. Folders already
// enabled but no longer writable (sharing revoked, became synced) are
// listed separately so the user can see and drop them.

import { api } from "../api.js";
import { folders, me } from "../store.js";

const $ = (sel) => document.querySelector(sel);

let _key = null;

const isWritableRegular = (f) =>
    !!f.writable && (f.sync_source_kind || "regular") === "regular";

// The pill shown in the key row.
export function fileAccessCell(key) {
    const btn = document.createElement("button");
    const n = (key.mcp_folders || []).length;
    btn.className = `kfa-pill${key.mcp_file_access ? " on" : ""}`;
    btn.textContent = key.mcp_file_access ? `On · ${n} folder${n === 1 ? "" : "s"}` : "Off";
    const acting = !!me.get()?.acting_as_user_id;
    btn.disabled = acting;
    btn.title = acting
        ? "Stop viewing as another user to change API key settings"
        : "Choose whether this key may manage files over MCP, and where";
    btn.addEventListener("click", () => openKeyFileAccess(key));
    return btn;
}

export function openKeyFileAccess(key) {
    _key = key;
    $("#kfa-title").textContent = `File access — ${key.name}`;
    $("#kfa-enabled").checked = !!key.mcp_file_access;
    $("#kfa-error").hidden = true;

    const enabled = new Set((key.mcp_folders || []).map((f) => f.id));
    const choosable = folders.get()
        .filter(isWritableRegular)
        .sort((a, b) => a.display_name.localeCompare(b.display_name));
    const list = $("#kfa-folders");
    list.replaceChildren(...choosable.map((f) => {
        const label = document.createElement("label");
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.value = String(f.id);
        cb.checked = enabled.has(f.id);
        label.append(cb, document.createTextNode(f.display_name));
        return label;
    }));
    $("#kfa-none").hidden = choosable.length > 0;

    // Enabled earlier, not writable any more: shown, dropped on save.
    const stale = (key.mcp_folders || []).filter((f) => !f.eligible || !choosable.some((c) => c.id === f.id));
    const staleEl = $("#kfa-stale");
    staleEl.hidden = !stale.length;
    staleEl.textContent = stale.length
        ? `No longer writable, will be removed on save: ${stale.map((f) => f.display_name).join(", ")}`
        : "";

    syncDisabled();
    $("#kfa-backdrop").hidden = false;
}

function syncDisabled() {
    $("#kfa-folders").classList.toggle("disabled", !$("#kfa-enabled").checked);
}

function close() {
    $("#kfa-backdrop").hidden = true;
    _key = null;
}

async function save() {
    if (!_key) return;
    const folderIds = [...$("#kfa-folders").querySelectorAll("input:checked")].map((cb) => Number(cb.value));
    const enabled = $("#kfa-enabled").checked;
    const btn = $("#kfa-save");
    btn.disabled = true;
    try {
        await api.setKeyFileAccess(_key.id, { enabled, folder_ids: folderIds });
        close(); // keys.snapshot re-renders the table
    } catch (err) {
        const el = $("#kfa-error");
        el.textContent = err.detail || err.message;
        el.hidden = false;
    } finally {
        btn.disabled = false;
    }
}

$("#kfa-enabled").addEventListener("change", syncDisabled);
$("#kfa-save").addEventListener("click", save);
$("#kfa-cancel").addEventListener("click", close);
$("#kfa-close").addEventListener("click", close);
$("#kfa-backdrop").addEventListener("click", (e) => {
    if (e.target.id === "kfa-backdrop") close();
});
