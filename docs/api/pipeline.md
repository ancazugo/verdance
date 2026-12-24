# Pipeline

Reading the configured inputs into Spark, laying out the outputs, and the discrete
global grid backends that can replace census areas.

## Input loading and output layout

::: verdance.pipeline
    options:
      heading_level: 3

## Config loading

::: verdance.config.loader
    options:
      heading_level: 3

## What each process needs, and what the inputs hold

Only the census boundaries are required of every study; each process declares the
inputs it reads, and `verdance validate` checks what those files actually contain.

::: verdance.config.requirements
    options:
      heading_level: 3

::: verdance.validation
    options:
      heading_level: 3

## Discrete global grids

Selected with the `dggs` config key. Each backend implements the same interface, so
H3, S2, geohash, A5 and rHEALPix are interchangeable.

::: verdance.dggs
    options:
      heading_level: 3

::: verdance.dggs.base
    options:
      heading_level: 3
