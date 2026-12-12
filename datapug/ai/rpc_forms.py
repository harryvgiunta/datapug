"""Safe semantic parser and validator for OMP extension_ui_request frames.

Parses OMP's HTML <form> payloads strictly with stdlib html.parser — zero
script execution, zero remote resource loading, and client-side constraint
validation matching docs/rpc.md before sending extension_ui_response.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
import math
import re
from typing import Any
from urllib.parse import urlsplit

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_IGNORED_TAGS = frozenset({"script", "style", "iframe", "object", "embed", "noscript", "svg"})
_UNSUPPORTED_INPUT_TYPES = frozenset({"file", "image", "color", "date", "datetime-local", "month", "time", "week"})


@dataclass(frozen=True)
class FormOption:
    value: str
    label: str
    description: str = ""
    selected: bool = False
    disabled: bool = False


@dataclass(frozen=True)
class FormField:
    name: str
    kind: str  # "radio" | "checkbox" | "select" | "text" | "textarea" | "number" | "email" | "url" | "password"
    label: str
    description: str = ""
    options: tuple[FormOption, ...] = ()
    value: str = ""
    placeholder: str = ""
    required: bool = False
    multiple: bool = False
    allow_other: bool = False
    secret: bool = False
    min_value: float | None = None
    max_value: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str = ""
    disabled: bool = False


@dataclass(frozen=True)
class ParsedForm:
    title: str
    fields: tuple[FormField, ...]
    hidden_values: dict[str, str] = field(default_factory=dict)
    unsupported_reason: str = ""

    @property
    def supported(self) -> bool:
        return not self.unsupported_reason and bool(self.fields)


@dataclass(frozen=True)
class RpcUIRequest:
    id: str
    method: str  # "form" | "select" | "confirm" | "input" | "editor" | "ask" | "cancel" | presentation
    title: str = ""
    message: str = ""
    placeholder: str = ""
    secret: bool = False
    approval: bool = False
    options: tuple[FormOption, ...] = ()
    initial_index: int = 0
    selection_marker: str = ""
    checked_indices: tuple[int, ...] = ()
    form: ParsedForm | None = None
    questions: tuple[dict[str, Any], ...] = ()
    target_id: str = ""
    timeout_ms: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def _float_attr(attrs: dict[str, str | None], key: str) -> float | None:
    raw = attrs.get(key)
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw.strip())
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _int_attr(attrs: dict[str, str | None], key: str) -> int | None:
    raw = attrs.get(key)
    if raw is None or not raw.strip():
        return None
    try:
        val = int(raw.strip())
        return val if val >= 0 else None
    except ValueError:
        return None


class _MutableField:
    def __init__(
        self,
        *,
        name: str,
        kind: str,
        label: str,
        description: str = "",
        value: str = "",
        placeholder: str = "",
        required: bool = False,
        multiple: bool = False,
        secret: bool = False,
        min_value: float | None = None,
        max_value: float | None = None,
        min_length: int | None = None,
        max_length: int | None = None,
        pattern: str = "",
        disabled: bool = False,
    ) -> None:
        self.name = name
        self.kind = kind
        self.label = label
        self.description = description
        self.value = value
        self.placeholder = placeholder
        self.required = required
        self.multiple = multiple
        self.secret = secret
        self.min_value = min_value
        self.max_value = max_value
        self.min_length = min_length
        self.max_length = max_length
        self.pattern = pattern
        self.disabled = disabled
        self.options: list[FormOption] = []


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._ignore_depth = 0
        self.title = ""
        self.unsupported_reason = ""
        self.hidden_values: dict[str, str] = {}
        self.fields: list[_MutableField] = []
        self._groups: dict[tuple[str, str], _MutableField] = {}
        self._fieldset_legend = ""
        self._fieldset_desc = ""
        self._in_legend = False
        self._legend_buf: list[str] = []
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._in_p = False
        self._p_buf: list[str] = []
        self._in_label = False
        self._label_for = ""
        self._label_buf: list[str] = []
        self._label_target: tuple[_MutableField, int | None] | None = None
        self._labels_by_id: dict[str, str] = {}
        self._in_select: _MutableField | None = None
        self._in_option_attrs: dict[str, str | None] | None = None
        self._option_buf: list[str] = []
        self._in_textarea: _MutableField | None = None
        self._textarea_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _IGNORED_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return
        attr_map = {k.lower(): v for k, v in attrs}
        if tag in {"h1", "h2", "h3"}:
            self._in_heading = True
            self._heading_buf.clear()
        elif tag == "fieldset":
            self._fieldset_legend = ""
            self._fieldset_desc = ""
        elif tag == "legend":
            self._in_legend = True
            self._legend_buf.clear()
        elif tag == "p":
            self._in_p = True
            self._p_buf.clear()
        elif tag == "label":
            self._in_label = True
            self._label_for = (attr_map.get("for") or "").strip()
            self._label_buf.clear()
            self._label_target = None
        elif tag == "input":
            self._handle_input(attr_map)
        elif tag == "select":
            name = (attr_map.get("name") or "").strip()
            if not name:
                return
            lbl = self._labels_by_id.get((attr_map.get("id") or "").strip(), "") or self._fieldset_legend or name
            fld = _MutableField(
                name=name,
                kind="select",
                label=lbl,
                description=self._fieldset_desc,
                required="required" in attr_map,
                multiple="multiple" in attr_map,
                disabled="disabled" in attr_map,
            )
            self.fields.append(fld)
            self._in_select = fld
            if self._in_label:
                self._label_target = (fld, None)
        elif tag == "option" and self._in_select is not None:
            self._in_option_attrs = attr_map
            self._option_buf.clear()
        elif tag == "textarea":
            name = (attr_map.get("name") or "").strip()
            if not name:
                return
            lbl = self._labels_by_id.get((attr_map.get("id") or "").strip(), "") or self._fieldset_legend or name
            fld = _MutableField(
                name=name,
                kind="textarea",
                label=lbl,
                description=self._fieldset_desc,
                placeholder=(attr_map.get("placeholder") or "").strip(),
                required="required" in attr_map,
                min_length=_int_attr(attr_map, "minlength"),
                max_length=_int_attr(attr_map, "maxlength"),
                disabled="disabled" in attr_map,
            )
            self.fields.append(fld)
            self._in_textarea = fld
            self._textarea_buf.clear()
            if self._in_label:
                self._label_target = (fld, None)

    def _handle_input(self, attrs: dict[str, str | None]) -> None:
        itype = (attrs.get("type") or "text").strip().lower()
        name = (attrs.get("name") or "").strip()
        if itype in {"submit", "button", "reset"}:
            return
        if itype in _UNSUPPORTED_INPUT_TYPES:
            self.unsupported_reason = f"Unsupported form input type: {itype}"
            return
        if not name:
            return
        value = attrs.get("value") or ""
        if itype == "hidden":
            self.hidden_values[name] = value
            return
        if itype in {"radio", "checkbox"}:
            key = (itype, name)
            group = self._groups.get(key)
            if group is None:
                group = _MutableField(
                    name=name,
                    kind=itype,
                    label=self._fieldset_legend or name,
                    description=self._fieldset_desc,
                    required="required" in attrs,
                    multiple=(itype == "checkbox"),
                    disabled="disabled" in attrs,
                )
                self._groups[key] = group
                self.fields.append(group)
            else:
                if "required" in attrs:
                    group.required = True
            opt_val = value if value or itype == "radio" else "on"
            opt = FormOption(
                value=opt_val,
                label=opt_val,
                selected="checked" in attrs,
                disabled="disabled" in attrs,
            )
            group.options.append(opt)
            if self._in_label:
                self._label_target = (group, len(group.options) - 1)
            return
        kind = {
            "text": "text", "search": "text", "tel": "text",
            "password": "password", "number": "number", "range": "number",
            "email": "email", "url": "url",
        }.get(itype, "text")
        input_id = (attrs.get("id") or "").strip()
        lbl = self._labels_by_id.get(input_id, "") or self._fieldset_legend or name
        fld = _MutableField(
            name=name,
            kind=kind,
            label=lbl,
            description=self._fieldset_desc,
            value=value,
            placeholder=(attrs.get("placeholder") or "").strip(),
            required="required" in attrs,
            secret=(itype == "password"),
            min_value=_float_attr(attrs, "min"),
            max_value=_float_attr(attrs, "max"),
            min_length=_int_attr(attrs, "minlength"),
            max_length=_int_attr(attrs, "maxlength"),
            pattern=(attrs.get("pattern") or "").strip(),
            disabled="disabled" in attrs,
        )
        self.fields.append(fld)
        if self._in_label:
            self._label_target = (fld, None)

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0:
            return
        if self._in_heading:
            self._heading_buf.append(data)
        if self._in_legend:
            self._legend_buf.append(data)
        if self._in_p:
            self._p_buf.append(data)
        if self._in_label:
            self._label_buf.append(data)
        if self._in_option_attrs is not None:
            self._option_buf.append(data)
        if self._in_textarea is not None:
            self._textarea_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _IGNORED_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return
        if tag in {"h1", "h2", "h3"} and self._in_heading:
            text = " ".join("".join(self._heading_buf).split())
            if text and not self.title:
                self.title = text
            self._in_heading = False
        elif tag == "legend" and self._in_legend:
            self._fieldset_legend = " ".join("".join(self._legend_buf).split())
            self._in_legend = False
        elif tag == "p" and self._in_p:
            text = " ".join("".join(self._p_buf).split())
            if text:
                self._fieldset_desc = (self._fieldset_desc + "\n" + text).strip() if self._fieldset_desc else text
            self._in_p = False
        elif tag == "fieldset":
            self._fieldset_legend = ""
            self._fieldset_desc = ""
        elif tag == "label" and self._in_label:
            text = " ".join("".join(self._label_buf).split())
            if self._label_for and text:
                self._labels_by_id[self._label_for] = text
            if self._label_target is not None and text:
                fld, opt_idx = self._label_target
                if opt_idx is not None and 0 <= opt_idx < len(fld.options):
                    old = fld.options[opt_idx]
                    label, desc = _split_option_label(text)
                    fld.options[opt_idx] = FormOption(
                        value=old.value,
                        label=label or old.label,
                        description=desc,
                        selected=old.selected,
                        disabled=old.disabled,
                    )
                elif opt_idx is None:
                    fld.label = text
            self._in_label = False
            self._label_for = ""
            self._label_target = None
        elif tag == "option" and self._in_select is not None and self._in_option_attrs is not None:
            text = " ".join("".join(self._option_buf).split())
            val = self._in_option_attrs.get("value")
            opt_value = val if val is not None else text
            label, desc = _split_option_label(text or opt_value)
            self._in_select.options.append(
                FormOption(
                    value=opt_value,
                    label=label or opt_value,
                    description=desc,
                    selected="selected" in self._in_option_attrs,
                    disabled="disabled" in self._in_option_attrs,
                )
            )
            self._in_option_attrs = None
        elif tag == "select":
            self._in_select = None
        elif tag == "textarea" and self._in_textarea is not None:
            self._in_textarea.value = "".join(self._textarea_buf)
            self._in_textarea = None


def _split_option_label(text: str) -> tuple[str, str]:
    for sep in (" — ", " - "):
        if sep in text:
            head, _, tail = text.partition(sep)
            return head.strip(), tail.strip()
    return text.strip(), ""


def parse_rpc_form(html: str) -> ParsedForm:
    """Parse an OMP extension_ui_request HTML form safely into semantic fields."""
    if not isinstance(html, str) or not html.strip():
        return ParsedForm("", (), {}, "Empty form payload.")
    if len(html) > 512_000:
        return ParsedForm("", (), {}, "Form payload exceeded size limit.")
    parser = _FormParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return ParsedForm("", (), {}, "Malformed HTML form.")
    if parser.unsupported_reason:
        return ParsedForm(parser.title, (), dict(parser.hidden_values), parser.unsupported_reason)
    fields: list[FormField] = []
    for item in parser.fields:
        allow_other = False
        if item.kind in {"radio", "checkbox"} and len(item.options) >= 2:
            has_other = any(
                opt.label.strip().casefold() == "other" or opt.value.strip().casefold() == "other"
                for opt in item.options
            )
            allow_other = not has_other
        fields.append(
            FormField(
                name=item.name,
                kind=item.kind,
                label=item.label,
                description=item.description,
                options=tuple(item.options),
                value=item.value,
                placeholder=item.placeholder,
                required=item.required,
                multiple=item.multiple and (item.kind == "select" or len(item.options) >= 2),
                allow_other=allow_other,
                secret=item.secret,
                min_value=item.min_value,
                max_value=item.max_value,
                min_length=item.min_length,
                max_length=item.max_length,
                pattern=item.pattern,
                disabled=item.disabled,
            )
        )
    if not fields:
        return ParsedForm(parser.title, (), dict(parser.hidden_values), "No supported interactive controls found.")
    return ParsedForm(
        title=parser.title,
        fields=tuple(fields),
        hidden_values=dict(parser.hidden_values),
    )


def validate_and_encode_form(
    form: ParsedForm, raw_answers: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate user answers against HTML constraints and build OMP form `data`."""
    if not form.supported:
        return None, form.unsupported_reason or "Unsupported form."
    data: dict[str, Any] = dict(form.hidden_values)
    for fld in form.fields:
        if fld.disabled:
            continue
        raw = raw_answers.get(fld.name)
        if fld.kind == "radio" or (fld.kind == "select" and not fld.multiple):
            val = raw.strip() if isinstance(raw, str) else ""
            if not val:
                if fld.required:
                    return None, f"Please select an option for '{fld.label}'."
                continue
            enabled_values = {opt.value for opt in fld.options if not opt.disabled}
            if val not in enabled_values:
                if not fld.allow_other:
                    return None, f"Invalid selection for '{fld.label}'."
                if len(val) > 2000:
                    return None, f"Custom answer for '{fld.label}' must be at most 2,000 characters."
            data[fld.name] = val
        elif fld.kind == "checkbox" or (fld.kind == "select" and fld.multiple):
            if len(fld.options) == 1 and fld.kind == "checkbox":
                checked = bool(raw)
                if not checked:
                    if fld.required:
                        return None, f"Please check '{fld.label}'."
                    continue
                data[fld.name] = fld.options[0].value
                continue
            items = list(raw) if isinstance(raw, (list, tuple)) else ([raw] if isinstance(raw, str) and raw else [])
            cleaned: list[str] = []
            seen: set[str] = set()
            enabled_values = {opt.value for opt in fld.options if not opt.disabled}
            other_count = 0
            for item in items:
                s = str(item).strip()
                if not s or s in seen:
                    continue
                if s not in enabled_values:
                    if not fld.allow_other or other_count >= 1:
                        return None, f"Invalid selection for '{fld.label}'."
                    if len(s) > 2000:
                        return None, f"Custom answer for '{fld.label}' must be at most 2,000 characters."
                    other_count += 1
                seen.add(s)
                cleaned.append(s)
            if fld.required and not cleaned:
                return None, f"Please select at least one option for '{fld.label}'."
            data[fld.name] = cleaned
        elif fld.kind == "number":
            text = str(raw).strip() if raw is not None else ""
            if not text:
                if fld.required:
                    return None, f"Please enter a number for '{fld.label}'."
                continue
            try:
                num = float(text)
                if not math.isfinite(num):
                    raise ValueError
            except ValueError:
                return None, f"'{fld.label}' must be a valid number."
            if fld.min_value is not None and num < fld.min_value:
                return None, f"'{fld.label}' must be at least {fld.min_value:g}."
            if fld.max_value is not None and num > fld.max_value:
                return None, f"'{fld.label}' must be at most {fld.max_value:g}."
            data[fld.name] = int(num) if num.is_integer() and "." not in text else num
        else:
            text = str(raw) if raw is not None else ""
            stripped = text.strip()
            if fld.required and not stripped:
                return None, f"Please enter a value for '{fld.label}'."
            if stripped:
                if fld.min_length is not None and len(text) < fld.min_length:
                    return None, f"'{fld.label}' must be at least {fld.min_length} characters."
                if fld.max_length is not None and len(text) > fld.max_length:
                    return None, f"'{fld.label}' must be at most {fld.max_length} characters."
                if fld.kind == "email" and not _EMAIL_RE.fullmatch(stripped):
                    return None, f"'{fld.label}' must be a valid email address."
                if fld.kind == "url":
                    parts = urlsplit(stripped)
                    if parts.scheme not in {"http", "https"} or not parts.netloc:
                        return None, f"'{fld.label}' must be a valid HTTP(S) URL."
                if fld.pattern:
                    try:
                        if re.fullmatch(fld.pattern, text) is None:
                            return None, f"'{fld.label}' does not match the required format."
                    except re.error:
                        pass  # Per docs/rpc.md L1465: ignore invalid regex patterns.
            data[fld.name] = text
    return data, None


def build_ui_request(frame: dict[str, Any]) -> RpcUIRequest:
    """Normalize an inbound OMP extension_ui_request frame into a typed RpcUIRequest."""
    req_id = str(frame.get("id") or "")
    method = str(frame.get("method") or "")
    timeout = frame.get("timeout")
    timeout_ms = timeout if type(timeout) is int and timeout > 0 else None
    if method == "cancel":
        return RpcUIRequest(id=req_id, method="cancel", target_id=str(frame.get("targetId") or ""), raw=frame)
    if method == "form":
        parsed = parse_rpc_form(str(frame.get("html") or ""))
        return RpcUIRequest(
            id=req_id,
            method="form",
            title=parsed.title or str(frame.get("title") or "Question"),
            form=parsed,
            timeout_ms=timeout_ms,
            raw=frame,
        )
    if method == "select":
        opts_val = frame.get("options")
        raw_opts: list[Any] = opts_val if isinstance(opts_val, list) else []
        details_val = frame.get("optionDetails")
        raw_details: list[Any] = details_val if isinstance(details_val, list) else []
        options: list[FormOption] = []
        checked_val = frame.get("checkedIndices")
        checked = {i for i in (checked_val if isinstance(checked_val, list) else []) if type(i) is int}
        for idx, opt in enumerate(raw_opts):
            desc = ""
            if idx < len(raw_details) and isinstance(raw_details[idx], dict):
                desc = str(raw_details[idx].get("description") or "")
            if isinstance(opt, dict):
                val = str(opt.get("value") if opt.get("value") is not None else opt.get("label") or "")
                lbl = str(opt.get("label") if opt.get("label") is not None else val)
                desc = str(opt.get("description") or desc)
                options.append(FormOption(value=val, label=lbl, description=desc, selected=(idx in checked)))
            else:
                label = str(opt)
                options.append(FormOption(value=label, label=label, description=desc, selected=(idx in checked)))
        init_idx = frame.get("initialIndex")
        return RpcUIRequest(
            id=req_id,
            method="select",
            title=str(frame.get("title") or "Select"),
            message=str(frame.get("message") or ""),
            approval=bool(frame.get("approval") is True),
            options=tuple(options),
            initial_index=init_idx if type(init_idx) is int and 0 <= init_idx < len(options) else 0,
            selection_marker=str(frame.get("selectionMarker") or ""),
            checked_indices=tuple(sorted(checked)),
            timeout_ms=timeout_ms,
            raw=frame,
        )
    if method == "confirm":
        return RpcUIRequest(
            id=req_id,
            method="confirm",
            title=str(frame.get("title") or "Confirm"),
            message=str(frame.get("message") or ""),
            approval=bool(frame.get("approval") is True),
            timeout_ms=timeout_ms,
            raw=frame,
        )
    if method in {"input", "editor"}:
        return RpcUIRequest(
            id=req_id,
            method=method,
            title=str(frame.get("title") or "Input"),
            message=str(frame.get("prefill") or frame.get("message") or ""),
            placeholder=str(frame.get("placeholder") or ""),
            secret=bool(frame.get("secret") is True),
            timeout_ms=timeout_ms,
            raw=frame,
        )
    if method == "ask":
        qs_val = frame.get("questions")
        qs: list[Any] = qs_val if isinstance(qs_val, list) else []
        return RpcUIRequest(
            id=req_id,
            method="ask",
            title=str(frame.get("title") or "Questions"),
            questions=tuple(q for q in qs if isinstance(q, dict)),
            timeout_ms=timeout_ms,
            raw=frame,
        )
    return RpcUIRequest(
        id=req_id,
        method=method,
        title=str(frame.get("title") or ""),
        message=str(frame.get("message") or frame.get("text") or ""),
        raw=frame,
    )
