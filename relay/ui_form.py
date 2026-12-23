"""Static script for the editable page, covered by its CSP hash."""

FORM_SCRIPT = r"""
const form = document.querySelector("form");
const warning = document.getElementById("size-error");
const unsaved = document.getElementById("unsaved");
const fields = Array.from(form.querySelectorAll("input:not([type=hidden]), textarea"));
// Error and conflict pages put the draft in the controls. Compare with the
// saved handoff instead, or keep guarding if it could not be read.
const saved = form.hasAttribute("data-saved") ? JSON.parse(form.dataset.saved)
    : Object.fromEntries(fields.map(field => [field.name, field.value]));
let submission = null;

function confirmLeave(event) {
    // Only the native save navigation gets a pass. A cancelled submit or a
    // second attempt to leave the same document must still protect the draft.
    const saving = submission && !submission.defaultPrevented;
    submission = null;
    if (saving) return;
    event.preventDefault();
    event.returnValue = true;
}

function updateDraft() {
    submission = null;
    const dirty = !saved || fields.some(field => {
        const value = saved[field.name];
        return typeof value !== "string" || field.value !== value.replace(/\r\n?/g, "\n");
    });
    unsaved.hidden = !dirty;
    if (dirty) window.addEventListener("beforeunload", confirmLeave);
    else window.removeEventListener("beforeunload", confirmLeave);
}

window.addEventListener("pageshow", updateDraft);
form.addEventListener("input", () => {
    warning.hidden = true;
    updateDraft();
});
updateDraft();

form.addEventListener("submit", event => {
    // Native form submission converts textarea line breaks to CRLF before encoding.
    const params = new URLSearchParams();
    for (const [key, value] of new FormData(form)) {
        if (key !== "revision") params.append(key, value.replace(/\r\n?|\n/g, "\r\n"));
    }
    const size = params.toString().length;
    const limit = Number(form.dataset.limit);
    if (size > limit) {
        event.preventDefault();
        warning.textContent = "表单编码后为 " + size + " 字节，超过 " + limit + " 字节。请精简内容后再保存。";
        warning.hidden = false;
        warning.scrollIntoView({block: "nearest"});
    } else if (event.isTrusted) {
        submission = event;
    }
});
"""
