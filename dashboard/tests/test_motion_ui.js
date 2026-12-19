// Run with: node --test tests/test_motion_ui.js (no browser or hardware needed).
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { loadDashboardApp } = require("./support/dashboard_app_harness.cjs");

test("direction-pad commands are registered with the other motion definitions", () => {
  const { hooks } = loadDashboardApp();
  hooks.registerMotionDefinitions({ categories: [
    { id: "direction", commands: [
      { id: "move_forward" }, { id: "move_backward" },
      { id: "strafe_left" }, { id: "strafe_right" },
      { id: "rotate_left" }, { id: "rotate_right" }
    ] },
    { id: "body", commands: [{ id: "get_up" }] }
  ] });
  assert.deepEqual(
    Array.from(hooks.motionView.defs.keys()),
    ["move_forward", "move_backward", "strafe_left", "strafe_right", "rotate_left", "rotate_right", "get_up"],
  );
});

test("missing command arrays are ignored safely", () => {
  const { hooks } = loadDashboardApp();
  hooks.registerMotionDefinitions({ categories: [{ id: "direction" }] });
  assert.equal(hooks.motionView.defs.size, 0);
});
