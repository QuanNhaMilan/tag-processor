# processor.py
import json
import os
import shutil

INPUT_FILE = os.path.join(os.path.dirname(__file__), 'input.txt')


def load_input_string() -> str:
    if os.path.exists(INPUT_FILE):
        with open(INPUT_FILE, 'r', encoding='utf-8') as f:
            return f.read()
    return ""


CONFIG_PATH = os.path.join(os.path.dirname(__file__), 'tags.json')

_cache_generation = 0
_cached_generation = -1
_config_cache = None
_cached_hash = None


def invalidate_config_cache():
    global _cache_generation
    _cache_generation += 1


_invalidate_config_cache = invalidate_config_cache


def _split_outside_braces(s, delim):
    parts = []
    current = []
    depth = 0
    for ch in s:
        if ch == '{':
            depth += 1
            current.append(ch)
        elif ch == '}':
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch == delim and depth == 0:
            parts.append(''.join(current))
            current = []
        else:
            current.append(ch)
    parts.append(''.join(current))
    return parts


def _split_requirements(req_str):
    positive_groups = []
    negative_set = set()
    for tok in req_str.split():
        if not tok:
            continue
        if tok.startswith('-'):
            for alt in tok[1:].split('/'):
                alt = alt.lstrip('@').strip()
                if alt:
                    negative_set.add(alt)
        else:
            alts = frozenset(
                a.lstrip('@').strip()
                for a in tok.split('/')
                if a.lstrip('@').strip()
            )
            if alts:
                positive_groups.append(alts)
    return tuple(positive_groups), frozenset(negative_set)


def _requirements_met(pos_groups, neg_set, active_tags):
    for grp in pos_groups:
        if not (grp & active_tags):
            return False
    if neg_set and (neg_set & active_tags):
        return False
    return True


def _requirements_failed(pos_groups, neg_set, active_tags):
    return not _requirements_met(pos_groups, neg_set, active_tags)


def _split_mapping_value(value_str):
    """Parse aliases, combo rules `[...]`, and `| requirements` from a mapping value.

    Combos inside `[...]` support:
      - positive slots: `tag1` or `tag1/tag2` (alternatives)
      - negative tags:  `-tag1` or `-tag1/-tag2` (must all be absent)

    A combo with positive slots consumes matched sources and emits the canonical tag.
    A pure-negative combo implies the canonical tag whenever all listed tags are absent.
    """
    if '|' in value_str:
        alias_part, req_part = value_str.split('|', 1)
    else:
        alias_part, req_part = value_str, ''

    positive_groups, negative_set = _split_requirements(req_part)

    plain = []
    combos = []  # list of (positive_slots_tuple, negative_tags_frozenset)
    buf = []
    i = 0
    n = len(alias_part)
    while i < n:
        ch = alias_part[i]
        if ch == '[':
            if buf:
                plain.extend(''.join(buf).split())
                buf = []
            j = alias_part.find(']', i + 1)
            if j == -1:
                plain.extend(alias_part[i + 1:].split())
                break
            inner = alias_part[i + 1:j].strip()
            if inner:
                positive_slots = []
                combo_negatives = set()
                for token in inner.split():
                    if token.startswith('-'):
                        for alt in token[1:].split('/'):
                            t = alt.strip()
                            if t:
                                combo_negatives.add(t)
                    else:
                        alts = [t for t in token.split('/') if t]
                        if alts:
                            positive_slots.append(frozenset(alts))
                if positive_slots or combo_negatives:
                    combos.append((tuple(positive_slots), frozenset(combo_negatives)))
            i = j + 1
        else:
            buf.append(ch)
            i += 1
    if buf:
        plain.extend(''.join(buf).split())

    return plain, combos, positive_groups, negative_set


def _parse_pending_option(opt):
    """Parse a pending option and its optional `{...}` auto-select / deselect blocks.

    Block syntax:
      {-|A|B|...}   weak deselect if any `|`-separated clause matches
      {--|A|B|...}  strong deselect if any `|`-separated clause matches
      {A|B}         auto-select if any clause matches (whitespace = AND, `/` = OR)
    """
    brace_idx = opt.find('{')
    if brace_idx <= 0 or opt[brace_idx - 1] == '_':
        return [t.lstrip('@') for t in opt.split()], []

    base_part = opt[:brace_idx]
    base_tags = [t.lstrip('@') for t in base_part.split()]

    auto_conditions = []
    rest = opt[brace_idx:]
    i = 0
    while i < len(rest) and rest[i] == '{':
        j = rest.find('}', i + 1)
        if j == -1:
            break
        block = rest[i + 1:j].strip()

        if block.startswith('--|'):
            is_strong = True
            body = block[3:].strip()
            is_deselect_block = True
        elif block.startswith('-|'):
            is_strong = False
            body = block[2:].strip()
            is_deselect_block = True
        else:
            is_deselect_block = False

        if is_deselect_block:
            for clause in body.split('|'):
                clause = clause.strip()
                if not clause:
                    continue
                slots = []
                for tok in clause.split():
                    alts = frozenset(
                        t.lstrip('@') for t in tok.split('/') if t.lstrip('@')
                    )
                    if alts:
                        slots.append(alts)
                if slots:
                    auto_conditions.append({
                        "slots": tuple(slots),
                        "deselect": True,
                        "strong": is_strong,
                    })
            i = j + 1
            continue

        use_slot_grammar = '|' in block
        clauses = block.split('|') if use_slot_grammar else block.split('/')

        for clause in clauses:
            clause = clause.strip()
            if not clause:
                continue
            is_deselect = clause.startswith('-')
            is_strong = False
            if is_deselect:
                clause = clause[1:].strip()
                if clause.startswith('-'):
                    is_strong = True
                    clause = clause[1:].strip()
            if not clause:
                continue

            if use_slot_grammar:
                slots = []
                for tok in clause.split():
                    alts = frozenset(
                        t.lstrip('@') for t in tok.split('/') if t.lstrip('@')
                    )
                    if alts:
                        slots.append(alts)
            else:
                slots = [
                    frozenset([t.lstrip('@')])
                    for t in clause.split() if t.lstrip('@')
                ]

            if not slots:
                continue
            auto_conditions.append({
                "slots": tuple(slots),
                "deselect": is_deselect,
                "strong": is_strong,
            })
        i = j + 1

    return base_tags, auto_conditions


def _consume_combo_trigger_token(tok, positive_triggers, negative_target):
    """Parse tokens inside a `[...]` trigger block, expanding `/` alternatives."""
    tok = tok.strip()
    if not tok:
        return
    if tok.startswith('-'):
        for alt in tok[1:].split('/'):
            t = alt.lstrip('@').strip()
            if t:
                negative_target.add(t)
    else:
        for alt in tok.split('/'):
            t = alt.lstrip('@').strip()
            if t:
                positive_triggers.append(t)


def _consume_plain_trigger_token(tok, target_list):
    """Register plain trigger tokens verbatim (e.g., `web/print` stays a single token)."""
    t = tok.strip().lstrip('@')
    if t:
        target_list.append(t)


def load_config():
    global _cached_generation, _config_cache, _cached_hash
    config_path = CONFIG_PATH
    if not os.path.exists(config_path):
        return {}, {}, set(), set(), set(), set(), [], [], set(), {}

    if _cached_generation == _cache_generation and _config_cache is not None:
        return _config_cache

    try:
        with open(config_path, 'rb') as f:
            raw_bytes = f.read()
    except OSError:
        return {}, {}, set(), set(), set(), set(), [], [], set(), {}

    content_hash = hash(raw_bytes)
    if _config_cache is not None and _cached_hash == content_hash:
        _cached_generation = _cache_generation
        return _config_cache

    raw_config = json.loads(raw_bytes.decode('utf-8'))

    raw_mappings = raw_config.get("canonical_mappings")
    if raw_mappings is None:
        raw_mappings = raw_config.get("good_to_bad", {})
    raw_pending = raw_config.get("pending", {})
    raw_contradiction = raw_config.get("contradiction", {})

    canonical_tags_set = set()
    tag_mapping = {}
    combo_mappings = []  # list of (canonical_tag, positive_slots, negative_tags)
    canonical_requirements = {}

    for canonical_raw, alias_spec in raw_mappings.items():
        canonical_tag = canonical_raw.lstrip('@')
        canonical_tags_set.add(canonical_tag)

        if isinstance(alias_spec, str):
            plain_aliases, combos, pos_groups, neg_set = _split_mapping_value(alias_spec)
        elif isinstance(alias_spec, list):
            plain_aliases, combos, pos_groups, neg_set = alias_spec, [], (), frozenset()
        else:
            plain_aliases, combos, pos_groups, neg_set = [], [], (), frozenset()

        for alias in plain_aliases:
            tag_mapping.setdefault(alias, [])
            entry = (canonical_tag, pos_groups, neg_set)
            if entry not in tag_mapping[alias]:
                tag_mapping[alias].append(entry)

        for positive_slots, negative_tags in combos:
            combo_mappings.append((canonical_tag, positive_slots, negative_tags))

        if pos_groups or neg_set:
            canonical_requirements.setdefault(canonical_tag, []).append((pos_groups, neg_set))

    pending_groups_by_trigger = {}
    pending_silent_tags = set()

    for options_raw, value in raw_pending.items():
        options_str = options_raw.lstrip('@')
        options = []
        for opt in _split_outside_braces(options_str, '/'):
            opt = opt.strip()
            base_tags, auto_conditions = _parse_pending_option(opt)
            options.append({"base": base_tags, "auto": auto_conditions})
            pending_silent_tags.update(base_tags)

        value_str = value if isinstance(value, str) else ''
        if '|' in value_str:
            trigger_str, req_str = value_str.split('|', 1)
        else:
            trigger_str, req_str = value_str, ''
        trigger_str = trigger_str.strip()

        # Inside `[...]`, `/` marks alternatives and `-a/b` adds cancel guards.
        # Outside `[...]`, tokens are registered verbatim so composite tokens
        # like `web/print` do not split and accidentally trigger on `print`.
        combo_negatives = set()
        triggers = []

        if trigger_str.startswith('['):
            close = trigger_str.find(']')
            if close != -1:
                inner = trigger_str[1:close]
                remainder = trigger_str[close + 1:].strip()
                for tok in inner.split():
                    _consume_combo_trigger_token(tok, triggers, combo_negatives)
                for tok in remainder.split():
                    _consume_plain_trigger_token(tok, triggers)
            else:
                for tok in trigger_str.split():
                    _consume_plain_trigger_token(tok, triggers)
        else:
            for tok in trigger_str.split():
                _consume_plain_trigger_token(tok, triggers)

        pos_groups, neg_set = _split_requirements(req_str)
        neg_set = neg_set | frozenset(combo_negatives)
        pending_silent_tags.update(neg_set)

        trigger_set = set(triggers)
        for opt in options:
            opt["trigger_shadowed"] = bool(opt["base"]) and all(
                bt in trigger_set for bt in opt["base"]
            )

        group = {
            "options_str": options_str,
            "options": options,
            "cancel": neg_set,
            "positive": pos_groups,
        }
        for t in triggers:
            pending_groups_by_trigger.setdefault(t, []).append(group)

    contradictions_parsed = []
    for req_str, trig_str in raw_contradiction.items():
        cleaned_req = req_str.strip()
        is_exclusive = cleaned_req.startswith('|') and cleaned_req.endswith('|')

        if is_exclusive:
            cleaned_req = cleaned_req[1:-1]

        if '/' in cleaned_req:
            req_tags_ordered = [
                t.strip().lstrip('@')
                for t in cleaned_req.split('/')
                if t.strip()
            ]
        else:
            req_tags_ordered = [
                t.lstrip('@') for t in cleaned_req.lstrip('@').split()
            ]
        req_tags = set(req_tags_ordered)
        trig_tags = set(t.lstrip('@') for t in trig_str.lstrip('@').split())

        if req_tags:
            contradictions_parsed.append(
                (req_tags, tuple(req_tags_ordered), trig_tags, is_exclusive)
            )
            pending_silent_tags.update(req_tags)

    raw_blacklist = raw_config.get("blacklist", "")
    blacklist_list = raw_blacklist.split() if isinstance(raw_blacklist, str) else raw_blacklist

    raw_whitelist = raw_config.get("whitelist", "")
    whitelist_list = raw_whitelist.split() if isinstance(raw_whitelist, str) else raw_whitelist

    whitelist_explicit = set(whitelist_list)
    whitelist_set = whitelist_explicit.union(pending_silent_tags)

    underline_targets = canonical_tags_set.union(whitelist_set)

    result = (tag_mapping, pending_groups_by_trigger,
              set(blacklist_list), whitelist_set, underline_targets,
              canonical_tags_set, contradictions_parsed, combo_mappings,
              whitelist_explicit, canonical_requirements)
    _config_cache = result
    _cached_hash = content_hash
    _cached_generation = _cache_generation
    return result


def add_tags_to_json(tags, alias_value: str = "") -> tuple[list, list]:
    if not os.path.exists(CONFIG_PATH):
        raise FileNotFoundError(f"tags.json not found at {CONFIG_PATH}")

    with open(CONFIG_PATH, 'rb') as f:
        raw_bytes = f.read()
    newline = '\r\n' if b'\r\n' in raw_bytes else '\n'

    raw_config = json.loads(raw_bytes.decode('utf-8'))
    mapping_key = "canonical_mappings" if "canonical_mappings" in raw_config else (
        "good_to_bad" if "good_to_bad" in raw_config else "canonical_mappings"
    )
    mappings = raw_config.setdefault(mapping_key, {})
    existing_keys = {k.lstrip('@') for k in mappings}

    added = []
    skipped = []
    for raw_tag in tags:
        tag = raw_tag.strip().lstrip('@')
        if not tag:
            continue
        if tag in existing_keys:
            skipped.append(tag)
            continue
        mappings[f"@{tag}"] = alias_value
        existing_keys.add(tag)
        added.append(tag)

    if added:
        raw_config[mapping_key] = {
            k: mappings[k] for k in sorted(mappings.keys(), key=str.casefold)
        }
        text = json.dumps(raw_config, indent=2, ensure_ascii=False) + '\n'
        if newline == '\r\n':
            text = text.replace('\n', '\r\n')
        with open(CONFIG_PATH, 'wb') as f:
            f.write(text.encode('utf-8'))
        _invalidate_config_cache()

    return sorted(added), sorted(skipped)


def add_pending_group_to_json(tags, trigger_value: str = "") -> tuple[str, bool]:
    if not os.path.exists(CONFIG_PATH):
        raise FileNotFoundError(f"tags.json not found at {CONFIG_PATH}")

    with open(CONFIG_PATH, 'rb') as f:
        raw_bytes = f.read()
    newline = '\r\n' if b'\r\n' in raw_bytes else '\n'

    raw_config = json.loads(raw_bytes.decode('utf-8'))
    pending = raw_config.setdefault("pending", {})

    seen = set()
    clean_tags = []
    for raw_tag in tags:
        t = raw_tag.strip().lstrip('@')
        if t and t not in seen:
            seen.add(t)
            clean_tags.append(t)
    if not clean_tags:
        return "", False

    def _key_tag_set(key: str) -> frozenset:
        tags_in_key = set()
        for opt in _split_outside_braces(key.lstrip('@'), '/'):
            opt = opt.strip()
            brace_idx = opt.find('{')
            base_part = opt[:brace_idx] if brace_idx > 0 else opt
            for t in base_part.split():
                tags_in_key.add(t.lstrip('@'))
        return frozenset(tags_in_key)

    new_set = frozenset(clean_tags)
    for existing_key in pending:
        if _key_tag_set(existing_key) == new_set:
            return existing_key, False

    new_key = "/\n".join(f"@{t}" for t in clean_tags)
    pending[new_key] = trigger_value

    raw_config["pending"] = {
        k: pending[k] for k in sorted(pending.keys(), key=str.casefold)
    }
    text = json.dumps(raw_config, indent=2, ensure_ascii=False) + '\n'
    if newline == '\r\n':
        text = text.replace('\n', '\r\n')
    with open(CONFIG_PATH, 'wb') as f:
        f.write(text.encode('utf-8'))
    _invalidate_config_cache()

    return new_key, True


def render_line(line_tokens, line_plains):
    res = ""
    for idx, (token, plain) in enumerate(zip(line_tokens, line_plains)):
        if idx == 0:
            res += token
        elif plain in ("/", "|") or (idx > 0 and line_plains[idx - 1] in ("/", "|")):
            res += token
        else:
            res += " " + token
    return res


def print_wrapped_tags(colored_tags, raw_tags, force_newlines=None):
    term_width = shutil.get_terminal_size((80, 20)).columns

    current_line = []
    current_plains = []
    current_length = 0

    for i, (colored_tag, plain_tag) in enumerate(zip(colored_tags, raw_tags)):
        tag_len = len(plain_tag) + (0 if plain_tag in ("/", "|") or (current_plains and current_plains[-1] in ("/", "|")) else 1)
        force_break = force_newlines and force_newlines[i] if force_newlines else False

        if current_length + tag_len > term_width and current_line:
            print(render_line(current_line, current_plains))
            current_line = [colored_tag]
            current_plains = [plain_tag]
            current_length = len(plain_tag)
        else:
            current_line.append(colored_tag)
            current_plains.append(plain_tag)
            current_length += tag_len

        if force_break:
            print(render_line(current_line, current_plains))
            current_line = []
            current_plains = []
            current_length = 0

    if current_line:
        print(render_line(current_line, current_plains))


def _active_mappings(tag, tag_mapping, active_tags):
    result = []
    for canonical_tag, pos_groups, neg_set in tag_mapping.get(tag, []):
        if not _requirements_met(pos_groups, neg_set, active_tags):
            continue
        if canonical_tag not in result:
            result.append(canonical_tag)
    return result


def _suppressed_canonical_tags(canonical_requirements, active_tags):
    suppressed = set()
    for canonical_tag, reqs in canonical_requirements.items():
        for pos_groups, neg_set in reqs:
            if _requirements_failed(pos_groups, neg_set, active_tags):
                suppressed.add(canonical_tag)
                break
    return suppressed


def _is_suppressed_canonical(tag, canonical_requirements, active_tags):
    for pos_groups, neg_set in canonical_requirements.get(tag, ()):
        if not _requirements_met(pos_groups, neg_set, active_tags):
            return True
    return False


def expand_tags(input_string: str, dev_in_tags: list, exclude_tags: set = None):
    (tag_mapping, pending_groups_by_trigger, blacklist,
     whitelist, underline_targets, canonical_tags_set, contradictions,
     combo_mappings, whitelist_explicit, canonical_requirements) = load_config()

    if exclude_tags is None:
        exclude_tags = set()

    whitelist = whitelist.union(dev_in_tags)

    raw_tags = [t for t in input_string.strip().split() if t not in exclude_tags] + dev_in_tags
    current_active_tags = set(raw_tags)
    implication_depth = {tag: 0 for tag in raw_tags}

    suppressed_canonical = _suppressed_canonical_tags(canonical_requirements, current_active_tags)

    expanded_queue = [t for t in raw_tags if t not in suppressed_canonical]
    expanded_tags = []
    visited_edges = set()

    while expanded_queue:
        tag = expanded_queue.pop(0)
        if tag in exclude_tags or tag in suppressed_canonical:
            continue
        depth = implication_depth.get(tag, 0)

        if tag in tag_mapping:
            active_mapped = _active_mappings(tag, tag_mapping, current_active_tags)
            active_mapped = [m for m in active_mapped if m not in suppressed_canonical]
            split_count = len(active_mapped)
            is_preserved = tag in whitelist or tag in canonical_tags_set

            if is_preserved:
                expanded_tags.append((tag, False, False, 0, tag in whitelist, False, depth))

            for mapped_tag in active_mapped:
                if mapped_tag in exclude_tags:
                    continue
                edge = (tag, mapped_tag)
                if edge not in visited_edges:
                    visited_edges.add(edge)
                    next_depth = (depth + 1) if is_preserved else depth
                    expanded_tags.append((mapped_tag, True, False, split_count, False, False, next_depth))
                    if mapped_tag not in current_active_tags and mapped_tag not in suppressed_canonical:
                        current_active_tags.add(mapped_tag)
                        implication_depth[mapped_tag] = next_depth
                        expanded_queue.append(mapped_tag)
        elif tag in pending_groups_by_trigger:
            is_preserved = tag in whitelist or tag in canonical_tags_set
            if is_preserved:
                expanded_tags.append((tag, False, False, 0, tag in whitelist, False, depth))
        else:
            expanded_tags.append((tag, False, False, 0, False, False, depth))

    combo_consumed = set()
    combo_entries = []
    fired_combos = []
    for canonical_tag, positive_slots, negative_tags in combo_mappings:
        if canonical_tag in exclude_tags:
            continue
        if canonical_tag in suppressed_canonical:
            continue

        if negative_tags and (negative_tags & current_active_tags):
            continue

        is_pure_negative = not positive_slots

        if is_pure_negative:
            fired_combos.append({
                "good_tag": canonical_tag,
                "consumed": frozenset(),
                "is_implication": True,
                "implicated_by_absence": negative_tags,
            })
            combo_entries.append((canonical_tag, True, False, 1, False, False, 1))
            if canonical_tag not in current_active_tags:
                current_active_tags.add(canonical_tag)
                implication_depth.setdefault(canonical_tag, 1)
            continue

        matched_per_slot = []
        all_satisfied = True
        for slot in positive_slots:
            present = slot & current_active_tags
            if not present:
                all_satisfied = False
                break
            matched_per_slot.append(present)
        if not all_satisfied:
            continue
        would_consume = set()
        for group in matched_per_slot:
            would_consume |= group
        if would_consume & exclude_tags:
            continue
        if would_consume & combo_consumed:
            continue
        combo_consumed.update(would_consume)
        fired_combos.append({
            "good_tag": canonical_tag,
            "consumed": frozenset(would_consume),
            "is_implication": False,
            "implicated_by_absence": frozenset(),
        })
        combo_entries.append((canonical_tag, True, False, 1, False, False, 0))
        if canonical_tag not in current_active_tags:
            current_active_tags.add(canonical_tag)
            implication_depth.setdefault(canonical_tag, 0)

    if combo_consumed or combo_entries:
        new_expanded = []
        inserted = False
        for e in expanded_tags:
            tag_in_entry = e[0]
            if tag_in_entry in combo_consumed:
                is_preserved_entry = (
                    tag_in_entry in whitelist or tag_in_entry in canonical_tags_set
                )
                if is_preserved_entry:
                    new_expanded.append(e)
                    continue
                if not inserted:
                    new_expanded.extend(combo_entries)
                    inserted = True
                continue
            new_expanded.append(e)
        if not inserted:
            new_expanded.extend(combo_entries)
        expanded_tags = new_expanded

        non_preserved_consumed = {
            t for t in combo_consumed
            if t not in whitelist and t not in canonical_tags_set
        }
        if non_preserved_consumed:
            current_active_tags -= non_preserved_consumed
            for t in non_preserved_consumed:
                implication_depth.pop(t, None)

    config = (tag_mapping, pending_groups_by_trigger, blacklist,
              whitelist, underline_targets, canonical_tags_set, contradictions,
              combo_mappings, whitelist_explicit, canonical_requirements)
    return (config, raw_tags, current_active_tags, expanded_tags,
            implication_depth, combo_consumed, fired_combos)


def _condition_met(cond, active_tags):
    for slot in cond["slots"]:
        if not (slot & active_tags):
            return False
    return True


def _resolve_pending_options(options, current_active_tags):
    states = []
    for opt in options:
        if opt.get("trigger_shadowed"):
            by_presence = False
        else:
            by_presence = all(bt in current_active_tags for bt in opt["base"])

        select_met = any(
            (not cond["deselect"]) and _condition_met(cond, current_active_tags)
            for cond in opt["auto"]
        )
        deselect_met = any(
            cond["deselect"] and not cond.get("strong")
            and _condition_met(cond, current_active_tags)
            for cond in opt["auto"]
        )
        strong_deselect_met = any(
            cond["deselect"] and cond.get("strong")
            and _condition_met(cond, current_active_tags)
            for cond in opt["auto"]
        )

        positive = by_presence or select_met
        negative = deselect_met

        if strong_deselect_met:
            satisfied = False
            by_auto = False
            is_deselected = True
            is_conflict = False
        else:
            is_conflict = positive and negative
            if is_conflict:
                satisfied = False
                by_auto = False
                is_deselected = False
            else:
                by_auto = (not by_presence) and select_met
                satisfied = by_presence or by_auto
                is_deselected = negative and not positive

        states.append((opt, satisfied, by_auto, is_deselected, is_conflict))
    any_satisfied = any(satisfied for _, satisfied, _, _, _ in states)
    return states, any_satisfied


def _has_base_resolution(states):
    has_base = any(
        satisfied and not via_auto
        for (_, satisfied, via_auto, _, _) in states
    )
    has_auto = any(
        satisfied and via_auto
        for (_, satisfied, via_auto, _, _) in states
    )
    return has_base and not has_auto


def _group_explicitly_resolved_by_input(group, resolved_set):
    """Return True if any option's base is already present in `resolved_set`."""
    for opt in group["options"]:
        if opt.get("trigger_shadowed"):
            continue
        if all(bt in resolved_set for bt in opt["base"]):
            return True
    return False


def _group_is_inactive(group, active_tags):
    neg = group.get("cancel") or frozenset()
    pos_groups = group.get("positive") or ()

    hit = [c for c in neg if c in active_tags]
    if hit:
        return True, hit
    for grp in pos_groups:
        if not (grp & active_tags):
            return True, []
    return False, []


def evaluate_pending(raw_tags, current_active_tags, implication_depth,
                     pending_groups_by_trigger, pending_excluded=(),
                     pending_forced=(), good_requirements=None):
    if good_requirements is None:
        good_requirements = {}

    pending_excluded_set = set(pending_excluded)
    pending_forced_set = set(pending_forced)
    input_set = set(raw_tags)
    initial_active_tags = set(current_active_tags)
    resolved_by_input_set = input_set | initial_active_tags

    pending_front_entries = []
    pending_front_tags = set()
    pending_groups = []
    pending_resolved_bases = set()
    pending_unresolved_bases = set()
    pending_explicit_resolved_bases = set()
    pending_trigger_consumed = set()
    pending_auto_out_ex = set()
    seen_pending = set()
    seen_groups = set()
    pending_expansion_queue = list(initial_active_tags)

    def _should_emit(tag):
        return not _is_suppressed_canonical(tag, good_requirements, current_active_tags)

    def _keep(tag, base_t):
        if base_t in pending_forced_set:
            return True
        if tag in input_set:
            return True
        return _should_emit(tag)

    while pending_expansion_queue:
        tag = pending_expansion_queue.pop(0)
        depth = implication_depth.get(tag, 0)
        tag_fired_any_group = False

        for group in pending_groups_by_trigger.get(tag, []):
            group_id = id(group)
            if group_id in seen_groups:
                continue
            seen_groups.add(group_id)

            inactive, _hits = _group_is_inactive(group, current_active_tags)
            if inactive:
                continue

            tag_fired_any_group = True

            states, _any_satisfied = _resolve_pending_options(
                group["options"], current_active_tags
            )

            if _group_explicitly_resolved_by_input(group, resolved_by_input_set):
                for opt in group["options"]:
                    base_t = tuple(opt["base"])
                    if base_t in pending_excluded_set:
                        for bt in opt["base"]:
                            if _keep(bt, base_t):
                                pending_front_tags.add(bt)
                        continue
                    if (not opt.get("trigger_shadowed")
                            and all(bt in resolved_by_input_set for bt in opt["base"])):
                        for bt in opt["base"]:
                            if _keep(bt, base_t):
                                pending_explicit_resolved_bases.add(bt)
                continue

            any_positive_reason = False
            for opt, _satisfied, via_auto, is_deselected, is_conflict in states:
                if not opt["base"]:
                    continue
                base_t = tuple(opt["base"])
                if base_t in pending_forced_set:
                    any_positive_reason = True
                    break
                if base_t in pending_excluded_set or is_deselected or is_conflict:
                    continue
                if via_auto:
                    any_positive_reason = True
                    break
                if (not opt.get("trigger_shadowed")
                        and all(bt in input_set for bt in opt["base"])):
                    any_positive_reason = True
                    break
            group_default_lit = not any_positive_reason

            lit_flags = []
            for opt, _satisfied, via_auto, is_deselected, is_conflict in states:
                if not opt["base"]:
                    lit_flags.append(False)
                    continue
                base_t = tuple(opt["base"])
                if base_t in pending_forced_set:
                    is_lit = True
                elif base_t in pending_excluded_set or is_deselected or is_conflict:
                    is_lit = False
                elif via_auto:
                    is_lit = True
                elif (not opt.get("trigger_shadowed")
                        and all(bt in input_set for bt in opt["base"])):
                    is_lit = True
                elif group_default_lit:
                    is_lit = True
                else:
                    is_lit = False
                lit_flags.append(is_lit)

            last_lit_idx = -1
            for i, is_lit in enumerate(lit_flags):
                if is_lit:
                    last_lit_idx = i

            for i, (opt, _satisfied, via_auto, is_deselected, is_conflict) in enumerate(states):
                if not opt["base"]:
                    continue
                is_lit = lit_flags[i]

                for bt_idx, bt in enumerate(opt["base"]):
                    is_last_tag = (bt_idx == len(opt["base"]) - 1)
                    force_nl_here = is_last_tag and (i == last_lit_idx)
                    pending_front_entries.append(
                        (bt, True, True, len(opt["base"]), False, force_nl_here, depth)
                    )
                    pending_front_tags.add(bt)
                    pending_resolved_bases.add(bt)

                if is_lit:
                    for bt in opt["base"]:
                        if bt not in current_active_tags:
                            current_active_tags.add(bt)
                            implication_depth[bt] = depth + 1
                            pending_expansion_queue.append(bt)
                else:
                    pending_auto_out_ex.update(opt["base"])

            if not _has_base_resolution(states):
                options_only = [opt["base"] for opt in group["options"]]
                states_only = [
                    {"conflict": is_conflict, "suppressed": False}
                    for (_opt, _, _, _, is_conflict) in states
                ]
                group_key = tuple(tuple(base) for base in options_only)
                if group_key not in seen_pending:
                    seen_pending.add(group_key)
                    pending_groups.append({
                        "options": options_only,
                        "states": states_only,
                    })

        if (tag in input_set
                and tag_fired_any_group
                and tag not in pending_resolved_bases
                and tag not in pending_explicit_resolved_bases):
            pending_trigger_consumed.add(tag)

    pending_groups.sort(
        key=lambda g: (g["options"][0][0] if g["options"] and g["options"][0] else "")
    )

    return (pending_front_entries, pending_front_tags, pending_groups,
            pending_resolved_bases, pending_unresolved_bases,
            pending_explicit_resolved_bases, pending_trigger_consumed,
            pending_auto_out_ex)


def evaluate_contradictions(current_active_tags, contradictions, input_tags=None):
    if input_tags is None:
        input_tags = set(current_active_tags)

    orange_contradiction_tags = set()
    red_contradiction_tags = set()
    contradiction_front_groups = []

    for req_tags, req_tags_ordered, trig_tags, is_exclusive in contradictions:
        present_tags = req_tags.intersection(current_active_tags)
        seen_tags = req_tags.intersection(input_tags | current_active_tags)

        if is_exclusive:
            is_relevant = req_tags.issubset(seen_tags)
        else:
            is_relevant = len(seen_tags) >= 2

        if not is_relevant:
            continue

        if is_exclusive:
            active_conflict = req_tags.issubset(current_active_tags)
        else:
            active_conflict = len(present_tags) >= 2

        if not active_conflict:
            continue

        has_trigger = any(t in current_active_tags for t in trig_tags)
        group_list = [t for t in req_tags_ordered if t in present_tags]
        full_group_list = list(req_tags_ordered)
        contradiction_front_groups.append((group_list, full_group_list, is_exclusive))

        if has_trigger:
            red_contradiction_tags.update(present_tags)
        else:
            orange_contradiction_tags.update(present_tags)

    return contradiction_front_groups, red_contradiction_tags, orange_contradiction_tags


COLOR_NAMES = ("green", "yellow", "blue", "red", "violet", "turquoise", "orange", "white", "pink", "brown")

ANSI_COLORS = {
    "green": "\033[92m",
    "yellow": "\033[93m",
    "blue": "\033[94m",
    "red": "\033[91m",
    "violet": "\033[38;2;204;123;244m",
    "turquoise": "\033[36m",
    "orange": "\033[38;5;208m",
    "white": "\033[97m",
    "pink": "\033[38;2;255;105;180m",
    "brown": "\033[38;2;210;105;30m",
}
ANSI_UNDERLINE = "\033[4m"
ANSI_BOLD = "\033[1m"
ANSI_RESET = "\033[0m"

RICH_COLORS = {
    "green": "#55ff55",
    "yellow": "#ffff55",
    "blue": "#5588ff",
    "red": "#ff5555",
    "violet": "#cc7bf4",
    "turquoise": "#55ffff",
    "orange": "#ff8700",
    "white": "#ffffff",
    "pink": "#ff69b4",
    "brown": "#d2691e",
}


def build_view(input_string: str, dev_in: str = "", dev_ex: str = "",
               pending_excluded=(), pending_forced=(), out_ex=()):
    dev_in_tags = dev_in.strip().split()
    dev_ex_tags = set(dev_ex.strip().split())

    (config, raw_tags, current_active_tags, expanded_tags, implication_depth,
     combo_consumed, fired_combos) = expand_tags(
        input_string, dev_in_tags, exclude_tags=dev_ex_tags
    )
    (tag_mapping, pending_groups_by_trigger, blacklist,
     whitelist, underline_targets, canonical_tags_set, contradictions,
     combo_mappings, whitelist_explicit, canonical_requirements) = config

    combo_output_tags = {fc["good_tag"] for fc in fired_combos}

    input_tag_set = set(raw_tags)
    blacklist = blacklist.union(dev_ex_tags)

    current_active_tags = current_active_tags - dev_ex_tags

    input_tags_pre_ex = input_tag_set | dev_ex_tags

    active_tags_before_pending = set(current_active_tags)

    (pending_front_entries, pending_front_tags, _pending_groups,
     pending_resolved_bases, pending_unresolved_bases,
     pending_explicit_resolved_bases,
     pending_trigger_consumed,
     pending_auto_out_ex) = evaluate_pending(
        raw_tags, current_active_tags, implication_depth, pending_groups_by_trigger,
        pending_excluded=pending_excluded, pending_forced=pending_forced,
        good_requirements=canonical_requirements,
    )

    effective_out_ex = set(out_ex) | pending_auto_out_ex

    consumed_triggers = (
        pending_trigger_consumed
        - set(dev_in_tags)
        - canonical_tags_set
        - whitelist
    )

    suppressed_canonical = _suppressed_canonical_tags(canonical_requirements, current_active_tags)
    suppressed_canonical -= pending_front_tags
    suppressed_canonical -= pending_explicit_resolved_bases
    if suppressed_canonical:
        blacklist = blacklist.union(suppressed_canonical)

    pending_excluded_set = set(pending_excluded)
    if pending_excluded_set:
        for group in pending_groups_by_trigger.values():
            for grp in group:
                for opt in grp["options"]:
                    if tuple(opt["base"]) in pending_excluded_set:
                        for bt in opt["base"]:
                            if bt not in pending_groups_by_trigger:
                                blacklist.add(bt)

    all_picked_bases = (
        pending_resolved_bases
        | pending_unresolved_bases
        | pending_explicit_resolved_bases
    ) - dev_ex_tags

    for trigger_tag, groups in pending_groups_by_trigger.items():
        if not groups:
            continue
        any_active_group = False
        all_dead = True
        for grp in groups:
            inactive, _hits = _group_is_inactive(grp, active_tags_before_pending)
            if inactive:
                continue
            any_active_group = True
            for opt in grp["options"]:
                if all(bt in all_picked_bases for bt in opt["base"]):
                    all_dead = False
                    break
            if not all_dead:
                break
        if any_active_group and all_dead:
            if trigger_tag not in canonical_tags_set and trigger_tag not in whitelist:
                blacklist.add(trigger_tag)

    for base_tag in (pending_resolved_bases | pending_unresolved_bases):
        if base_tag in blacklist or base_tag in effective_out_ex:
            continue
        for canonical_tag, pos_groups, neg_set in tag_mapping.get(base_tag, []):
            if canonical_tag in blacklist:
                continue
            if not _requirements_met(pos_groups, neg_set, current_active_tags):
                continue
            expanded_tags.append((canonical_tag, True, False, 1, False, False, 1))

    _present_in_expanded = {e[0] for e in expanded_tags}
    for _rb in pending_explicit_resolved_bases:
        if _rb in _present_in_expanded:
            continue
        if _rb in blacklist or _rb in effective_out_ex:
            continue
        expanded_tags.append((_rb, False, False, 0, False, False, 0))
        _present_in_expanded.add(_rb)

    contradiction_active = current_active_tags - pending_trigger_consumed
    contradiction_front_groups, red_contradiction_tags, orange_contradiction_tags = evaluate_contradictions(
        contradiction_active, contradictions, input_tags=input_tags_pre_ex
    )

    # Check combo_consumed before blacklist so productive combo sources
    # remain green even if they also act as an unused pending trigger.
    colored_input = []
    for tag in raw_tags:
        is_dev_in = tag in dev_in_tags
        is_preserved = tag in whitelist or tag in canonical_tags_set

        if is_dev_in:
            colored_input.append((tag, "white"))
        elif tag in red_contradiction_tags:
            colored_input.append((tag, "red"))
        elif tag in orange_contradiction_tags:
            colored_input.append((tag, "orange"))
        elif tag in combo_consumed and not is_preserved:
            colored_input.append((tag, "green"))
        elif tag in blacklist:
            colored_input.append((tag, "red"))
        elif tag in pending_groups_by_trigger:
            colored_input.append((tag, "blue"))
        elif tag in tag_mapping and not is_preserved:
            has_active = any(
                _requirements_met(pos_groups, neg_set, current_active_tags)
                for _, pos_groups, neg_set in tag_mapping[tag]
            )
            colored_input.append((tag, "green" if has_active else "violet"))
        else:
            colored_input.append((tag, "violet"))

    contradiction_front_groups_sorted = sorted(
        contradiction_front_groups,
        key=lambda g: (g[0][0] if g[0] else "")
    )

    contradiction_front_entries = []
    front_contradiction_tags = set()

    for group, _full_group, is_exclusive in contradiction_front_groups_sorted:
        tokens = []
        if is_exclusive:
            tokens.append("|")
        for t in group:
            tokens.append(t)
        if is_exclusive:
            tokens.append("|")

        for idx, t in enumerate(tokens):
            is_last = (idx == len(tokens) - 1)
            is_whitelisted_flag = False if t in ("|",) else (t in whitelist)
            contradiction_front_entries.append((t, False, False, 0, is_whitelisted_flag, is_last, 0))
            if t not in ("/", "|"):
                front_contradiction_tags.add(t)

    pending_entries_grouped = []
    _cur_pending_group = []
    for entry in pending_front_entries:
        _cur_pending_group.append(entry)
        if entry[5]:
            pending_entries_grouped.append(_cur_pending_group)
            _cur_pending_group = []
    if _cur_pending_group:
        pending_entries_grouped.append(_cur_pending_group)

    pending_entries_grouped.sort(key=lambda g: (g[0][0] if g else ""))

    pending_front_entries = [e for g in pending_entries_grouped for e in g]

    top_reserved_tags = front_contradiction_tags.union(pending_front_tags)

    remaining_expanded = [item for item in expanded_tags if item[0] not in top_reserved_tags]
    remaining_expanded.sort(key=lambda item: item[0])

    final_expanded_tags = (
        contradiction_front_entries +
        pending_front_entries +
        remaining_expanded
    )

    tag_origins = {}
    for item in final_expanded_tags:
        tag, is_mapped, is_pending, split_count, is_whitelisted, _, depth = item
        if tag in ("/", "|"):
            continue

        if tag not in tag_origins:
            is_combo_output = tag in combo_output_tags
            tag_origins[tag] = {
                "has_unaffected": (tag in input_tag_set),
                "has_mapped": is_combo_output,
                "has_pending": False,
                "has_whitelisted": False,
                "has_combo": is_combo_output,
                "max_split": 0,
                "min_depth": depth,
            }
        else:
            tag_origins[tag]["min_depth"] = min(tag_origins[tag]["min_depth"], depth)

        if is_whitelisted:
            tag_origins[tag]["has_whitelisted"] = True

        if is_pending:
            tag_origins[tag]["has_pending"] = True
            tag_origins[tag]["has_mapped"] = True
            tag_origins[tag]["max_split"] = max(tag_origins[tag]["max_split"], split_count)
        elif is_mapped:
            tag_origins[tag]["has_mapped"] = True
            tag_origins[tag]["max_split"] = max(tag_origins[tag]["max_split"], split_count)

    for tag in pending_explicit_resolved_bases:
        if tag in tag_origins:
            tag_origins[tag]["has_mapped"] = True

    final_tags = []
    seen = set()
    colored_output = []
    last_emittable_idx = None

    for idx_entry, (tag, _, _is_pending_source, _, _, is_group_end, _) in enumerate(final_expanded_tags):
        if tag in ("/", "|"):
            final_tags.append(tag)

            is_pending_delimiter = False
            if 0 < idx_entry < len(final_expanded_tags) - 1:
                prev_is_pending = final_expanded_tags[idx_entry - 1][2]
                next_is_pending = final_expanded_tags[idx_entry + 1][2]
                if prev_is_pending and next_is_pending:
                    is_pending_delimiter = True

            if is_pending_delimiter:
                delim_color = "blue"
            else:
                delim_color = "red" if any(t in red_contradiction_tags for t in front_contradiction_tags) else "orange"

            colored_output.append((tag, delim_color, False, is_group_end))
            continue

        if tag in blacklist or tag in effective_out_ex or tag in seen or tag in consumed_triggers:
            if is_group_end and last_emittable_idx is not None:
                pt, pc, pu, _ = colored_output[last_emittable_idx]
                colored_output[last_emittable_idx] = (pt, pc, pu, True)
            continue

        seen.add(tag)
        final_tags.append(tag)

        origins = tag_origins[tag]

        if tag in dev_in_tags:
            base_color = "white"
        elif tag in red_contradiction_tags:
            base_color = "red"
        elif tag in orange_contradiction_tags:
            base_color = "orange"
        elif origins["min_depth"] > 0:
            base_color = "pink"
        elif origins["has_unaffected"] and origins["has_mapped"]:
            base_color = "turquoise"
        elif origins["has_combo"]:
            base_color = "brown"
        elif origins["has_pending"]:
            base_color = "blue"
        elif origins["has_mapped"] and origins["max_split"] > 1:
            base_color = "yellow"
        elif origins["has_mapped"]:
            base_color = "green"
        elif origins["has_whitelisted"] and tag in whitelist_explicit:
            base_color = "white"
        else:
            base_color = "violet"

        is_underline = tag in underline_targets
        colored_output.append((tag, base_color, is_underline, is_group_end))
        last_emittable_idx = len(colored_output) - 1

    return {
        "raw_tags": raw_tags,
        "colored_input": colored_input,
        "final_tags": final_tags,
        "colored_output": colored_output,
    }


def _expand_chain(start_tag, tag_mapping, whitelist, canonical_tags_set,
                  output_color, underline_targets, active_tags=None):
    visited = set()
    steps = []
    current_step = [start_tag]
    steps.append([(start_tag, output_color.get(start_tag, "violet"), start_tag in underline_targets)])
    while current_step:
        next_step = []
        for t in current_step:
            if t in visited:
                continue
            visited.add(t)
            if t in tag_mapping:
                if t in whitelist or t in canonical_tags_set:
                    if t not in next_step:
                        next_step.append(t)
                for canonical_tag, pos_groups, neg_set in tag_mapping[t]:
                    if canonical_tag == t:
                        continue
                    if active_tags and not _requirements_met(pos_groups, neg_set, active_tags):
                        continue
                    if canonical_tag not in next_step:
                        next_step.append(canonical_tag)
        if next_step:
            next_step = [nt for nt in next_step if nt in output_color]
            if not next_step or set(next_step).issubset(set(current_step)):
                break
            step_with_colors = [
                (nt, output_color.get(nt, "violet"), nt in underline_targets)
                for nt in next_step
            ]
            steps.append(step_with_colors)
            current_step = next_step
        else:
            break
    return steps


def build_pathway(input_string: str, dev_in: str = "", dev_ex: str = "",
                  pending_excluded=(), pending_forced=(), out_ex=()):
    dev_in_tags = dev_in.strip().split()
    dev_ex_tags = set(dev_ex.strip().split())

    (config, raw_tags, current_active_tags, _expanded_tags, _implication_depth,
     _combo_consumed, fired_combos) = expand_tags(
        input_string, dev_in_tags, exclude_tags=dev_ex_tags
    )
    (tag_mapping, pending_groups_by_trigger, blacklist,
     whitelist, underline_targets, canonical_tags_set, contradictions,
     _combo_mappings, _whitelist_explicit, canonical_requirements) = config

    view = build_view(input_string, dev_in, dev_ex,
                      pending_excluded=pending_excluded,
                      pending_forced=pending_forced,
                      out_ex=out_ex)
    output_color = {}
    output_underline = {}
    for tag, color, underline, _ in view["colored_output"]:
        if tag not in ("/", "|"):
            output_color[tag] = color
            output_underline[tag] = underline
    input_color = dict(view["colored_input"])

    current_active_after_ex = current_active_tags - dev_ex_tags

    suppressed_canonical = _suppressed_canonical_tags(canonical_requirements, current_active_after_ex)
    blacklist_full = blacklist.union(dev_ex_tags).union(suppressed_canonical)

    input_tags_pre_ex = set(raw_tags) | dev_ex_tags
    input_set = set(raw_tags)
    pending_excluded_set = set(pending_excluded)

    contradiction_groups = []
    seen_cg = set()
    for req_tags, req_tags_ordered, trig_tags, is_exclusive in contradictions:
        seen_tags = req_tags.intersection(input_tags_pre_ex | current_active_tags)
        is_relevant = req_tags.issubset(seen_tags) if is_exclusive else (len(seen_tags) >= 2)
        if not is_relevant:
            continue

        full_group = list(req_tags_ordered)
        key = (tuple(full_group), is_exclusive)
        if key in seen_cg:
            continue
        seen_cg.add(key)

        present_after = req_tags.intersection(current_active_after_ex)
        still_triggered = req_tags.issubset(current_active_after_ex) if is_exclusive else len(present_after) >= 2
        has_trigger = any(t in current_active_after_ex for t in trig_tags)
        severity = ("red" if has_trigger else "orange") if still_triggered else None

        targets = [
            (t, output_color[t], output_underline.get(t, t in underline_targets))
            for t in full_group
            if t in output_color
        ]

        contradiction_groups.append({
            "group": full_group,
            "is_exclusive": is_exclusive,
            "targets": targets,
            "still_triggered": still_triggered,
            "severity": severity,
        })
    contradiction_groups.sort(key=lambda g: g["group"])

    def is_preserved(tag):
        return tag in whitelist or tag in canonical_tags_set

    lines = []
    blacklisted_tags = []
    cancelled_pending = []
    whitelist_untouched = []
    violet_untouched = []
    implication_from_absence = []

    seen_sources = set()
    for tag in raw_tags:
        if tag in seen_sources:
            continue
        seen_sources.add(tag)

        was_pending_trigger = False

        if tag in pending_groups_by_trigger:
            was_pending_trigger = True
            targets = []
            seen_target_names = set()
            option_groups = []
            cancelled_by = []

            def _add_target(t):
                if t in seen_target_names or t not in output_color:
                    return
                seen_target_names.add(t)
                targets.append((t, output_color[t], output_underline.get(t, t in underline_targets)))

            for group in pending_groups_by_trigger[tag]:
                inactive, hits = _group_is_inactive(group, current_active_after_ex)
                if inactive:
                    for h in hits:
                        if h not in blacklist_full and h in output_color:
                            cancelled_by.append(h)
                    continue

                states, _any_satisfied = _resolve_pending_options(
                    group["options"], current_active_after_ex
                )

                explicit_auto_in_input = _group_explicitly_resolved_by_input(
                    group, input_set | current_active_after_ex
                )

                if not explicit_auto_in_input and not _has_base_resolution(states):
                    options_only = [opt["base"] for opt in group["options"]]
                    states_only = []
                    for opt, _, _, _, is_conflict in states:
                        is_suppressed = any(
                            _is_suppressed_canonical(bt, canonical_requirements, current_active_after_ex)
                            for bt in opt["base"]
                        )
                        states_only.append({
                            "conflict": is_conflict,
                            "suppressed": is_suppressed,
                        })
                    option_groups.append({
                        "options": options_only,
                        "states": states_only,
                    })

                for opt, _satisfied, _via_auto, is_deselected, _is_conflict in states:
                    if is_deselected:
                        continue
                    if tuple(opt["base"]) in pending_excluded_set:
                        continue
                    for bt in opt["base"]:
                        _add_target(bt)

            if targets or option_groups:
                lines.append({
                    "kind": "pending",
                    "source": tag,
                    "source_color": input_color.get(tag, "blue"),
                    "targets": targets,
                    "option_groups": option_groups,
                    "note": None,
                })
            elif cancelled_by:
                cancelled_pending.append({"tag": tag, "cancelled_by": sorted(set(cancelled_by))})
            else:
                blacklisted_tags.append(tag)

        if tag in tag_mapping:
            chain_steps = _expand_chain(
                tag, tag_mapping, whitelist, canonical_tags_set,
                output_color, underline_targets,
                active_tags=current_active_after_ex,
            )

            if len(chain_steps) > 1:
                lines.append({
                    "kind": "multi",
                    "source": tag,
                    "source_color": input_color.get(tag, "violet"),
                    "steps": chain_steps,
                    "note": None,
                })
                continue

            preserved = is_preserved(tag)
            targets = []

            if preserved and tag in output_color:
                targets.append((tag, output_color[tag], output_underline.get(tag, tag in underline_targets)))

            active_mapped = _active_mappings(tag, tag_mapping, current_active_after_ex)
            for mt in active_mapped:
                if mt == tag or mt not in output_color:
                    continue
                targets.append((mt, output_color[mt], output_underline.get(mt, mt in underline_targets)))

            distinct_targets = {t for t, _, _ in targets if t != tag}
            if distinct_targets:
                kind = "implication" if preserved else ("many" if len(active_mapped) > 1 else "one")
                lines.append({
                    "kind": kind,
                    "source": tag,
                    "source_color": input_color.get(tag, "violet"),
                    "targets": targets,
                    "note": None,
                })
                continue

        if was_pending_trigger:
            continue

        if tag in blacklist_full or tag not in output_color:
            blacklisted_tags.append(tag)
            continue

        color = output_color[tag]
        if color == "white":
            whitelist_untouched.append(tag)
        elif color == "violet":
            violet_untouched.append(tag)
        else:
            lines.append({
                "kind": "flagged",
                "source": tag,
                "source_color": input_color.get(tag, color),
                "targets": [(tag, color, output_underline.get(tag, tag in underline_targets))],
                "note": None,
            })

    for fc in fired_combos:
        canonical_tag = fc["good_tag"]
        if fc["is_implication"]:
            implication_from_absence.append({
                "tag": canonical_tag,
                "implicated_by_absence": sorted(fc["implicated_by_absence"]),
            })
            continue

        consumed = fc["consumed"]
        source_tags = [
            (c, input_color.get(c, "violet"), c in underline_targets)
            for c in sorted(consumed)
        ]
        target_color = output_color.get(canonical_tag, "brown")
        targets = [(canonical_tag, target_color, canonical_tag in underline_targets)]
        lines.append({
            "kind": "combo",
            "source": canonical_tag,
            "source_color": target_color,
            "source_tags": source_tags,
            "targets": targets,
            "note": None,
        })

    lines.sort(key=lambda entry: entry["source"])
    blacklisted_tags.sort()
    cancelled_pending.sort(key=lambda entry: entry["tag"])
    whitelist_untouched.sort()
    violet_untouched.sort()
    implication_from_absence.sort(key=lambda e: e["tag"])

    return {
        "lines": lines,
        "blacklisted": blacklisted_tags,
        "cancelled_pending": cancelled_pending,
        "whitelist_untouched": whitelist_untouched,
        "violet_untouched": violet_untouched,
        "contradiction_groups": contradiction_groups,
        "implication_from_absence": implication_from_absence,
    }


def process_and_display(input_string: str, dev_in: str = "", dev_ex: str = ""):
    view = build_view(input_string, dev_in, dev_ex)

    colored_input_tags = [f"{ANSI_COLORS[color]}{text}{ANSI_RESET}" for text, color in view["colored_input"]]
    colored_output_tags = [
        f"{ANSI_UNDERLINE if underline else ''}{ANSI_COLORS[color]}{text}{ANSI_RESET}"
        for text, color, underline, _ in view["colored_output"]
    ]
    force_newlines_output = [force_nl for _, _, _, force_nl in view["colored_output"]]

    os.system('cls' if os.name == 'nt' else 'clear')

    print(f"\n{ANSI_BOLD}INPUT:{ANSI_RESET}")
    print_wrapped_tags(colored_input_tags, view["raw_tags"], force_newlines=[False] * len(view["raw_tags"]))
    print()

    print(f"{ANSI_BOLD}OUTPUT:{ANSI_RESET}")
    print_wrapped_tags(colored_output_tags, view["final_tags"], force_newlines=force_newlines_output)
    print()


if __name__ == "__main__":
    from app import run_interactive_app

    input_string = load_input_string()

    dev_ex = ""
    dev_in = ""

    input_string, dev_in, dev_ex = run_interactive_app(input_string, dev_in, dev_ex)
    process_and_display(input_string, dev_in, dev_ex)