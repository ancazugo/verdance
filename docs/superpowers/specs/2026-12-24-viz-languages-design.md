# Standard wording and a dashboard in five languages

**Why.** People in the cities being studied should be able to read the dashboard in their own language, and verdance should use one word per idea before the next release.

**Approved on 2026-12-24:** translate the dashboard only (English, Spanish, Portuguese, French, Italian); standardise the English everywhere a person reads it.

## Goals

1. One term per idea in English, in the dashboard, command help and messages, the assessment report, README and docs.
2. The dashboard in `en`, `es`, `fr`, `it`, `pt`, switched from a menu, starting in the browser's language.
3. Switching language never rebuilds the map store.

**Not goals:** translating commands, logs, docs or the assessment report; right-to-left scripts; translating area names or unknown columns from the study's data. Command, option, config and column names do not change.

## Approaches

- **One text file per language, put together on the server (chosen).** `explain.py` already decides on the server what to say about a metric, so it only has to look sentences up. The page asks for the catalogue in a language and gets its own texts with it.
- **gettext.** Needs a compile step and has no JavaScript side; the page would need a second mechanism.
- **Translating in the browser.** Gets terms such as canopy cover wrong and cannot be reviewed.

## Design

- `viz/locales/<code>.json`: flat key → text. Whole sentences with `{placeholders}`, never fragments whose grammar depends on another text. A list or requirement is put in after a colon. Counts read "Buildings: 12", so no plural rules are needed.
- `viz/texts.py`: which languages exist, which one a browser's list of languages gets, looking a text up, writing a date.
- `viz.duckdb` stores facts (name, module, basis, group key), no wording. `explain.present()` adds label, heading and explanation in a language when the catalogue is asked for.
- `GET /api/catalog?lang=es-CO,es,en` answers in the first language it has, else English, with `language`, `languages` and the page's `texts`.
- Language used: `?lang=` in the address, else the choice remembered in the browser, else the browser's languages. Choosing from the menu remembers it, drops `?lang=` and loads the page again; map position and view are kept.
- Numbers and percentages are written with `Intl.NumberFormat` for the language, with the browser's own region when it is the same language (es-CO, es-MX).
- Spanish is neutral Latin American, Portuguese is Brazilian.

## Checks

Every language has the same keys and the same placeholders; no key is unused or missing; every metric a run can publish is described in every language; browser tests in each language for leftover English, clipped text and console errors.

## Word list (English)

| Use | For | Not |
|---|---|---|
| area | one census area or grid cell | unit, neighbourhood |
| region | an area that a module processes in one go (`--geo_level`) | district, geo code |
| part (of the rule) | the 3, the 30 or the 300 | criterion |
| meets, does not meet | a result | passes, fails |
| with a result | could be checked | evaluated, known |
| no data | could not be checked | unknown |
| in view, nearby | the two ways to count the 3 | visible, proximity |
| canopy cover | share of ground under crowns | tree cover |
| average | the mean, in the dashboard | mean |
| dashboard | what `verdance viz` opens | map viewer, viewer, viz |

Names of options, columns and settings keep their spelling (`--rule_t3_metric proximity`, `evaluated_meets_3`), and texts that explain a column may use its word. Statistical terms in the assessment keep their usual names (user's accuracy, bias).
