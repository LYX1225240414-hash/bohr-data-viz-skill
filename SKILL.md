---
name: publication-figure-builder
description: Build a publication-ready figure from a research table as a vector SVG. Use when a case ships data and expects charts that match the data structure, carry units and an explicit error definition, stay readable at single-column width and in greyscale, and can be audited back to the source rows. Standard library only, deterministic, no plotting package and no rasterisation step.
---

# Publication figure builder

One command turns a data table into a vector figure plus the three artifacts a
reviewer needs: the figure itself, a self-contained caption, and an audit file
that re-reads the rendered SVG and checks every mark against the data.

## When to use / when not

Use it for: group comparison, distribution comparison, association, trend.

Not for: image post-processing, panel assembly of raster micrographs, slide
layout, experiment design. This skill draws data, it does not decorate.

## Resources

| Path | Purpose |
|---|---|
| `scripts/figure_pipeline.py` | chart builder + spec auditor, Python 3.8+, standard library only |
| `example/case_sample.json` | UCI Iris subset with one missing cell and one duplicate row, illustrative only |

No third-party package is imported, so there is nothing to install and nothing
that can fail at load time in a bare container.

## Invocation

```bash
python3 /skills/weekly-skill/scripts/figure_pipeline.py --input /input/case.json --out /app/output
```

| Flag | Effect |
|---|---|
| `--chart bar\|box\|scatter\|line\|auto` | force the chart type; `auto` picks from the data shape |
| `--field <column>` | value field to plot |
| `--by <column>` | grouping field |
| `--x <column>` | x field for scatter and line |
| `--width single\|1.5\|double` | 85 mm, 120 mm or 180 mm canvas |
| `--err se\|sd\|ci\|none` | error bar definition, default `se` |

Exit `0` ok, `2` no input, `3` no usable table/field. Runs in well under a
second; no clock, no random seed, no network.

## Chart selection rule (`--chart auto`)

| Data shape | Chart | Why this and not the alternative |
|---|---|---|
| one categorical + one continuous, ≤8 categories | bar of means with error bars | length is read more accurately than angle, so a pie chart is not used |
| one categorical + one continuous, many categories or skewed | box plot | a mean bar would hide spread and outliers |
| two continuous | scatter with an OLS line | shows the pair structure that a bar cannot |
| ordered x + continuous y | line | preserves ordering; no smoothing and no dual axis |

When a case names a chart, that choice is honoured and the audit still runs.

## Output contract

| File | Contents |
|---|---|
| `figures/<chart>_<field>.svg` | SVG 1.1 vector, canvas declared in millimetres, `viewBox` in px |
| `caption.md` | what is plotted, n, error bar definition, group sizes, missing-value policy |
| `figure_check.json` | `ok`, `issues[]`, `spec{canvas_mm, fonts, strokes, palette, format}`, `evidence{xml_valid, min_font_pt, font_families, distinct_fills, luminances, marks_checked, bars_from_zero}` |
| `result.json` | `case_id`, `status`, `contract_fields`, `outputs`, `summary`, `sources`, `uncertainty` |
| `run_log.json` | input, detected frames, chosen chart/field/group |

`result.json.outputs` fills each field of the case `output_contract` by name;
without a declared contract the fallback names are `figure / caption /
figure_check / status`.

## Export spec (enforced, then audited)

| Item | Value | Why |
|---|---|---|
| format | SVG 1.1, vector | dpi does not apply; the journal can scale it without resampling |
| canvas | 85 / 120 / 180 mm | single column, 1.5 column, double column |
| axis label font | 8 pt | readable after scaling to 85 mm |
| tick font | 7.2 pt | above the 7 pt floor |
| axis stroke | 0.75 pt | prints as a hairline, not a bar |
| data stroke | 1.0 pt | visible at column width |
| font stack | DejaVu Sans → Source Han Sans → Noto Sans CJK SC → Arial | a CJK face is named so Chinese labels do not fall back to tofu |
| palette | Okabe-Ito | distinguishable under deuteranopia |
| baseline | bars start at zero | a truncated bar axis exaggerates differences |

## Audit (this is the part that is usually missing)

After writing the SVG the file is **read back** and checked:

1. **Well-formed XML** — a figure that cannot be parsed cannot be used.
2. **Minimum font size** — any text below 7 pt is reported as an issue.
3. **Font family declared** — no reliance on an implicit default.
4. **Greyscale separation** — the palette luminance values are compared; two
   series within 0.05 luminance are reported, because they merge in print.
5. **Zero baseline on bars** — every bar must carry `data-baseline="0"`.
6. **Mark-to-data reconciliation** — every mark carries `data-value` (raw) or
   `data-aggregate` (mean / median / q1 / q3) plus `data-key`; the audit
   recomputes that statistic from the source column and compares. Scatter and
   line points are matched against the source pairs. A figure whose marks do not
   match the table is returned as `partial` with the mismatch list.

Because of step 6 the chain "data → figure" is machine-checkable instead of
asserted.

## Failure handling

| Symptom | Action |
|---|---|
| exit 2, no case.json | locate the real input under `/input` and pass `--input` |
| exit 3, no numeric field | report the available columns and ask for `--field` explicitly |
| exit 3, fewer than 3 complete pairs for a scatter | switch to a box plot per group, or state that the pair set is too small |
| `issues` contains a luminance warning | fewer series per panel, or switch to a shape/line-style encoding |
| `issues` contains a mark mismatch | do not present the figure; the mismatch list names the field and the value |
| a group has fewer than 2 values | that group is dropped from the summary and the drop is visible as an absent bar |

Never ship a figure whose audit is not `ok` without saying so.

## Minimal example

```bash
python3 scripts/figure_pipeline.py --input example/case_sample.json --out /tmp/demo \
  --chart bar --field petal_length_cm --by species
# chart=bar field=petal_length_cm rows=46 marks=3 issues=0 status=ok
```

Produces an 85 × 61 mm SVG, three bars from a zero baseline, standard-error
bars, Okabe-Ito fills with luminances 0.152 / 0.257 / 0.416 (separable in
greyscale), and a caption naming n=15 per group. The audit recomputes each bar
mean from the 45 usable rows and confirms all three. Output shown is
illustrative and is not a formal case result.

## Limits

- Vector only. No PNG export: rasterising would need a renderer, and a vector
  file already satisfies "300 dpi or vector".
- One panel per run; multi-panel faceting is not implemented.
- No colour-vision simulation, only luminance separation plus a palette chosen
  for deuteranopia.
- Error bars are computed from the plotted subset; if the case defines its own
  error, pass it through the data rather than letting the default apply.
