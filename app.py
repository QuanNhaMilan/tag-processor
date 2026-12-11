# app.py
from collections import deque
from itertools import groupby
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Header, Footer, Static, Button
from textual.containers import Horizontal, VerticalScroll
from textual import on

from processor import (
    expand_tags, evaluate_pending, evaluate_contradictions, build_view, build_pathway,
    load_input_string, add_tags_to_json, add_pending_group_to_json, RICH_COLORS,
    invalidate_config_cache,
)


class TagChip(Static, can_focus=False):
    DEFAULT_CSS = """
    TagChip {
        width: auto;
        height: 1;
    }
    TagChip:hover {
        text-style: reverse;
    }
    TagChip.tag-highlight {
        background: #ffcc00;
        color: black;
        text-style: bold;
    }
    TagChip.tag-highlight:hover {
        text-style: bold;
    }
    TagChip.tag-highlight-cancel {
        background: #d70000;
        color: black;
        text-style: bold;
    }
    TagChip.tag-highlight-cancel:hover {
        text-style: bold;
    }
    """

    def __init__(self, tag_text: str, color: str, underline: bool, needs_space: bool,
                 is_output: bool = True, role: str | None = None):
        style = RICH_COLORS.get(color, "#ffffff")
        style_str = f"u {style}" if underline else style
        safe_text = tag_text.replace("[", "\\[")
        self._normal_markup = f"[{style_str}]{safe_text}[/{style_str}]"
        self._plain_text = safe_text
        self._underline = underline
        super().__init__(self._normal_markup)
        self.copy_text = tag_text
        self.is_output = is_output
        self.role = role if role is not None else ("output" if is_output else "input")
        self._entered_since_highlight = False
        if needs_space:
            self.styles.margin = (0, 0, 0, 1)

    def set_highlighted(self, on: bool, cancel: bool = False) -> None:
        if on:
            if cancel:
                style = "u black" if self._underline else "black"
                self.update(f"[bold {style}]{self._plain_text}[/bold {style}]")
                self.remove_class("tag-highlight")
                self.add_class("tag-highlight-cancel")
            else:
                style = "u black" if self._underline else "black"
                self.update(f"[bold {style}]{self._plain_text}[/bold {style}]")
                self.remove_class("tag-highlight-cancel")
                self.add_class("tag-highlight")
        else:
            self.update(self._normal_markup)
            self.remove_class("tag-highlight")
            self.remove_class("tag-highlight-cancel")
        self._entered_since_highlight = False

    def on_enter(self, event) -> None:
        if self.has_class("tag-highlight") or self.has_class("tag-highlight-cancel"):
            self._entered_since_highlight = True

    def on_leave(self, event) -> None:
        if (self.has_class("tag-highlight") or self.has_class("tag-highlight-cancel")) \
                and self._entered_since_highlight:
            self.app.clear_tag_highlights()

    def on_click(self, event) -> None:
        button = getattr(event, "button", 1)

        if button == 3:  # right click
            self.app.handle_tag_rightclick(self.copy_text, self.role, self)
            return

        if button == 2:  # middle click
            self.app.handle_tag_middleclick(self.copy_text)
            return

        if self.app.isolate_mode:
            self.app._push_undo()
            self.app.dev_ex_set.add(self.copy_text)
            self.app.dev_in_set.discard(self.copy_text)
            self.app.notify(f"Excluded '{self.copy_text}'", title="Excluded", timeout=1.5)
            self.app.refresh_display()
        else:
            self.app.copy_to_clipboard(self.copy_text)
            self.app.notify(f"Copied '{self.copy_text}'", title="Copied", timeout=1.5)


class TagSeparator(Static, can_focus=False):
    DEFAULT_CSS = """
    TagSeparator {
        width: auto;
        height: 1;
    }
    """

    def __init__(self, sep_text: str, color: str, needs_space: bool):
        style = RICH_COLORS.get(color, "#ffffff")
        super().__init__(f"[{style}]{sep_text}[/{style}]")
        if needs_space:
            self.styles.margin = (0, 0, 0, 1)


class PathwayNote(Static, can_focus=False):
    DEFAULT_CSS = """
    PathwayNote {
        width: auto;
        height: 1;
        color: $text-muted;
        margin: 0 0 0 1;
    }
    """

    def __init__(self, text: str):
        super().__init__(f"[italic]{text}[/italic]")


def _hide_underlined_entries(entries):
    kept = [e for e in entries if not e[2]]
    result = []
    for e in kept:
        text = e[0]
        if text in ("/", "|") and (not result or result[-1][0] in ("/", "|")):
            continue
        result.append(e)
    while result and result[-1][0] in ("/", "|"):
        result.pop()
    return result


def _sweep_output_guardians(view, out_ex_set, resolved_pending_groups,
                           auto_out_ex=frozenset(), dev_ex_set=None):
    """Apply final output exclusions and re-inject resolved pending bases."""
    effective_out_ex = set(out_ex_set) | set(auto_out_ex)
    if dev_ex_set:
        # dev_ex acts as a hard pipeline filter; catch any tag injected as a
        # base from a resolved pending group (e.g., `portrait` in `@portrait/@group_photo`).
        effective_out_ex |= set(dev_ex_set)

    colored_output = view["colored_output"]
    final_tags = view["final_tags"]

    if effective_out_ex:
        colored_output = [
            entry for entry in colored_output
            if entry[0] in ("/", "|") or entry[0] not in effective_out_ex
        ]
        final_tags = [
            t for t in final_tags
            if t in ("/", "|") or t not in effective_out_ex
        ]

    if resolved_pending_groups:
        present = {
            t for t, _c, _u, _f in colored_output
            if t not in ("/", "|")
        }
        for bases in resolved_pending_groups.values():
            for t in bases:
                if t in present or t in effective_out_ex:
                    continue
                colored_output.append((t, "violet", False, False))
                final_tags.append(t)
                present.add(t)

    view["colored_output"] = colored_output
    view["final_tags"] = final_tags
    return view


def _sweep_pathway_guardians(pathway, out_ex_set, auto_out_ex=frozenset(), dev_ex_set=None):
    """Filter excluded tags out of pathway graph structures."""
    effective_out_ex = set(out_ex_set) | set(auto_out_ex)
    if dev_ex_set:
        effective_out_ex |= set(dev_ex_set)
    if not effective_out_ex:
        return pathway

    def keep(tag: str) -> bool:
        return tag in ("/", "|") or tag not in effective_out_ex

    new_lines = []
    for line in pathway.get("lines", []):
        kind = line.get("kind")

        if "targets" in line:
            line["targets"] = [t for t in line["targets"] if keep(t[0])]

        if "source_tags" in line:
            line["source_tags"] = [s for s in line["source_tags"] if keep(s[0])]

        if "steps" in line and line["steps"]:
            new_steps = []
            for step in line["steps"]:
                filtered = [s for s in step if keep(s[0])]
                if filtered:
                    new_steps.append(filtered)
            line["steps"] = new_steps
            if not new_steps:
                continue

        if kind == "flagged":
            if not line.get("targets"):
                continue
        elif kind == "combo":
            if not line.get("targets") or not line.get("source_tags"):
                continue
        elif kind == "pending":
            if not line.get("targets") and not line.get("option_groups"):
                continue
        elif kind in ("multi", "implication", "many", "one"):
            if "steps" in line and line["steps"]:
                pass
            elif not line.get("targets"):
                continue

        new_lines.append(line)

    pathway["lines"] = new_lines

    for cg in pathway.get("contradiction_groups", []):
        cg["targets"] = [t for t in cg["targets"] if keep(t[0])]

    pathway["whitelist_untouched"] = [t for t in pathway.get("whitelist_untouched", []) if keep(t)]
    pathway["violet_untouched"] = [t for t in pathway.get("violet_untouched", []) if keep(t)]

    if "implication_from_absence" in pathway:
        pathway["implication_from_absence"] = [
            e for e in pathway["implication_from_absence"]
            if keep(e["tag"])
        ]

    return pathway


def _wrap_tag_entries(entries, width):
    lines = []
    current = []
    current_len = 0
    at_start = True

    for text, color, underline, force_nl in entries:
        is_sep = text in ("/", "|")
        prev_text = current[-1][0] if current else None
        needs_space = not (at_start or is_sep or prev_text in ("/", "|"))
        tag_len = len(text) + (1 if needs_space else 0)

        if current and current_len + tag_len > width:
            lines.append(current)
            current = []
            current_len = 0
            at_start = True
            needs_space = False
            tag_len = len(text)

        current.append((text, color, underline, is_sep, needs_space))
        current_len += tag_len
        at_start = False

        if force_nl:
            lines.append(current)
            current = []
            current_len = 0
            at_start = True

    if current:
        lines.append(current)
    return lines


class TagButton(Button):
    def __init__(self, label: str, tag_data: dict, variant_class: str = "", extra_class: str = ""):
        classes = f"tag-btn {variant_class}"
        if extra_class:
            classes += f" {extra_class}"
        super().__init__(label, classes=classes)
        self.tag_data = tag_data


class InteractiveTagApp(App):
    CSS = """
    Screen {
        background: $surface-darken-3;
    }
    .section-title {
        text-style: bold;
        padding: 0 0 0 1;
        color: #00d7ff;
    }
    .section-title-spaced {
        text-style: bold;
        padding: 1 0 0 1;
        color: #00d7ff;
    }
    .tag-container {
        height: auto;
        width: 100%;
        layout: horizontal;
        padding: 0 1;
        margin-bottom: 1;
        align: left middle;
    }
    .tag-btn {
        margin: 0 1 0 0;
        min-width: 6;
        height: 3;
    }
    .contradiction-orange-btn {
        background: #ff8700;
        color: black;
    }
    .contradiction-red-btn {
        background: #d70000;
        color: black;
    }
    .contradiction-excluded-btn {
        background: $surface-darken-1;
        color: $text-muted;
        text-style: strike;
    }
    .contradiction-neutral-btn {
        background: #444444;
        color: white;
    }
    .pending-btn {
        background: #0087ff;
        color: black;
    }
    .pending-excluded-btn {
        background: $surface-darken-1;
        color: $text-muted;
        text-style: strike;
    }
    .pending-conflict-btn {
        background: #d70000;
        color: white;
        text-style: bold;
    }
    .pending-opt-btn {
        min-width: 0;
        height: 1;
        border: none;
        padding: 0 1;
    }
    .contradiction-opt-btn {
        min-width: 0;
        height: 1;
        border: none;
        padding: 0 1;
    }
    .resolve-checkbox {
        min-width: 3;
        width: 3;
        height: 1;
        border: none;
        padding: 0;
        margin: 0 1 0 0;
        content-align: center middle;
    }
    .resolved-hint {
        width: auto;
        height: 1;
        color: $text-muted;
        content-align: left middle;
        margin: 0 0 0 0;
    }
    .resolve-unchecked-btn {
        background: $surface-darken-2;
        color: $text;
    }
    .resolve-checked-btn {
        background: #00c853;
        color: black;
        text-style: bold;
    }
    .json-staged-btn {
        background: #8a2be2;
        color: white;
    }
    .json-confirm-btn {
        background: #00c853;
        color: black;
        text-style: bold;
    }
    .pending-json-staged-btn {
        background: #0087ff;
        color: black;
    }
    .pending-json-confirm-btn {
        background: #00c853;
        color: black;
        text-style: bold;
    }
    .pending-trigger-staged-btn {
        background: #00bcd4;
        color: black;
    }
    .json-trigger-staged-btn {
        background: #ff69b4;
        color: black;
    }
    .trigger-label {
        width: auto;
        color: #00d7ff;
        height: 3;
        content-align: left middle;
        margin: 0 1 0 0;
    }
    .trigger-hint {
        width: auto;
        color: $text-muted;
        height: 3;
        content-align: left middle;
    }
    .status-box {
        padding: 1;
        color: #00ff87;
    }
    .output-line {
        height: 1;
        width: 100%;
        layout: horizontal;
        padding: 0 1;
    }
    Toast {
        padding: 0 1;
    }
    """

    BINDINGS = [
        Binding("q", "finish", "Finish"),
        Binding("c", "copy_output", "Copy output"),
        Binding("r", "reload_input", "Reload input.txt"),
        Binding("space", "soft_reset", "Soft reset", priority=True),
        Binding("i", "toggle_isolate", "Isolate mode"),
        Binding("t", "toggle_trigger_mode", "Trigger mode"),
        Binding("h", "toggle_hide_underlined", "Hide underlined"),
        Binding("p", "toggle_pathway", "Pathway view"),
        Binding("u", "undo", "Undo"),
        Binding("z", "clear_ex_and_resolve", "Clear out_ex + resolve"),
    ]

    def __init__(self, input_string: str, dev_in: str = "", dev_ex: str = ""):
        super().__init__()
        self.input_string = input_string
        self.dev_in_set = set(dev_in.strip().split())
        self.dev_ex_set = set(dev_ex.strip().split())
        self.out_ex_set: set[str] = set()
        self.isolate_mode = False
        self.hide_underlined = False
        self.pathway_mode = False
        self.json_staging: list[str] = []
        self.pending_staging: list[str] = []
        self.trigger_mode: bool = False
        self.json_trigger_staging: list[str] = []
        self.pending_trigger_staging: list[str] = []
        self._chip_registry: dict[tuple[str, str], list] = {}
        self._fwd_links: dict[str, list[str]] = {}
        self._rev_links: dict[str, list[str]] = {}
        self._cancel_links: dict[str, set[str]] = {}
        self._implication_links: dict[str, list[str]] = {}
        self._highlighted_chips: list = []
        self._undo_stack: deque = deque(maxlen=50)
        self._output_title_widget = None
        self.pending_excluded_options: set[tuple[str, ...]] = set()
        self.pending_forced_options: set[tuple[str, ...]] = set()
        self._trigger_tags: set[str] = set()
        self.resolved_pending_groups: dict[tuple[tuple[str, ...], ...], frozenset[str]] = {}

    def notify(self, message, *, title="", severity="information", timeout=None, markup=True):
        super().notify(message, title="", severity=severity, timeout=1.0, markup=markup)

    def action_finish(self) -> None:
        self.exit()

    def _push_undo(self) -> None:
        self._undo_stack.append((
            self.input_string,
            set(self.dev_in_set),
            set(self.dev_ex_set),
            set(self.out_ex_set),
            list(self.json_staging),
            list(self.pending_staging),
            list(self.json_trigger_staging),
            list(self.pending_trigger_staging),
            set(self.pending_excluded_options),
            set(self.pending_forced_options),
            dict(self.resolved_pending_groups),
        ))

    def action_undo(self) -> None:
        if not self._undo_stack:
            self.notify("Nothing to undo", title="Undo", severity="warning")
            return
        (self.input_string, self.dev_in_set, self.dev_ex_set, self.out_ex_set,
         self.json_staging, self.pending_staging,
         self.json_trigger_staging, self.pending_trigger_staging,
         self.pending_excluded_options,
         self.pending_forced_options,
         self.resolved_pending_groups) = self._undo_stack.pop()
        self.refresh_display()
        self.notify("Undid last action", title="Undo")

    def _compute_pending_group_states(self):
        dev_in_tags = list(self.dev_in_set)
        (config, raw_tags, current_active, _expanded, _implication_depth,
         _combo, _fired) = expand_tags(
            self.input_string, dev_in_tags, exclude_tags=self.dev_ex_set
        )
        (_tm, pending_groups_by_trigger, _bl, _wl, _ul, _gt, _cd,
         _cm, _we, _gc) = config

        current_active -= self.dev_ex_set

        dev_in_str = " ".join(sorted(self.dev_in_set))
        dev_ex_str = " ".join(sorted(self.dev_ex_set))
        view = build_view(self._effective_input_string(), dev_in_str, dev_ex_str,
                          pending_excluded=self.pending_excluded_options,
                          pending_forced=self.pending_forced_options,
                          out_ex=self.out_ex_set)
        output_tags_set = {
            tag for tag, _c, _u, _f in view["colored_output"]
            if tag not in ("/", "|")
        }

        result = {}
        input_set = set(raw_tags)
        for trigger, groups in pending_groups_by_trigger.items():
            if trigger not in current_active and trigger not in input_set:
                continue
            for group in groups:
                group_key = tuple(tuple(opt["base"]) for opt in group["options"])
                if group_key in result:
                    continue
                lit_count = 0
                lit_bases = set()
                for opt in group["options"]:
                    base = opt["base"]
                    if all(t in output_tags_set for t in base):
                        lit_count += 1
                        lit_bases.update(base)
                result[group_key] = (lit_count, frozenset(lit_bases))
        return result

    def _auto_resolve_single_lit_groups(self) -> None:
        states = self._compute_pending_group_states()
        for group_key, (lit_count, lit_bases) in states.items():
            if group_key in self.resolved_pending_groups:
                continue
            if lit_count <= 1:
                self.resolved_pending_groups[group_key] = lit_bases

    def _effective_input_string(self) -> str:
        if not self.resolved_pending_groups:
            return self.input_string
        extra = []
        for bases in self.resolved_pending_groups.values():
            extra.extend(bases)
        if not extra:
            return self.input_string
        base = self.input_string.rstrip()
        if not base:
            return " ".join(extra)
        return base + " " + " ".join(extra)

    def _compute_pending_auto_out_ex(self):
        dev_in_tags = list(self.dev_in_set)
        (config, raw_tags, current_active, _expanded,
         implication_depth, _combo, _fired) = expand_tags(
            self.input_string, dev_in_tags, exclude_tags=self.dev_ex_set
        )
        (_tm, pending_groups_by_trigger, _bl, _wl, _ul, _gt, _cd,
         _cm, _we, _gc) = config
        current_active -= self.dev_ex_set
        (_pfe, _pft, _pg, _prb, _pub, _perb, _ptc,
         pending_auto_out_ex) = evaluate_pending(
            raw_tags, current_active, implication_depth, pending_groups_by_trigger,
            pending_excluded=self.pending_excluded_options,
            pending_forced=self.pending_forced_options,
        )
        return pending_auto_out_ex

    def _update_subtitle(self) -> None:
        modes = []
        if self.isolate_mode:
            modes.append("ISOLATE MODE ON")
        if self.trigger_mode:
            modes.append("TRIGGER MODE ON")
        if self.hide_underlined:
            modes.append("HIDE UNDERLINED ON")
        if self.pathway_mode:
            modes.append("PATHWAY VIEW ON")
        self.sub_title = " | ".join(modes)

    def action_toggle_trigger_mode(self) -> None:
        self.trigger_mode = not self.trigger_mode
        self._update_subtitle()
        self.notify(
            "Middle-click stages TRIGGERS (aliases / trigger_tags)"
            if self.trigger_mode
            else "Middle-click stages OPTIONS again",
            title=f"Trigger mode {'ON' if self.trigger_mode else 'OFF'}",
        )
        self.refresh_display()

    def action_toggle_isolate(self) -> None:
        self.isolate_mode = not self.isolate_mode
        if not self.isolate_mode and (self.pending_staging or self.pending_trigger_staging):
            self.pending_staging.clear()
            self.pending_trigger_staging.clear()
            self.notify(
                "Add to Pending staging cancelled",
                title="Isolate mode OFF", severity="warning",
            )
        self._update_subtitle()
        self.notify(
            "Click a pending option to exclude all its siblings" if self.isolate_mode
            else "Click a pending option to exclude only itself",
            title=f"Isolate mode {'ON' if self.isolate_mode else 'OFF'}",
        )
        self.refresh_display()

    def action_toggle_hide_underlined(self) -> None:
        self.hide_underlined = not self.hide_underlined
        self._update_subtitle()
        self.notify(
            "Underlined tags are now hidden from OUTPUT" if self.hide_underlined
            else "Underlined tags are back in OUTPUT",
            title=f"Hide underlined {'ON' if self.hide_underlined else 'OFF'}",
        )
        self.refresh_display()

    def action_toggle_pathway(self) -> None:
        self.pathway_mode = not self.pathway_mode
        self._update_subtitle()
        self.notify(
            "INPUT is now PATHWAY: source -> target for every raw tag" if self.pathway_mode
            else "Back to the plain INPUT list",
            title=f"Pathway view {'ON' if self.pathway_mode else 'OFF'}",
        )
        self.refresh_display(reset_scroll=True)

    def action_copy_output(self) -> None:
        dev_in_str = " ".join(sorted(self.dev_in_set))
        dev_ex_str = " ".join(sorted(self.dev_ex_set))
        pending_auto_out_ex = self._compute_pending_auto_out_ex()
        view = build_view(self._effective_input_string(), dev_in_str, dev_ex_str,
                          pending_excluded=self.pending_excluded_options,
                          pending_forced=self.pending_forced_options,
                          out_ex=self.out_ex_set)
        view = _sweep_output_guardians(
            view, self.out_ex_set, self.resolved_pending_groups,
            auto_out_ex=pending_auto_out_ex,
            dev_ex_set=self.dev_ex_set,
        )
        plain_tags = sorted(t for t in view["final_tags"] if t not in ("/", "|"))

        output_text = "\n".join(
            " ".join(g)
            for _, g in groupby(plain_tags, key=lambda t: t[0].lower() if t else "")
        )
        self.copy_to_clipboard(output_text)
        self.notify(f"Copied {len(plain_tags)} tags to clipboard", title="Copied")

    def action_reload_input(self) -> None:
        new_input = load_input_string()
        if not new_input.strip():
            self.notify("input.txt is empty or missing", title="Reload failed", severity="error")
            return
        self._push_undo()
        self.input_string = new_input
        self.dev_in_set = set()
        self.dev_ex_set = set()
        self.out_ex_set = set()
        self.pending_excluded_options = set()
        self.pending_forced_options = set()
        self.resolved_pending_groups = {}
        self._auto_resolve_single_lit_groups()
        self.refresh_display()
        self.notify("Reloaded from input.txt", title="Reloaded")

    def action_clear_ex_and_resolve(self) -> None:
        """Reset output exclusions and resolved pending groups while keeping dev_in/dev_ex."""
        had_ex = bool(self.out_ex_set)
        had_resolved = bool(self.resolved_pending_groups)
        if not had_ex and not had_resolved and not self.pending_forced_options:
            self.notify("Nothing to clear", title="Clear", severity="warning")
            return
        self._push_undo()
        self.out_ex_set.clear()
        self.resolved_pending_groups.clear()
        self.pending_forced_options.clear()
        self.refresh_display()
        self.notify(
            "Cleared out_ex and resolved pending groups",
            title="Clear",
        )

    def action_soft_reset(self) -> None:
        new_input = load_input_string()
        if not new_input.strip():
            self.notify("input.txt is empty or missing", title="Soft reset failed", severity="error")
            return
        self._push_undo()
        self.input_string = new_input
        self._auto_resolve_single_lit_groups()
        self.refresh_display()
        self.notify("Input reloaded -- dev_in/dev_ex/choices kept", title="Soft reset")

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield VerticalScroll(id="main_container")
        yield Footer()

    def on_mount(self) -> None:
        self.refresh_display(reset_scroll=True)

    def on_resize(self, event) -> None:
        self.refresh_display()

    def _wrap_width(self) -> int:
        return max(20, self.size.width - 4)

    def _register_chip(self, role: str, text: str, chip) -> None:
        self._chip_registry.setdefault((role, text), []).append(chip)

    def _apply_out_ex_toggle(self, tags, siblings, was_excluded: bool) -> None:
        if self.isolate_mode:
            for opt in siblings:
                opt_tags = opt if isinstance(opt, (list, tuple, set)) else [opt]
                for t in opt_tags:
                    if t in tags:
                        continue
                    self.out_ex_set.add(t)
            for t in tags:
                self.out_ex_set.discard(t)
        elif was_excluded:
            for t in tags:
                self.out_ex_set.discard(t)
        else:
            for t in tags:
                self.out_ex_set.add(t)

    def _build_pending_option_buttons(self, options, output_tags_set, option_states=None) -> list:
        children = []
        for i, opt_group in enumerate(options):
            label = " ".join(opt_group)
            data = {
                "type": "pending",
                "tags": opt_group,
                "group": options,
            }

            is_picked = all(t in output_tags_set for t in opt_group)
            is_excluded = not is_picked
            data["is_excluded"] = is_excluded

            conflict = bool(option_states) and i < len(option_states) and option_states[i].get("conflict", False)
            if conflict:
                variant = "pending-conflict-btn"
            elif is_excluded:
                variant = "pending-excluded-btn"
            else:
                variant = "pending-btn"
            children.append(TagButton(label, data, variant_class=variant, extra_class="pending-opt-btn"))
        return children

    def _build_contradiction_option_buttons(self, full_group, is_exclusive, severity, output_tags_set) -> list:
        children = []
        if severity == "red":
            active_class = "contradiction-red-btn"
        elif severity == "orange":
            active_class = "contradiction-orange-btn"
        else:
            active_class = "contradiction-neutral-btn"
        for tag in full_group:
            data = {
                "type": "contradiction",
                "tag": tag,
                "group": full_group,
                "is_exclusive": is_exclusive,
            }
            is_excluded = tag not in output_tags_set
            data["is_excluded"] = is_excluded
            variant = "contradiction-excluded-btn" if is_excluded else active_class
            children.append(TagButton(tag, data, variant_class=variant, extra_class="contradiction-opt-btn"))
        return children

    def _mount_wrapped_lines(self, container, entries, is_output: bool = True,
                              role: str | None = None) -> None:
        width = self._wrap_width()
        for line in _wrap_tag_entries(entries, width):
            chips = []
            for text, color, underline, is_sep, needs_space in line:
                if is_sep:
                    chips.append(TagSeparator(text, color, needs_space))
                else:
                    chip = TagChip(text, color, underline, needs_space, is_output=is_output, role=role)
                    self._register_chip(chip.role, text, chip)
                    chips.append(chip)
            container.mount(Horizontal(*chips, classes="output-line"))

    def _build_pathway_row_from_steps(self, steps) -> list:
        widgets = []
        for i, step in enumerate(steps):
            if i > 0:
                widgets.append(TagSeparator("->", "white", True))
            for j, (tag, color, underline, needs_space) in enumerate(step):
                if j > 0:
                    widgets.append(TagSeparator("+", "white", True))
                role = "pathway_source" if i == 0 else "pathway_target"
                chip = TagChip(tag, color, underline, needs_space, is_output=False, role=role)
                self._register_chip(chip.role, tag, chip)
                widgets.append(chip)
        return widgets

    def _mount_pathway(self, container, pathway) -> None:
        container.mount(Static("PATHWAY:", classes="section-title-spaced"))

        passthrough_combined = []

        for line in pathway["lines"]:
            if line["kind"] == "pending":
                continue

            if line["kind"] == "flagged":
                tag, color, underline = line["targets"][0]
                if color == "turquoise":
                    passthrough_combined.append((tag, color, underline))
                    continue
                chip = TagChip(tag, color, underline, False, is_output=False, role="pathway_source")
                self._register_chip(chip.role, tag, chip)
                container.mount(Horizontal(chip, classes="output-line"))
                continue

            if line["kind"] == "combo":
                row = []
                for i, (src_t, src_c, src_u) in enumerate(line["source_tags"]):
                    if i > 0:
                        row.append(TagSeparator("+", "white", True))
                    src_chip = TagChip(src_t, src_c, src_u, i > 0,
                                       is_output=False, role="pathway_source")
                    self._register_chip(src_chip.role, src_t, src_chip)
                    row.append(src_chip)
                row.append(TagSeparator("->", "white", True))
                for i, (tgt, c, u) in enumerate(line["targets"]):
                    if i > 0:
                        row.append(TagSeparator("+", "white", True))
                    tgt_chip = TagChip(tgt, c, u, True, is_output=False, role="pathway_target")
                    self._register_chip(tgt_chip.role, tgt, tgt_chip)
                    row.append(tgt_chip)
                container.mount(Horizontal(*row, classes="output-line"))
                continue

            if "steps" in line and line["steps"]:
                steps_with_space = []
                for step in line["steps"]:
                    step_with_space = [(tag, color, underline, True) for tag, color, underline in step]
                    steps_with_space.append(step_with_space)
                row_widgets = self._build_pathway_row_from_steps(steps_with_space)
                container.mount(Horizontal(*row_widgets, classes="output-line"))
            else:
                row = []
                src_chip = TagChip(line["source"], line["source_color"], False, False,
                                   is_output=False, role="pathway_source")
                self._register_chip(src_chip.role, line["source"], src_chip)
                row.append(src_chip)
                row.append(TagSeparator("->", "white", True))
                if line.get("note"):
                    row.append(PathwayNote(line["note"]))
                else:
                    for i, (tgt, color, underline) in enumerate(line["targets"]):
                        if i > 0:
                            row.append(TagSeparator("+", "white", True))
                        tgt_chip = TagChip(tgt, color, underline, True, is_output=False, role="pathway_target")
                        self._register_chip(tgt_chip.role, tgt, tgt_chip)
                        row.append(tgt_chip)
                container.mount(Horizontal(*row, classes="output-line"))

        if pathway["blacklisted"] or pathway["cancelled_pending"]:
            container.mount(Static("BLACKLISTED:", classes="section-title"))
            for entry in pathway["cancelled_pending"]:
                src_chip = TagChip(entry["tag"], "blue", False, False, is_output=False, role="pathway_source")
                self._register_chip(src_chip.role, entry["tag"], src_chip)
                note = PathwayNote("cancelled by " + " + ".join(entry["cancelled_by"]))
                container.mount(Horizontal(src_chip, note, classes="output-line"))
            if pathway["blacklisted"]:
                entries = [(tag, "red", False, False) for tag in pathway["blacklisted"]]
                self._mount_wrapped_lines(container, entries, is_output=False, role="pathway_source")

        if pathway.get("implication_from_absence"):
            container.mount(Static("IMPLIED BY ABSENCE:", classes="section-title"))
            for entry in pathway["implication_from_absence"]:
                chip = TagChip(entry["tag"], "brown", False, False,
                               is_output=False, role="pathway_source")
                self._register_chip(chip.role, entry["tag"], chip)
                note = PathwayNote(
                    "implied by absence of " + " + ".join(entry["implicated_by_absence"])
                )
                container.mount(Horizontal(chip, note, classes="output-line"))

        for label, tags, color in (
            ("WHITELIST (untouched):", pathway["whitelist_untouched"], "white"),
            ("PASSTHROUGH (untouched):", pathway["violet_untouched"], "violet"),
        ):
            if not tags:
                continue
            container.mount(Static(label, classes="section-title"))
            entries = [(tag, color, False, False) for tag in tags]
            self._mount_wrapped_lines(container, entries, is_output=False, role="pathway_source")

        if passthrough_combined:
            passthrough_combined.sort(key=lambda item: item[0])
            container.mount(Static("PASSTHROUGH (COMBINED):", classes="section-title"))
            entries = [(tag, color, underline, False) for tag, color, underline in passthrough_combined]
            self._mount_wrapped_lines(container, entries, is_output=False, role="pathway_source")

    def _build_tag_links(self, pathway, output_tags_set) -> tuple[dict, dict, dict]:
        fwd: dict[str, list[str]] = {}
        rev: dict[str, list[str]] = {}
        cancel_links: dict[str, set[str]] = {}

        def link(a: str, b: str) -> None:
            if b not in fwd.setdefault(a, []):
                fwd[a].append(b)
            if a not in rev.setdefault(b, []):
                rev[b].append(a)

        for line in pathway["lines"]:
            if line["kind"] == "combo":
                tgt = line["targets"][0][0]
                for src_tag, _, _ in line["source_tags"]:
                    link(src_tag, tgt)
                fwd.setdefault(line["source"], [])
                continue

            src = line["source"]
            if line["kind"] == "flagged":
                tag = line["targets"][0][0]
                link(src, tag)
            else:
                fwd.setdefault(src, [])
                if "steps" in line and line["steps"]:
                    for step in line["steps"]:
                        for tgt, _, _ in step:
                            link(src, tgt)
                else:
                    for tgt, _, _ in line["targets"]:
                        link(src, tgt)

        for tag in pathway["whitelist_untouched"] + pathway["violet_untouched"]:
            link(tag, tag)

        for entry in pathway["cancelled_pending"]:
            tag = entry["tag"]
            fwd.setdefault(tag, [])
            if tag in output_tags_set:
                link(tag, tag)
            for canceller in entry.get("cancelled_by", []):
                cancel_links.setdefault(tag, set()).add(canceller)

        for tag in pathway["blacklisted"]:
            fwd.setdefault(tag, [])

        return fwd, rev, cancel_links

    def clear_tag_highlights(self) -> None:
        for chip in self._highlighted_chips:
            chip.set_highlighted(False)
        self._highlighted_chips = []

    def handle_tag_rightclick(self, tag_text: str, role: str, source_chip=None) -> None:
        if tag_text in self._implication_links:
            absents = self._implication_links[tag_text]
            self.notify(
                f"'{tag_text}' is implied by the absence of: {', '.join(absents)}",
                title="Implied by absence",
                severity="information",
                timeout=3.0,
            )
            return

        if role in ("input", "pathway_source"):
            targets = self._fwd_links.get(tag_text, [])
            opposite_roles = ("output",)
            opposite = "output"
        elif role == "pathway_target":
            targets = [tag_text]
            opposite_roles = ("output",)
            opposite = "output"
        else:
            targets = self._rev_links.get(tag_text, [])
            opposite_roles = ("pathway_source", "input")
            opposite = "input"

        cancelled_by = set(self._cancel_links.get(tag_text, set()))
        cancels = {
            c for c, cancellers in self._cancel_links.items()
            if tag_text in cancellers
        }
        cancel_targets = cancelled_by | cancels

        if not targets and not cancel_targets:
            self.notify(
                f"'{tag_text}' has no {opposite} counterpart right now",
                severity="warning",
            )
            return

        yellow_matched = []
        for t in targets:
            for orole in opposite_roles:
                for chip in self._chip_registry.get((orole, t), []):
                    if chip not in yellow_matched:
                        yellow_matched.append(chip)

        red_matched = []
        for t in cancel_targets:
            for orole in ("output", "input", "pathway_source", "pathway_target"):
                for chip in self._chip_registry.get((orole, t), []):
                    if chip not in red_matched and chip not in yellow_matched:
                        red_matched.append(chip)

        if not yellow_matched and not red_matched:
            self.notify(
                f"'{tag_text}' has no {opposite} counterpart currently visible",
                severity="warning",
            )
            return

        if source_chip is not None and source_chip not in yellow_matched:
            yellow_matched.insert(0, source_chip)

        self.clear_tag_highlights()
        group = list(yellow_matched) + list(red_matched)

        for chip in yellow_matched:
            chip.set_highlighted(True, cancel=False)
        for chip in red_matched:
            chip.set_highlighted(True, cancel=True)

        self._highlighted_chips = group

        if group:
            group[0].scroll_visible(animate=True)

        if cancelled_by or cancels:
            parts = []
            if cancelled_by:
                parts.append(f"cancelled by: {', '.join(sorted(cancelled_by))}")
            if cancels:
                parts.append(f"cancels: {', '.join(sorted(cancels))}")
            self.notify(
                f"'{tag_text}' -- " + "; ".join(parts),
                title="Cancel relation",
                severity="warning",
            )

    def handle_tag_middleclick(self, tag_text: str) -> None:
        self._push_undo()
        if self.trigger_mode:
            target = self.pending_trigger_staging if self.isolate_mode else self.json_trigger_staging
            label = "Pending trigger" if self.isolate_mode else "JSON aliases"
            if tag_text in target:
                target.remove(tag_text)
                self.notify(f"Removed '{tag_text}' from {label}")
            else:
                target.append(tag_text)
                self.notify(f"Staged '{tag_text}' for {label}")
        elif self.isolate_mode:
            if tag_text in self.pending_staging:
                self.pending_staging.remove(tag_text)
                self.notify(f"Removed '{tag_text}' from Add to Pending")
            else:
                self.pending_staging.append(tag_text)
                self.notify(f"Staged '{tag_text}' for Add to Pending")
        else:
            if tag_text in self.json_staging:
                self.json_staging.remove(tag_text)
                self.notify(f"Removed '{tag_text}' from Add to JSON")
            else:
                self.json_staging.append(tag_text)
                self.notify(f"Staged '{tag_text}' for Add to JSON")
        self.refresh_display()

    @on(Button.Pressed)
    def handle_button_click(self, event: Button.Pressed) -> None:
        if isinstance(event.button, TagButton):
            data = event.button.tag_data
            btn_type = data.get("type")
            self._push_undo()

            if btn_type == "contradiction":
                tag = data["tag"]
                group = data["group"]
                was_excluded = data.get("is_excluded", False)
                tags_tuple = (tag,)

                self._apply_out_ex_toggle([tag], [group], was_excluded)

                if self.isolate_mode or was_excluded:
                    self.pending_forced_options.add(tags_tuple)
                else:
                    self.pending_forced_options.discard(tags_tuple)
                self.pending_excluded_options.discard(tags_tuple)

            elif btn_type == "pending":
                tags = data["tags"]
                tags_tuple = tuple(tags)
                was_excluded = data.get("is_excluded", False)

                self._apply_out_ex_toggle(tags, data["group"], was_excluded)

                if self.isolate_mode or was_excluded:
                    self.pending_forced_options.add(tags_tuple)
                else:
                    self.pending_forced_options.discard(tags_tuple)
                self.pending_excluded_options.discard(tags_tuple)

            elif btn_type == "resolve_pending":
                key = data["group_key"]
                if key in self.resolved_pending_groups:
                    del self.resolved_pending_groups[key]
                    self.notify("Pending group unresolved", title="Unresolved")
                else:
                    states = self._compute_pending_group_states()
                    _lit_count, lit_bases = states.get(key, (0, frozenset()))
                    self.resolved_pending_groups[key] = lit_bases
                    self.notify(
                        "Pending group resolved -- its bases become normal tags",
                        title="Resolved",
                    )

            elif btn_type == "json_staged":
                if data["tag"] in self.json_staging:
                    self.json_staging.remove(data["tag"])

            elif btn_type == "json_trigger_staged":
                if data["tag"] in self.json_trigger_staging:
                    self.json_trigger_staging.remove(data["tag"])

            elif btn_type == "json_confirm":
                self._confirm_json_staging()

            elif btn_type == "pending_json_staged":
                if data["tag"] in self.pending_staging:
                    self.pending_staging.remove(data["tag"])

            elif btn_type == "pending_trigger_staged":
                if data["tag"] in self.pending_trigger_staging:
                    self.pending_trigger_staging.remove(data["tag"])

            elif btn_type == "pending_json_confirm":
                self._confirm_pending_group()

            self.refresh_display()

    def _confirm_json_staging(self) -> None:
        if self.json_staging:
            alias_value = " ".join(self.json_trigger_staging)
            added, skipped = add_tags_to_json(list(self.json_staging), alias_value)
            self.json_staging.clear()
            self.json_trigger_staging.clear()
            if self.trigger_mode:
                self.trigger_mode = False
                self._update_subtitle()
            if added:
                self.notify(f"Added to tags.json: {', '.join(added)}")
            if skipped:
                self.notify(
                    f"Already existed, left untouched: {', '.join(skipped)}",
                    severity="warning",
                )
        else:
            self.notify("Nothing staged yet", severity="warning")

    def _confirm_pending_group(self) -> None:
        if self.pending_staging:
            trigger_value = " ".join(self.pending_trigger_staging)
            key, was_added = add_pending_group_to_json(list(self.pending_staging), trigger_value)
            self.pending_staging.clear()
            self.pending_trigger_staging.clear()
            if self.trigger_mode:
                self.trigger_mode = False
                self._update_subtitle()
            if was_added:
                self.notify(f"Added pending group to tags.json: {key}")
            else:
                self.notify(
                    f"That set of tags is already a pending group: {key}",
                    severity="warning",
                )
        else:
            self.notify("Nothing staged yet", severity="warning")

    def refresh_display(self, reset_scroll: bool = False) -> None:
        invalidate_config_cache()

        dev_in_tags = list(self.dev_in_set)

        (config, raw_tags, current_active, _expanded_tags,
         implication_depth, _combo_consumed, _fired_combos) = expand_tags(
            self.input_string, dev_in_tags, exclude_tags=self.dev_ex_set
        )
        (_tag_mapping, pending_groups_by_trigger, _blacklist,
         _whitelist, _underline_targets, _good_tags_set, contradictions,
         _combo_mappings, _whitelist_explicit, good_cancel_conditions) = config

        self._trigger_tags = set(pending_groups_by_trigger.keys())

        current_active -= self.dev_ex_set

        input_tags_pre_ex = set(raw_tags) | self.dev_ex_set

        (_pending_front_entries, _pending_front_tags, pending_groups,
         _pending_resolved_bases, _pending_unresolved_bases,
         _pending_explicit_resolved_bases,
         _pending_trigger_consumed,
         _pending_auto_out_ex) = evaluate_pending(
            raw_tags, current_active, implication_depth, pending_groups_by_trigger,
            pending_excluded=self.pending_excluded_options,
            pending_forced=self.pending_forced_options,
        )

        consumed_triggers_effective = _pending_trigger_consumed - self.dev_in_set

        contradiction_active = current_active - consumed_triggers_effective
        contradiction_groups, red_contradiction_tags, _orange_contradiction_tags = evaluate_contradictions(
            contradiction_active, contradictions, input_tags=input_tags_pre_ex
        )

        dev_in_str = " ".join(sorted(self.dev_in_set))
        dev_ex_str = " ".join(sorted(self.dev_ex_set))
        effective_input = self._effective_input_string()
        view = build_view(effective_input, dev_in_str, dev_ex_str,
                          pending_excluded=self.pending_excluded_options,
                          pending_forced=self.pending_forced_options,
                          out_ex=self.out_ex_set)

        view = _sweep_output_guardians(
            view, self.out_ex_set, self.resolved_pending_groups,
            auto_out_ex=_pending_auto_out_ex,
            dev_ex_set=self.dev_ex_set,
        )

        original_input_tags = set(self.input_string.strip().split())
        injected_bases: set[str] = set()
        for bases in self.resolved_pending_groups.values():
            injected_bases.update(bases)
        injected_only = injected_bases - original_input_tags
        if injected_only:
            view["colored_input"] = [
                (t, c) for t, c in view["colored_input"]
                if t not in injected_only
            ]

        output_tags_set = {
            tag for tag, _color, _underline, _force_nl in view["colored_output"]
            if tag not in ("/", "|")
        }

        container = self.query_one("#main_container", VerticalScroll)
        prev_scroll_y = container.scroll_y
        container.remove_children()
        self._chip_registry = {}
        self._highlighted_chips = []

        if self.json_staging or self.json_trigger_staging:
            container.mount(Static("ADD TO JSON:", classes="section-title"))
            children = []
            for tag in self.json_staging:
                children.append(TagButton(tag, {"type": "json_staged", "tag": tag}, variant_class="json-staged-btn"))
            children.append(TagButton("Confirm \u2705", {"type": "json_confirm"}, variant_class="json-confirm-btn"))
            container.mount(Horizontal(*children, classes="tag-container"))

            trigger_children = [Static("aliases:", classes="trigger-label")]
            for tag in self.json_trigger_staging:
                trigger_children.append(TagButton(
                    tag, {"type": "json_trigger_staged", "tag": tag}, variant_class="json-trigger-staged-btn"
                ))
            if not self.json_trigger_staging:
                trigger_children.append(Static("(none -- press 't' then middle-click a tag)", classes="trigger-hint"))
            container.mount(Horizontal(*trigger_children, classes="tag-container"))

        if self.pending_staging or self.pending_trigger_staging:
            container.mount(Static("ADD TO PENDING:", classes="section-title"))
            children = []
            for tag in self.pending_staging:
                children.append(TagButton(tag, {"type": "pending_json_staged", "tag": tag}, variant_class="pending-json-staged-btn"))
            children.append(TagButton("Confirm \u2705", {"type": "pending_json_confirm"}, variant_class="pending-json-confirm-btn"))
            container.mount(Horizontal(*children, classes="tag-container"))

            trigger_children = [Static("trigger_tags:", classes="trigger-label")]
            for tag in self.pending_trigger_staging:
                trigger_children.append(TagButton(
                    tag, {"type": "pending_trigger_staged", "tag": tag}, variant_class="pending-trigger-staged-btn"
                ))
            if not self.pending_trigger_staging:
                trigger_children.append(Static("(none -- press 't' then middle-click a tag)", classes="trigger-hint"))
            container.mount(Horizontal(*trigger_children, classes="tag-container"))

        if not self.pathway_mode:
            visible_contradictions = [
                (group, full_group, is_exclusive)
                for group, full_group, is_exclusive in contradiction_groups
                if sum(1 for t in full_group if t in output_tags_set) >= 2
            ]
            if visible_contradictions:
                container.mount(Static("CONTRADICTIONS:", classes="section-title"))
                for group, full_group, is_exclusive in visible_contradictions:
                    is_red = any(t in red_contradiction_tags for t in group)
                    severity = "red" if is_red else "orange"
                    children = self._build_contradiction_option_buttons(
                        full_group, is_exclusive, severity, output_tags_set
                    )
                    container.mount(Horizontal(*children, classes="tag-container"))

            if pending_groups:
                container.mount(Static("PENDING OPTIONS:", classes="section-title"))
                for group in pending_groups:
                    group_key = tuple(tuple(opt) for opt in group["options"])
                    is_resolved = group_key in self.resolved_pending_groups

                    checkbox = TagButton(
                        "\u2611" if is_resolved else "\u2610",
                        {"type": "resolve_pending", "group_key": group_key},
                        variant_class="resolve-checked-btn" if is_resolved else "resolve-unchecked-btn",
                        extra_class="resolve-checkbox",
                    )

                    if is_resolved:
                        children = [checkbox, Static("(resolved)", classes="resolved-hint")]
                    else:
                        children = [checkbox] + self._build_pending_option_buttons(
                            group["options"], output_tags_set, group.get("states")
                        )
                    container.mount(Horizontal(*children, classes="tag-container"))

        pathway = build_pathway(effective_input, dev_in_str, dev_ex_str,
                                pending_excluded=self.pending_excluded_options,
                                pending_forced=self.pending_forced_options,
                                out_ex=self.out_ex_set)

        pathway = _sweep_pathway_guardians(
            pathway, self.out_ex_set,
            auto_out_ex=_pending_auto_out_ex,
            dev_ex_set=self.dev_ex_set,
        )

        self._fwd_links, self._rev_links, self._cancel_links = self._build_tag_links(
            pathway, output_tags_set
        )

        self._implication_links = {}
        for entry in pathway.get("implication_from_absence", []):
            self._implication_links[entry["tag"]] = list(entry["implicated_by_absence"])

        for good_tag, reqs in good_cancel_conditions.items():
            for _pos_groups, neg_set in reqs:
                active_negs = {n for n in neg_set if n in current_active}
                if active_negs:
                    self._cancel_links.setdefault(good_tag, set()).update(active_negs)

        if self.pathway_mode:
            cg_list = [
                cg for cg in pathway.get("contradiction_groups", [])
                if sum(1 for t in cg["group"] if t in output_tags_set) >= 2
            ]
            if cg_list:
                container.mount(Static("CONTRADICTION PATHWAY:", classes="section-title"))
                for cg in cg_list:
                    label = " ".join(cg["group"])
                    if cg["is_exclusive"]:
                        label = f"|{label}|"
                    header_color = {"red": "#ff5555", "orange": "#ff8700"}.get(cg["severity"], "#888888")
                    header = Static(f"[{header_color}]{label}[/{header_color}]", classes="output-line")
                    container.mount(header)
                    children = self._build_contradiction_option_buttons(
                        cg["group"], cg["is_exclusive"], cg["severity"], output_tags_set
                    )
                    container.mount(Horizontal(*children, classes="tag-container"))

        if self.pathway_mode:
            pending_pathway_lines = [line for line in pathway["lines"] if line["kind"] == "pending"]
            if pending_pathway_lines:
                container.mount(Static("PENDING PATHWAY:", classes="section-title"))
                for line in pending_pathway_lines:
                    row = self._build_pathway_row_widgets(line)
                    container.mount(Horizontal(*row, classes="output-line"))
                    for group in line.get("option_groups", []):
                        children = self._build_pending_option_buttons(
                            group["options"], output_tags_set, group.get("states")
                        )
                        container.mount(Horizontal(*children, classes="tag-container"))

        self._output_title_widget = None
        if view["colored_output"]:
            output_title = Static("OUTPUT:", classes="section-title")
            container.mount(output_title)
            self._output_title_widget = output_title
            output_entries = view["colored_output"]
            if self.hide_underlined:
                output_entries = _hide_underlined_entries(output_entries)
            self._mount_wrapped_lines(container, output_entries)

        if self.pathway_mode:
            self._mount_pathway(container, pathway)
        elif view["colored_input"]:
            container.mount(Static("INPUT:", classes="section-title-spaced"))
            padded_input = [(text, color, False, False) for text, color in view["colored_input"]]
            self._mount_wrapped_lines(container, padded_input, is_output=False)

        in_str = " ".join(sorted(self.dev_in_set)) or None
        ex_str = " ".join(sorted(self.dev_ex_set)) or None
        effective_out_ex_display = self.out_ex_set | _pending_auto_out_ex
        out_ex_str = " ".join(sorted(effective_out_ex_display)) or None
        resolved_str = " ".join(sorted(
            t for bases in self.resolved_pending_groups.values() for t in bases
        )) or None
        status_text = (
            f"dev_in: {in_str}\n"
            f"dev_ex: {ex_str}\n"
            f"out_ex: {out_ex_str}\n"
            f"resolved: {resolved_str}"
        )
        container.mount(Static(f"\nSTATUS:\n{status_text}", classes="status-box"))

        if reset_scroll:
            self.call_after_refresh(self._scroll_to_top_of_output)
        else:
            self.call_after_refresh(lambda: self._restore_scroll(prev_scroll_y))

    def _restore_scroll(self, y: float) -> None:
        container = self.query_one("#main_container", VerticalScroll)
        container.scroll_to(y=y, animate=False)

    def _scroll_to_top_of_output(self) -> None:
        container = self.query_one("#main_container", VerticalScroll)
        if self._output_title_widget is not None:
            container.scroll_to_widget(self._output_title_widget, animate=False, top=True)
        else:
            container.scroll_home(animate=False)

    def _build_pathway_row_widgets(self, line) -> list:
        row = []
        src_chip = TagChip(line["source"], line["source_color"], False, False,
                           is_output=False, role="pathway_source")
        self._register_chip(src_chip.role, line["source"], src_chip)
        row.append(src_chip)
        row.append(TagSeparator("->", "white", True))
        if line.get("note"):
            row.append(PathwayNote(line["note"]))
        else:
            for i, (tgt, color, underline) in enumerate(line["targets"]):
                if i > 0:
                    row.append(TagSeparator("+", "white", True))
                tgt_chip = TagChip(tgt, color, underline, True, is_output=False, role="pathway_target")
                self._register_chip(tgt_chip.role, tgt, tgt_chip)
                row.append(tgt_chip)
        return row


def run_interactive_app(input_string: str, dev_in: str = "", dev_ex: str = "") -> tuple[str, str, str]:
    app = InteractiveTagApp(
        input_string=input_string,
        dev_in=dev_in,
        dev_ex=dev_ex
    )
    app.run()
    return app.input_string, " ".join(sorted(app.dev_in_set)), " ".join(sorted(app.dev_ex_set))


if __name__ == "__main__":
    from processor import load_input_string, process_and_display

    input_string = load_input_string()
    dev_in = ""
    dev_ex = ""
    input_string, dev_in, dev_ex = run_interactive_app(input_string, dev_in, dev_ex)
    process_and_display(input_string, dev_in, dev_ex)