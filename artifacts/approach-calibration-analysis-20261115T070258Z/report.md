# 靠近交互者联合证据离线分析

- 会话：`20261115T070258.931259Z`
- Manifest SHA256：`0cb477ac75dc7a88a99fadbe28ec1e712f0b0b017aea26b90c43dec3d7703086`
- 校准样本：6
- 留出样本：3
- 留出失败样本：3
- 负样本误关联：2 / 2

## 指标

| 指标 | 样本数 | Mean | P50 | P90 | P95 | Max |
|---|---:|---:|---:|---:|---:|---:|
| 方向绝对误差（度） | 2 | 40.934949 | 40.934949 | 58.934949 | 61.184949 | 63.434949 |
| 距离绝对误差（米） | 0 | None | None | None | None | None |
| 采样 RTT（ms） | 9 | 6994.666667 | 7546.0 | 8703.4 | 8984.2 | 9265.0 |
| 声源/视觉时间差（ms） | 0 | None | None | None | None | None |

## 阻断项

- `holdout_person_candidates_incomplete_or_ambiguous`
- `holdout_sound_observations_incomplete`
- `image_mapping_unverified`

## 结论

本报告只整理诊断证据。生成的草稿不可部署，所有专项 verified 字段保持 false。
