# 装车后的寻人链路实测：2026-11-29

## 范围

用户确认装到轮式底座后，Agent核验`is_on_car=1`、`is_on_charger=0`、`is_charging=false`、轮速0/0。
复用`verify-caller-search.py`进行有限头部搜索：没有录放音，不伪造呼叫，不启动FullPlan或底盘。
空讲话上下文按设计被拒绝，因此这些诊断不能当作呼叫绑定或靠近成功证据。

## 实机发现

- 首轮`search-first.json`：搜索9.995秒，HTTP全程11.735秒，最终在有限补扫中看到唯一人物。
  厂家feedback5先返回，但stop后的头姿需要纠正；初始pitch−4.03°，最终−28.38°。
  厂家阶段1.335秒、补扫7.519秒，双轮停止，控制权已释放。
- 第二轮`search-current-view.json`：并行视觉发现候选、停止自有厂家goal后，1.511秒复核未取得合格证据，
  总搜索5.500秒失败。失败原因是`Visual search target unavailable after stopping`。
  记录显示初始pitch−28.12°、停止后−4.21°，明显偏离视觉标定俯仰；收尾正常、双轮0/0。

第二轮暴露了软件模拟未覆盖的厂家行为：停止HeadOnly会改变头姿。原快速路径只重新观察，不恢复姿态，
所以不能把这次失败解释为检测模型慢，也不能通过放宽头姿要求来宣布成功。

## 修复与复测

并行视觉路径停止自有goal后，先等待新鲜头姿稳定0.25秒。若偏离候选yaw或标定俯仰，
只通过厂家高层接口恢复一次原候选yaw/pitch25，再确认原track/epoch的新鲜帧。
恢复复核最多5秒，仍受搜索总15秒约束；换人、失效、Stop或控制权变化均结束本次结果，不转入补扫重选人。
新增`post_stop_correction`和`visual_checks`，记录实际反馈与帧身份，不保存图像。

- 部署到Dashboard PID13435，语音Agent启动成功。机器人备份路径为
  `/userdata/developer/dashboard/backups/before-search-poststop-20261129`；三个修改模块的远端SHA-256与本地一致。
- 21:57 `search-poststop-fixed.json`：11.931秒，通过有限补扫看到人物；当前画面有lost轨迹、随后无人，
  没走快速路径。此结果说明补扫仍可工作，不证明提速。
- 21:58 `search-fastpath-final.json`：**实机并行视觉搜索5.664秒通过**，无补扫。
  安静等待1.109秒、厂家阶段2.334秒、停止后复核2.216秒；姿态恢复段1.451秒。
  厂家停止后pitch−4.21°，恢复后−28.12°；停止前后都是track457、同tracking epoch。
  控制器idle、双轮0/0、会话释放；空讲话仍返回`captured_utterance_required`。

这是一次并行路径实机成功，不是受控A/B加速比，也不代表任意场景都在此时长内完成。
当前视野直接完成路径、三方向呼叫绑定和实际靠近仍未验收。

## 软件回归与独立几何诊断

- 最终头部、感知、靠近控制器等定向186 tests、113 subtests通过。
- Python完整链15 tests、17 subtests通过；JS完整链16场景通过（本机`chain.json`）。
  新场景真实运行搜索控制器，模拟Stop复位和修正后延迟反馈，覆盖原人物到达和换人拒绝。
- 扩展既有`audit-live-horizontal-association.py`，新增短时生产几何诊断；11 tests、13 subtests通过。
  它复用生产融合和厂家polar核对，独立采样头姿元数据，保留原200ms反馈间隔门；
  只管理自己的polar准备token，不录放音、不保存图像、不移动、不创建呼叫或运动锁。

21:58:40几何诊断遇到HTTP超时，没有获取任何联合样本或发送准备请求。
随后本地转发退出（`Connection reset`），192.168.137.169的SSH和ping也超时。
`person-geometry.json`中的0个匹配不是几何算法失败证据，而是没有取得数据；不能宣称人物—雷达—polar已通过。
后续先恢复无线连接，再继续同一脚本。本轮没有启动FullPlan、没有底盘接近或0.3米停距证据。
