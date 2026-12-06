"use strict";

(() => {
  const labels = {
    idle: "尚未发起", acquiring: "正在确认交互对象", warming: "正在准备目标感知", starting: "正在启动接近", approaching: "正在接近",
    stopping: "正在停止并确认", arrived: "已到达并停稳", cancelled: "已取消并停稳",
    failed: "接近未完成", blocked: "尚未启动", stop_unconfirmed: "停止尚未确认",
  };
  const reasons = {
    not_on_vehicle: "机器人尚未上小车", charging_or_charger_state_unverified: "尚未确认已离开充电桩",
    business_state_unavailable: "小车状态暂不可用", vehicle_feedback_unavailable: "小车反馈暂不可用",
    vehicle_fault_unverified: "小车故障状态尚未确认", scan_unavailable: "雷达数据暂不可用",
    joint_sensor_calibration_required: "视觉、声音与雷达需要联合标定", profile_missing: "视觉、声音与雷达需要联合标定",
    calibration_profile_missing: "视觉、声音与雷达需要联合标定", calibration_profile_unavailable: "视觉、声音与雷达需要联合标定",
    perception_profile_unavailable: "视觉、声音与雷达需要联合标定", perception_profile_invalid: "联合标定数据暂不可用",
    image_mapping_unverified: "相机画面与检测框尚未对齐", camera_calibration_unavailable: "相机标定尚未就绪",
    extrinsics_unavailable: "相机与雷达位置关系尚未确认", range_association_unverified: "目标测距尚未完成验证",
    vision_capture_time_unavailable: "视觉与发言时间尚未对齐", audio_timing_calibration_required: "声音与视觉时间尚未对齐",
    native_target_lock_unverified: "尚未确认厂商控制器跟随的是同一个人", speaker_target_lock_unverified: "尚未确认本轮交互对象",
    target_lock_stale: "目标关联已过期", locked_target_lost: "目标已离开视野", target_identity_changed: "目标发生变化",
    native_target_unavailable: "厂家未提供有效人物目标", native_target_time_mismatch: "厂家人物目标未及时更新",
    native_target_not_found: "未能确认目标正脸", approach_timeout: "接近已超时", approach_distance_limit: "已达到本次移动范围",
    physical_stop_unconfirmed: "尚未收到足够的停稳反馈", odometry_unavailable: "移动距离反馈暂不可用",
    ros_unavailable: "机器人传感器连接暂不可用", preflight_unavailable: "就绪检查暂不可用",
  };
  let current = null;
  const element = id => document.getElementById(id);
  const set = (id, value) => { if (element(id)) element(id).textContent = value; };
  const humanReason = code => reasons[code] || (code ? "尚未满足目标关联或移动条件" : "");

  function render(data, connected = true) {
    current = data || null;
    const arrived = data?.state === "arrived" && data.completion_confirmed === true && data.physical_stop_confirmed === true;
    const state = !connected ? "连接已断开" : !data ? "等待状态" : data.state === "arrived" && !arrived
      ? "到达尚未确认" : labels[data.state] || "状态更新中";
    set("approach-state", state);
    const target = data?.target;
    const vendor = target?.source === "/audio_track/polar_target";
    set("approach-target", vendor ? "厂家人物目标" : target?.track_id != null ? `目标 ${target.track_id}` : "尚未关联本轮交互对象");
    set("approach-distance", connected && (vendor || target?.range_verified === true)
      && Number.isFinite(target.distance_m) && target.distance_m > 0
      ? `${vendor ? "厂家约" : "约"} ${target.distance_m.toFixed(2)} 米` : "距离未确认");
    set("approach-detail", !connected ? "恢复连接后将重新读取实际状态" : humanReason(data?.reason)
      || (arrived ? (vendor ? "厂家报告到达，底盘已确认停稳" : "目标距离和停稳反馈均已确认")
        : data?.active ? "目标丢失或条件不满足时会停止" : "通过当前交互发起接近"));
    const button = element("approach-stop");
    if (button) button.disabled = !connected || data?.active !== true;
  }

  async function inspect() {
    set("approach-check-detail", "正在检查…");
    try {
      const response = await fetch("/api/approach/preflight");
      const data = await response.json();
      if (!response.ok) throw new Error();
      const vendor = data.controller?.perception_mode === "vendor_polar";
      const messages = new Set(vendor ? [] : (data.perception?.blocking_reasons || []).map(humanReason));
      if (vendor && data.native_session?.ready !== true) messages.add("厂家跟随服务暂未就绪");
      const sensors = data.sensors || {};
      const business = sensors.business || {};
      if (business.is_on_car !== 1 && business.is_on_car !== true) messages.add(reasons.not_on_vehicle);
      if (business.is_on_charger !== 0 || (business.is_charging !== 0 && business.is_charging !== false)) {
        messages.add(reasons.charging_or_charger_state_unverified);
      }
      set("approach-check-detail", messages.size ? [...messages].filter(Boolean).join("；")
        : vendor ? "基础条件已就绪，发起后由厂家获取人物目标" : "基础条件已就绪，发起时仍需关联本轮交互对象");
    } catch {
      set("approach-check-detail", "暂时无法读取就绪条件，请检查服务连接");
    }
  }

  async function stop() {
    if (!current?.active) return;
    try {
      const response = await fetch("/api/approach/cancel", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ operation_id: current.operation_id, reason: "dashboard operator stop" }) });
      const data = await response.json();
      if (!response.ok) throw new Error();
      render(data);
    } catch {
      set("approach-detail", "取消尚未确认，可使用全局停止或急停");
    }
  }

  element("approach-check")?.addEventListener("click", inspect);
  element("approach-stop")?.addEventListener("click", stop);
  globalThis.M1ApproachPanel = { render, inspect, humanReason };
})();
