```markdown
# tag-processor

A rule-driven **metadata & tag normalization engine** with an interactive
terminal UI, built for standardizing raw, inconsistent tags from arbitrary
sources into a clean canonical taxonomy.

It ingests a raw tag list (`input.txt`), evaluates declarative normalization
rules from `tags.json`, and renders the standardized output in real time—with
interactive disambiguation, conflict detection, combo collapsing, rule
implication chains, and a visual **pathway** dependency graph.

---

## Files

| File | Purpose |
|---|---|
| `app.py` | Textual TUI: interactive viewer, conflict resolver, and rule editor |
| `processor.py` | Core engine: DSL parser, graph expansion, view & pathway builders |
| `tags.json` | Declarative rule database defining the canonical taxonomy |
| `input.txt` | Raw input metadata tags to normalize |

---

## Requirements

- Python 3.10+
- [`textual`](https://github.com/Textualize/textual)

```bash
pip install textual
```

---

## Running

```bash
python app.py
# or:
python processor.py
```

Both entry points load `input.txt`, launch the interactive Textual TUI, and print
the final normalized plain-text output to the terminal upon exit.

Programmatic entry point:

```python
run_interactive_app(input_string, dev_in="", dev_ex="") -> (input, dev_in, dev_ex)
```

---

## Interactive Controls

### Keyboard

| Key | Action |
|---|---|
| `q` | Finish and exit |
| `c` | Copy the current normalized `OUTPUT` to the clipboard (alphabetically grouped) |
| `r` | Reload `input.txt` and clear `dev_in` / `dev_ex` / `out_ex` / resolved state |
| `space` | Soft reset (reload `input.txt` while preserving runtime overrides & choices) |
| `i` | Toggle **Isolate mode** |
| `t` | Toggle **Trigger mode** |
| `h` | Toggle **Hide underlined** canonical/whitelisted tags from `OUTPUT` |
| `p` | Toggle **Pathway view** (dependency graph of source → target rules) |
| `u` | Undo the last action (up to 50 steps) |
| `z` | Clear `out_ex` and reset resolved pending groups |

### Mouse

| Click | Action on a tag chip |
|---|---|
| **Left** | Copy tag to clipboard (or in Isolate mode, exclude it via `dev_ex`) |
| **Middle** | Stage tag into `ADD TO JSON` / `ADD TO PENDING` / trigger fields |
| **Right** | Highlight forward, reverse, cancel, and absence-implication links |

Middle-click staging targets adapt to the active mode:

| Mode | Middle-click stages into |
|---|---|
| Normal | `ADD TO JSON` (`canonical_mappings`) |
| Isolate mode | `ADD TO PENDING` (new pending disambiguation group) |
| Trigger mode | `aliases` / `trigger_tags` field of the staged rule |

---

## Color Legend

### `INPUT` colors

| Color | Meaning |
|---|---|
| white | `dev_in` injected tag |
| red | Triggered contradiction or blacklisted/dropped tag |
| orange | Contradiction present without trigger |
| green | Consumed/mapped productively by a mapping or combo |
| blue | Pending disambiguation trigger |
| violet | Passthrough / unmapped tag |

### `OUTPUT` colors

| Color | Meaning |
|---|---|
| white | `dev_in` or explicit `whitelist` tag |
| red | Active contradiction with trigger (`red` severity) |
| orange | Active contradiction without trigger (`orange` severity) |
| green | Produced by a single-target mapping |
| yellow | Produced by a multi-target split mapping |
| brown | Combo output or implied-by-absence tag |
| pink | Produced via multi-step implication (`depth > 0`) |
| blue | Pending disambiguation option |
| turquoise | Tag is both preserved in input and mapped |
| violet | Unmapped passthrough |

Underlining indicates tags belonging to the **canonical** (`@` keys) or
**whitelist** sets. Press `h` to hide underlined entries from `OUTPUT`.

---

## The `tags.json` DSL

Rules are defined in five top-level sections:

```json
{
  "canonical_mappings": { ... },
  "pending": { ... },
  "contradiction": { ... },
  "blacklist": "tag1 tag2 ...",
  "whitelist": "tag1 tag2 ..."
}
```

*(Note: `"good_to_bad"` is also accepted as a legacy alias for `"canonical_mappings"`.)*

### `canonical_mappings`

Maps a canonical tag (`@name`) to aliases, conditional requirements, and
multi-tag combos:

```json
"@mountain": "mountains alpine_peak mountain_range | -underwater",
"@golden_hour": "warm_sunset_light dusk_glow | -night_sky",
"@night_sky": "[stars moon] astrophotography",
"@natural_lighting": "[-artificial_lighting -studio_strobe]"
```

Value grammar:

- **Plain aliases** — whitespace-separated source tokens that normalize to `@name`.
- **`|`** — separates aliases (left) from context requirements (right).
- **`-tag`** — negative requirement (rule applies only if `tag` is absent).
- **`a/b`** — logical OR alternatives.
- **`[ ... ]`** — **combo rule**:
  - `[a b]` — consumes both `a` and `b` to emit `@name`.
  - `[a/b c]` — consumes (`a` or `b`) and `c`.
  - `[-a -b]` — **implication from absence**: consumes nothing and emits `@name`
    whenever all listed tags are absent. Right-clicking such a tag displays which
    absent tags implied it.

### `pending`

Defines disambiguation groups (`@option1/@option2`) activated by triggers and
optional context clauses:

```json
"@wildlife{nature|outdoor}/@domestic_animal{indoor|pet}": "fauna creature | -illustration",
"@portrait/@group_photo": "person_present people_tag",
"@vector_art/@raster_art": "[digital_art/illustration -photography]"
```

Key grammar:

- `/` separates mutually competing candidate options.
- `{ ... }` attaches auto-selection or auto-deselection rules to an option:
  - `{a|b}` — auto-select if `a` or `b` is active (whitespace = AND, `/` = OR).
  - `{-|a|b}` — weak deselect if `a` or `b` is active.
  - `{--|a|b}` — strong deselect (overrides positive selection).

Value grammar:

- `triggers | requirements`
- Triggers inside `[...]` expand `a/b` alternatives and treat `-c` as a
  group-wide cancellation guard.
- Triggers outside `[...]` are matched verbatim so composite tokens like
  `web/print` stay intact.

### `contradiction`

Flags mutually incompatible tags and optionally escalates severity when a
context trigger is active:

```json
"@indoor/@outdoor": "natural_light architectural_interior",
"|@daytime/@nighttime|": "long_exposure"
```

- `/` or whitespace separates conflicting tags.
- Wrapping in `|...|` marks the contradiction as **exclusive** (all members must
  be present to trigger).
- If any trigger tag in the value is active, the conflict renders **red**;
  otherwise **orange**.

### `blacklist` / `whitelist`

Space-separated tag lists:

- **blacklist** — noise/metadata tags stripped from `OUTPUT`.
- **whitelist** — protected tags preserved verbatim and underlined in `OUTPUT`.

---

## Runtime State (`STATUS`)

The bottom status panel tracks active runtime overrides:

```text
dev_in:   tags forced into the input pipeline
dev_ex:   tags hard-excluded from the input pipeline
out_ex:   tags excluded from output visibility
resolved: bases committed from resolved pending groups
```

---

## Domain Agnosticism

While the bundled `tags.json` provides a general photography and digital-asset
taxonomy as a working example, the engine makes no assumptions about the
underlying domain. You can swap `tags.json` to normalize e-commerce product
attributes, research dataset labels, document taxonomies, or any other
whitespace-delimited metadata vocabulary.
```

---

## File Layout

Place all five files in the same directory:

```
your-project/
├── app.py
├── processor.py
├── tags.json
├── input.txt
└── README.md
```

Then run:

```bash
pip install textual
python app.py
```
