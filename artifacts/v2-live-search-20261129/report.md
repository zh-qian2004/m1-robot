# 有限搜索在线验证

2026-11-29。用途：验证生产HeadOnly与补扫能否在无人画面下覆盖计划方位、按时结束并释放控制权。
复用`/api/approach/prelock`无底盘入口，使用明确的空utterance；不伪造讲话时间窗或呼叫身份，
最终`captured_utterance_required`是预期结果，不能算呼叫者关联或端到端成功。本轮不录音、不放音。

可复用脚本：`dashboard/scripts/verify-caller-search.py`，默认只生成计划；`--execute`才运行有限转头。
产物保存任务时间、搜索结果、各方位到位时间、结束姿态、控制权和轮速；没有原始音频或图像。
停止方式沿用Dashboard Stop与搜索15秒期限，不提交FullPlan。

## 首轮发现

代码基线：`50ee611`，Dashboard PID9715。原始诊断保存于`search.json`。

- 厂家HeadOnly返回feedback6，未见人；完整搜索14.53秒，含预锁准备的HTTP请求16.06秒。
- 计划yaw为−38°/0°/+38°；只访问−38°和0°，最后+38°因预算耗尽未访问。
- 第一处到位约1.96秒，第二处到位约1.17秒；无目标后仍耗满单点等待时间，且播放状态慢读取可能连续重复。
- 归中确认成功，反馈yaw0.3°、pitch−28.47°；HeadOnly/FullPlan和准备会话均已释放，双轮0/0。

因此“搜索已结束”不能代表“前半球计划扫描已覆盖”。这是一项本轮实机新发现，不能倒推为之前每次寻人失败的已证实原因。

## 修复和离线验证

保持15秒总预算、原三点计划、头姿/新鲜帧/唯一人物门。到位后只有连续两张同epoch、不同序列且时间递增的明确空画面，
才以`fresh_empty_frames`提前进入下一点；若有capture时间，也必须递增。未知、陈旧、重复、未确认人物或多人不能当空。
播放查询间隔从读取完成起算，避免慢HTTP查询触发下一次立即重读。

- HeadOnly/补扫/头部传输定向：70 passed、33 subtests。
- 带实测近似转头延迟和0.28秒慢播放查询的虚拟时钟回归：三点都确认空、归中成功，13.82秒；这是模拟时长。
- 完整Agent→Dashboard→生产融合→FullPlan模拟→lifecycle回放10/10，正向、丢目标、补扫换人路径保持。
- 运行审计新增五路输入报告测试5 passed、4 subtests；诊断脚本的默认计划与语法检查通过。

## 第一版修复后的实机复测

Dashboard PID30335，`search-after.json`，14.36秒。+38°和−38°均得到两张新鲜空帧，三点均被访问；
0°在初次稳定后出现`head_changed_after_settle`，未完成画面检查，因此诊断严格判为失败。
归中确认、会话释放和双轮0/0均通过。继续修复为同一单点期限内重新等待稳定，废弃此前空帧/人物证据，
不重发转头命令、不延长预算、不放宽姿态门。

该修复增加中心暂态、正样本后的暂态、持续不稳和重稳期间Stop回归，最终定向74 passed、33 subtests；
完整链10项再次通过，产物`chain-final.json`。每点保留`resettle_count/last_resettle_reason`，仍未稳定则明确报告`head_not_restabilized`。

## 最终版本实机结果

Dashboard PID5962，`search-final.json`：搜索11.26秒，厂家原始feedback6保留；补扫至中位后看到唯一确认人物，
track2792，真实反馈yaw0.9°、pitch−28.55°，视觉帧621416严格晚于稳定锚点。
因已经找到人，按设计提前结束，−38°不再访问；这次证明实机正向人员搜索，不证明最终版本的无人三点完整扫描。
本次未触发重稳定分支，其恢复行为由定向回归验证；不能把前一轮暂态的修复说成已单独实机触发验收。

搜索结束后HeadOnly/FullPlan/准备会话均释放、双轮0/0；空讲话上下文仍以`captured_utterance_required`拒绝绑定。
未启动底盘、录音或放音，未证明此人就是呼叫者，也未执行FullPlan到达。
早期诊断JSON的`search_coverage_complete=true`曾把“已找到人”也算作搜索完成；脚本已拆开
`search_objective_met`与`search_coverage_complete`。本次前者为true、后者为false；原始JSON不改写，以上原始方位列表为准。

部署备份：`/userdata/developer/dashboard/backups/before-search-coverage-20261129`及
`/userdata/developer/dashboard/backups/before-search-restabilize-20261129`。
最终head_search SHA：`05be2718c62c53851752e03902e43c3205978753bc8b6d9228864535c63791a8`；
head_tracking SHA：`ec7bcc4b96f9ef791b3fd6157928b533a13b4d802db524939dfaab6a92a9f1c1`。

[最终运行审计](../v2-search-runtime-final-20261129/report.md)三轮服务健康且状态一致，15个文件14项一致；
唯一差异仍为既定保留的现网DSP。Controller idle、目标0.3米、厂家会话inactive、已装车离桩、双轮0/0。
机器人内同次采集的视觉接收年龄约194ms、scan约71ms、vehicle约36ms；这些是快照新鲜度，不能当独立采集延迟标定。
当前V2仍有问题：缺少真实呼叫绑定、厂家目标一致性、实际移动和0.3米停止的完整实机证据。
