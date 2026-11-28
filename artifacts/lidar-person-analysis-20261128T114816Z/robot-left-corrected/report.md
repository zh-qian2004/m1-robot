# Two-stage person/LiDAR analysis

- Session: `20261128T114816.662247Z`
- Cross-sensor association passed: `true`
- Operator ground-truth consistency passed: `true`
- Range component verified: `true`
- Complete approach profile deployable: `false`

| Phase | Unambiguous | Person bearing | LiDAR bearing | Alignment max | LiDAR range | Truth bearing | Truth range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| front_near | 6/7 | -2.08° | -1.89° | 0.20° | 1.195 m | 0.00° | 1.000 m |
| left_holdout | 7/8 | 28.86° | 28.27° | 0.91° | 1.386 m | 18.43° | 1.581 m |

## Blocking reasons

- None

The saved operator side annotation resolves the coordinate sign; this verifies only the static range-association component, not a complete motion profile.
