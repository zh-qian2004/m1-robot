# Dashboard 音量控制修复记录

日期：2026-11-10

问题原因：Dashboard 操作 `SPKL / SPKR`，但机器人厂商配置指定 `DAC`；实际 `HPVol SPKVol` 为 `HPVOL: HPL+HPL, SPKVOL: HPL+HPL`，`DAC` 与 `HPL` 联动。检查时 `SPKL / SPKR` 均为 0%，`DAC / HPL` 为 96%，因此旧页面的“静音”不能反映真实播放音量。

修复：默认及部署配置改用 `DAC`，写入后回读并校验；移除页面虚假的 92% 初始值，读取成功后启用滑块；提交串行化并保留最新请求，防止旧响应回退显示；每 2 秒刷新实际值。

验证：53 项 Python 测试、4 项前端异步测试通过；机器人接口在 0%、20%、35% 下写入和回读成功；浏览器滑块设置 25% 后，`amixer` 独立读取 `DAC / HPL` 均为 25%（raw 52）；网页 0% 显示静音。全程未播放音频，所有实际写入均不高于 35%，最终保持 20%。

已同步至 `/userdata/developer/dashboard/` 并重启 Dashboard。修改前备份位于机器人 `/userdata/developer/dashboard/backups/volume-before-20261110.tar.gz`。本地验证脚本 `.tools/volume_probe.py` 也改为只写入 0%、20%、35%，结束保持 20%，不会恢复之前的高音量。
