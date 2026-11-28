# Existing evidence reuse audit

- Date: 2026-11-28 (Asia/Shanghai)
- Decision: cancel the proposed six-stage `static-six-phone` collection for now.
- Safety: this audit was offline and read-only. It did not start audio recording or send head/base commands.

## Why the six-stage collection was proposed

The collection was intended to provide synchronized known-position evidence for three contracts needed by caller association:

1. detector horizontal pixel to robot-relative person bearing;
2. visual person bearing to LiDAR range/cluster association;
3. coarse sound direction to the same visual candidate.

It was not intended to improve sound localization resolution by itself, and it was not an end-to-end acceptance run.

## Evidence that can be reused

### Visual horizontal geometry

Source session:

`dashboard/data/approach-calibration-sessions/20261115T070258.931259Z`

The session contains static operator-measured development points at `0`, `+45` and `-45` degrees and independent left/right holdout points at `+26.565` and `-26.565` degrees. The largest person box was used for each static frame. Fitting the three development points gives the empirical horizontal contract:

`tan(bearing) = 0.00321214342934214 * detector_u_px - 1.62111632377963`

Equivalent optical centre: `u = 504.68 px` in the detector's `960 px` horizontal plane.

The two holdout points were not used in the fit:

| Holdout | Truth | Prediction | Absolute error |
| --- | ---: | ---: | ---: |
| left | `+26.565°` | `+26.52°` | `0.05°` |
| right | `-26.565°` | `-25.21°` | `1.36°` |

This is sufficient development evidence for the first caller-association profile. It also agrees with the separate vendor-binary audit proving that the complete `640×640` detector source is resized to `960×544` without detector-side crop or padding.

The recorded `front_holdout` label is excluded: its manifest says `+63.435°` while the recorded main person box is centred. That label conflicts with the visual evidence and must not be treated as truth.

### Coarse sound direction

Reusable source: `artifacts/localization-optimization-20261128/summary.json`, group `rotation`, method `fusion`.

- 8 positive clips across front/right/back/left directions;
- all 8 trials produced at least one output;
- conditional within-30-degree rate: `100%`;
- mean absolute error on outputs: `3.21°`;
- p95 absolute error on outputs: `9°`;
- 2 ambient negative clips, no false output.

This remains development evidence rather than independent release acceptance, but it is adequate for coarse candidate filtering. Re-recording the same phone signal at three nearby frontal angles would not remove the existing independence limitation.

## Evidence that cannot be reused

The LiDAR snapshots in the 2026-11-15 joint session are invalid for spatial association. Every included static stage contains the same scan:

- `sequence = 20`;
- `header_stamp_seconds = 1794724443.9918885`;
- reported age grows from about `1880 s` to `2549 s` across the stages.

Therefore those ranges do not describe the person at the labelled positions. The recent `/lidar_enable` recovery proves that fresh scans are available now, but it does not retroactively repair the old session.

## Engineering decision

1. Do not run `--plan static-six-phone` now.
2. Build the first visual-bearing profile from the existing development points and preserve the two valid holdouts as verification evidence.
3. Reuse the existing four-direction phone recordings for coarse sound filtering.
4. Exercise the profile against fresh live LiDAR in read-only dry-runs before requesting any physical work.
5. Only if fresh LiDAR-to-person association remains unprovable will a narrowly scoped LiDAR-only known-position validation be requested. It must not repeat the six-stage phone/audio collection.

This decision removes the user's current collection task without claiming that the end-to-end Target is complete.

## Follow-up after the read-only live audit

The reusable component was generated at `artifacts/horizontal-bearing-profile-20261128/`. Its saved holdout maximum error is `1.357°`; the complete approach profile remains explicitly non-deployable. A 12-snapshot live audit then confirmed advancing fresh LiDAR and an in-scope head pose, but no person was visible, so no person-range cluster could be observed.

The remaining physical request is therefore narrowed to two quiet static person segments (`1.0,0.0` development and `1.5,0.5` holdout). It contains no phone playback, speech or PCM and does not repeat the reusable visual/audio evidence.
