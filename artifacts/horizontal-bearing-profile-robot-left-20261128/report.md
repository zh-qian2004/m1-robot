# Existing static horizontal-bearing component

- Profile: `existing-static-20261115t070258.931259z-robot-left`
- Evidence: `horizontal-bearing:0cb477ac75dc7a88a99fadbe`
- Component verified: `true`
- Complete approach profile deployable: `false`

## Holdout

| Phase | Truth | Prediction | Absolute error |
| --- | ---: | ---: | ---: |
| left_holdout | 26.565° | 26.515° | 0.050° |
| right_holdout | -26.565° | -25.208° | 1.357° |

## Decision

The horizontal component passed its saved holdout. It remains motion-disabled because range association, full optical geometry and native target mapping are not verified.
