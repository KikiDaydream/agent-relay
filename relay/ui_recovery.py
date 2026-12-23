"""Keyboard navigation on returned handoff drafts."""

from html import escape


def field_errors(draft: dict, labels: dict) -> dict[str, str]:
    errors = {}
    for key, label in labels.items():
        required = key in ("goal", "next")
        value = draft[key].strip() if required else draft[key]
        limit = 4000 if required else 8000
        if required and not value:
            errors[key] = f"请填写{label}，不能只含空白"
        elif len(value) > limit:
            errors[key] = f"请将{label}缩短到 {limit} 字以内"
    return errors


def notice(message: str, errors: dict[str, str] | None, *, comparison: bool = False) -> str:
    links = [f'<a id="error-{key}" href="#{key}">{escape(text)}</a>' for key, text in (errors or {}).items()]
    if comparison:
        links.append('<a href="#saved-heading">核对已保存内容</a>')
    if not errors:
        links.append('<a href="#goal">继续编辑草稿</a>')
    return (
        '<div class="notice recovery">'
        '<div id="save-error" role="alert" aria-live="off" tabindex="-1" aria-labelledby="save-message">'
        f'<span id="save-message">{escape(message)}</span></div>'
        f'<div class="actions">{"".join(links)}</div></div>'
    )


def edit_links(labels: dict) -> str:
    links = "".join(f'<a href="#{key}">编辑{label}</a>' for key, label in labels.items())
    return f'<nav class="actions recovery" aria-label="返回草稿">{links}</nav>'


# The form script runs after the server notice and editor. Keep the notice
# static: focus conveys the message without a second live announcement.
SCRIPT = """
const notice = document.getElementById("save-error");
if (notice) {
    for (const field of form.querySelectorAll('[aria-invalid="true"]')) {
        field.addEventListener("input", () => {
            field.removeAttribute("aria-invalid");
            field.removeAttribute("aria-describedby");
        }, {once: true});
    }
    const navigation = performance.getEntriesByType("navigation")[0];
    if (navigation?.type === "navigate" && !location.hash && document.activeElement === document.body) {
        notice.focus();
    }
}
"""
