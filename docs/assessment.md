# Assessing a run against observations

Everything else in verdance measures a city. This part measures the
measurement: whether a building the run calls compliant is compliant, how far
the published pass rate moves once that error is accounted for, and how much of
the figure was the analyst's choice of settings rather than the city's greenery.

It is deliberately separate from `verdance validate`, which checks the
*inputs* — that a tree file is in the CRS it claims, that a canopy raster holds
what it says. This checks the *output*.

!!! note "What verdance can and cannot supply"

    The machinery here is complete and runs today; the reference observations
    are not something software can provide. verdance ships no field data, and
    a published cross-city validation of the 3-30-300 rule needs surveyed
    window views, interpreted imagery or lidar, and walked routes in each city
    assessed. What follows is the apparatus for that work, and one half of it —
    how far a city's pass rate moves under settings the rule leaves open —
    needs no field work at all and applies to every study.

## The half that needs no field work

The rule fixes three numbers and leaves open what each is measured over: trees
nearby or trees in view, the canopy of the neighbourhood or of the building's
own surroundings, a straight line or a walk. Each choice is defensible, each
moves the answer, and a study that publishes one pass rate has silently made
all three.

```bash
verdance assess -c config.yaml
```

On a 400-building fixture the combined pass rate ran from **3.8% to 21.0%**
across the eight combinations an ordinary run already publishes columns for — a
span of 17 points. The report gives the span, every combination behind it, and
the parts of the rule the run published only one setting for, which it
therefore cannot vary. The span is **not** a confidence interval: every combination is measured
over the same census of buildings, so none of the spread is sampling error.

## The half that does

### 1. Draw the sample, and record the protocol

```bash
verdance sample -c config.yaml --size 400 \
  --strata city --strata built_form \
  --holdout Kolkata --holdout Bogota --city_column city \
  --allocation proportional --min_per_stratum 30 --seed 7
```

This writes `<output>/assessment/protocol.json` and `sample.csv`. The protocol
records the strata, the allocation, the seed, the cities reserved for
evaluation and a fingerprint of the table sampled; the draw is deterministic in
(seed, strata, sorted ids), so `verdance assess` can redraw it and confirm that
the units examined are the units it chose. A sample reshaped once the results
were in no longer matches its protocol, and the report says so instead of
reporting an accuracy it cannot support.

Three things the design decides:

- **Strata.** Sample the kinds of place the study contains rather than the
  kinds it finds convenient: high-rise and low-rise districts, informal
  settlements, dry climates, steep terrain, islands. Every populated stratum
  gets at least `--min_per_stratum` units, because a stratum sampled at its
  proportional share often cannot support an estimate of its own.
- **Allocation.** `proportional` needs no weighting to read; `equal` is what a
  comparison *between* strata needs; `neyman` buys the tightest overall
  interval and starves the small strata.
- **The holdout.** Whole cities, named before anything is tuned. The report
  cites the protocol's date and lists them.

### 2. Observe

Fill in the reference columns of `sample.csv` from the field work. One row per
examined unit:

| Column | What it holds |
| --- | --- |
| `building_id` | the unit, as the published table keys it |
| `ref_trees` | trees in view from the home's windows, counted on site or from street-level imagery |
| `ref_canopy_pct` | the neighbourhood's canopy share, interpreted from imagery or measured from local lidar |
| `ref_walk_m` | the walk to a verified entrance, traced on the ground |
| `survey_date`, `source`, `completeness` | when, by whom, and how complete |

What the surveyor records is a measurement, never a verdict: the reference
flag is derived from the reference value at the same threshold the run uses, so
a sample taken under one assumption can be re-read under another. A part of
the rule left unobserved is unknown, not a failure — and the whole rule is
unknown for a building where one of its three parts was not looked at.

### 3. Assess

```bash
verdance assess -c config.yaml \
  --reference assessment/sample.csv --protocol assessment/protocol.json \
  --city_column city --min_examined 50 --max_half_width 5
```

## What comes out

The reference sample is drawn *within the mapped classes* — the buildings the
run published as passing, as failing, and as unevaluable — so each class can be
sampled at a rate the analyst chooses rather than at the rate it happens to
occur. Everything is then weighted back to the population by `W = N / N_total`,
following [Olofsson et al.
(2014)](https://doi.org/10.1016/j.rse.2014.02.015). Three numbers come out of
that design, and they answer different questions:

| | Question | One minus it |
| --- | --- | --- |
| **User's accuracy** of the pass class | of the buildings the run calls passing, how many really pass | the false-pass rate |
| **Producer's accuracy** of the pass class | of the buildings that really pass, how many the run finds | the false-fail rate |
| **Corrected pass rate** | what share of the city really passes | — |

The corrected rate is the figure a city should be compared on, and it is not
the published one. With the sample drawn one way, the raw share of the sample
is an artefact of the design: a study that examines every published pass and
one failure in eighteen might see 56.7% of its sample pass where the city's
rate is 17.0% ± 7.6.

User's accuracy uses Wilson score intervals rather than `p ± z·√(p(1−p)/n)`:
the textbook interval runs past 0 and 1, and collapses to zero width exactly
where an assessment most needs one — a sample in which every unit agreed. "No
errors in 40 units" gives a 95% Wilson interval of 91.2–100%, not certainty.
Stratified population estimates (the corrected pass rate, overall accuracy, and
producer's accuracy) use Olofsson et al.'s stratified normal intervals clamped
to [0, 1].

The report also separates the disagreements that are **threshold effects**: a
building the run puts at 29% canopy and the surveyor at 31% is the threshold
falling inside the measurement's own error, and should not be read in the same
breath as a building the run puts at 60% and the surveyor at 5%.

### Where the evidence runs out

The last section names every figure that cannot carry a comparison between
cities, and why — too few units examined, an interval wider than the
differences being claimed (`--max_half_width`, in percentage points), a sample
that misses part of the study, or a part of the rule the run published
only one setting for. A figure listed there should not be used to compare this study
with another one.

## A locally adopted target, beside the rule

In a dry city, tree canopy is the wrong thing to ask for. An arid-climate
municipality may adopt a vegetation-cover target met by drought-adapted shrub,
irrigated grass or shade structures, and meeting it is a real achievement that
is not a 30% canopy share. Both get published, labelled as what they are:

```yaml
local_target:
  name: 20% vegetation cover
  column: NDVI
  threshold: 0.2
  comparison: ge          # ge: reach it; le: stay under it
  units: index
  adopted_by: Dubai Municipality
  note: Counts drought-adapted shrub and irrigated grass, not only tree canopy.
```

Merge then publishes `meets_local_target` beside the rule's flags, with its own
pass rate and denominators, and records the target in the table's
`verdance_local_target` metadata — who adopted it, what it is tested on, and
`part_of_rule: false`. It never enters `meets_30` or `meets_3_30_300`: folding
the two together would make two cities' "30" mean different things while
carrying the same name.
