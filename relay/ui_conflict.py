"""Static module for copying one saved value into the current draft."""

CONFLICT_SCRIPT = r"""
for (const row of document.querySelectorAll("#comparison [data-field]")) {
    const field = document.getElementById(row.dataset.field);
    const label = "“" + row.querySelector(".label").textContent + "”";
    const saved = row.querySelector(".saved").textContent;
    const actions = document.createElement("div");
    actions.className = "field-choice";
    row.append(actions);

    // A CLI handoff may contain line breaks that a single-line input would drop.
    if (field.type === "text" && saved.includes("\n")) {
        actions.textContent = "此项含有换行，无法原样填入单行草稿，请手动核对。";
        continue;
    }
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button secondary";
    button.setAttribute("aria-controls", field.id);
    const status = document.createElement("span");
    status.setAttribute("role", "status");
    actions.append(button, status);

    let previous = null;
    function update() {
        actions.hidden = previous === null && field.value === saved;
        if (previous !== null) button.textContent = (saved ? "撤销填入" : "撤销清空") + label;
        else button.textContent = saved ? "将" + label + "填入草稿" : "清空草稿中的" + label;
    }
    field.addEventListener("input", () => {
        // Manual changes supersede this field's undo, never another field's.
        if (field.value !== saved) previous = null;
        status.textContent = "";
        update();
    });
    button.addEventListener("click", () => {
        const undo = previous !== null;
        const value = undo ? previous : saved;
        previous = undo ? null : field.value;
        field.value = value;
        field.dispatchEvent(new Event("input", {bubbles: true}));
        const action = undo ? "已恢复" : saved ? "已填入" : "已清空";
        status.textContent = action + label + "，未提交。";
    });
    update();
}
"""
