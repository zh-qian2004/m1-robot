# Two-stage person/LiDAR analysis

- Session: `20261128T114816.662247Z`
- Cross-sensor association passed: `true`
- Operator ground-truth consistency passed: `false`
- Deployable: `false`

| Phase | Unambiguous | Person bearing | LiDAR bearing | Alignment max | LiDAR range | Truth bearing | Truth range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| front_near | 6/7 | 2.08° | 1.89° | 0.20° | 1.195 m | 0.00° | 1.000 m |
| left_holdout | 7/8 | -28.86° | -28.27° | 0.91° | 1.386 m | 18.43° | 1.581 m |

## Blocking reasons

- `operator_ground_truth_bearing_or_distance_conflict`

The visual and LiDAR observations may agree with each other while disagreeing with an external left/right label. Such a conflict remains fail-closed.
