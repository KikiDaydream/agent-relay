"""Static script for the editable page, covered by its CSP hash."""

FORM_SCRIPT = r"""
const form = document.querySelector("form");
const warning = document.getElementById("size-error");
const unsaved = document.getElementById("unsaved");
const fields = Array.from(form.querySelectorAll("input:not([type=hidden]), textarea"));
// Error and conflict pages put the draft in the controls. An unreadable
// comparison must not disable either the leave guard or the size check.
function savedFields() {
    if (!form.hasAttribute("data-saved")) {
        return Object.fromEntries(fields.map(field => [field.name, field.value]));
    }
    try {
        return JSON.parse(form.dataset.saved);
    } catch {
        return null;
    }
}
const saved = savedFields();

// A submit can target another tab or a download. Only a POST navigation of
// this window can exempt a save, never the submit event on its own.
let saveNavigation = null;
window.navigation?.addEventListener("navigate", event => {
    const source = event.sourceElement;
    const fromEditor = source === form || source?.form === form;
    saveNavigation = event.isTrusted && fromEditor && event.formData
        && event.destination.url === form.action ? event : null;
});
for (const type of ["navigatesuccess", "navigateerror"]) {
    window.navigation?.addEventListener(type, () => { saveNavigation = null; });
}

function confirmLeave(event) {
    const save = saveNavigation;
    saveNavigation = null;
    if (save && !save.defaultPrevented && !save.signal.aborted) return;
    event.preventDefault();
    event.returnValue = true;
}

function updateDraft() {
    saveNavigation = null;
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
    }
});
"""
