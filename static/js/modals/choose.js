// Small "pick one" dialog — used for upload and move conflicts.
//
// ``chooseOption({title, body, options})`` resolves to the chosen option's
// ``value``, or null when dismissed (×, backdrop, Escape, Cancel). The
// buttons are rebuilt per call; the primary one takes focus.

const $ = (sel) => document.querySelector(sel);

let _resolve = null;

function settle(value) {
    $("#choose-backdrop").hidden = true;
    const r = _resolve;
    _resolve = null;
    if (r) r(value);
}

export function chooseOption({ title, body, options }) {
    if (_resolve) settle(null);
    $("#choose-title").textContent = title;
    $("#choose-body").textContent = body;
    const actions = $("#choose-actions");
    const buttons = options.map((o) => {
        const b = document.createElement("button");
        b.className = `btn ${o.primary ? "btn-primary" : "btn-secondary"}`;
        b.textContent = o.label;
        b.addEventListener("click", () => settle(o.value));
        return b;
    });
    const cancel = document.createElement("button");
    cancel.className = "btn btn-secondary";
    cancel.textContent = "Cancel";
    cancel.addEventListener("click", () => settle(null));
    actions.replaceChildren(cancel, ...buttons);
    $("#choose-backdrop").hidden = false;
    (buttons.find((_, i) => options[i].primary) || cancel).focus();
    return new Promise((resolve) => { _resolve = resolve; });
}

$("#choose-close").addEventListener("click", () => settle(null));
$("#choose-backdrop").addEventListener("click", (e) => {
    if (e.target.id === "choose-backdrop") settle(null);
});
document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && _resolve) settle(null);
});
