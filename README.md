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