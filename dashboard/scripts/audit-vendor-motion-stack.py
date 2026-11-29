#!/usr/bin/env python3
"""Read-only inventory of vendor follow and navigation integration points.

The script only uses ROS graph discovery and parameter/lifecycle read services.
It never publishes, sends an action goal, changes a lifecycle state, or writes a
parameter.  Run it on the robot with the same ROS environment as Dashboard.
"""
from __future__ import annotations

import argparse
import json
import time


def parameter_value(value):
    fields = {
        1: "bool_value",
        2: "integer_value",
        3: "double_value",
        4: "string_value",
        5: "byte_array_value",
        6: "bool_array_value",
        7: "integer_array_value",
        8: "double_array_value",
        9: "string_array_value",
    }
    field = fields.get(value.type)
    result = getattr(value, field) if field else None
    return list(result) if isinstance(result, (bytes, bytearray)) else result


def spin_until(executor, future, timeout):
    deadline = time.monotonic() + timeout
    while not future.done() and time.monotonic() < deadline:
        executor.spin_once(timeout_sec=min(0.1, deadline - time.monotonic()))
    if not future.done():
        future.cancel()
        raise TimeoutError("ROS read request timed out")
    return future.result()


def read_parameters(node, executor, remote_node, timeout, keywords):
    from rcl_interfaces.srv import GetParameters, ListParameters

    prefix = remote_node.rstrip("/")
    listing = node.create_client(ListParameters, prefix + "/list_parameters")
    getter = node.create_client(GetParameters, prefix + "/get_parameters")
    if not listing.wait_for_service(timeout_sec=timeout):
        return {"available": False, "reason": "list_parameters_unavailable"}
    request = ListParameters.Request()
    request.depth = 0
    try:
        response = spin_until(executor, listing.call_async(request), timeout)
    except Exception as error:
        return {"available": True, "reason": "list_parameters_failed", "error": str(error)}
    names = sorted(response.result.names)
    selected = [name for name in names if any(word in name.lower() for word in keywords)]
    values = {}
    if selected:
        if not getter.wait_for_service(timeout_sec=timeout):
            return {
                "available": True,
                "parameter_count": len(names),
                "matching_names": selected,
                "values_available": False,
            }
        get_request = GetParameters.Request()
        get_request.names = selected
        try:
            get_response = spin_until(executor, getter.call_async(get_request), timeout)
        except Exception as error:
            return {
                "available": True,
                "parameter_count": len(names),
                "matching_names": selected,
                "values_available": False,
                "reason": "get_parameters_failed",
                "error": str(error),
            }
        values = dict(zip(selected, (parameter_value(value) for value in get_response.values)))
    return {
        "available": True,
        "parameter_count": len(names),
        "matching_names": selected,
        "values_available": True,
        "values": values,
    }


def lifecycle_state(node, executor, service_name, timeout):
    from lifecycle_msgs.srv import GetState

    client = node.create_client(GetState, service_name)
    if not client.wait_for_service(timeout_sec=timeout):
        return {"available": False}
    try:
        response = spin_until(executor, client.call_async(GetState.Request()), timeout)
    except Exception as error:
        return {"available": True, "response_received": False, "error": str(error)}
    return {
        "available": True,
        "id": response.current_state.id,
        "label": response.current_state.label,
    }


def endpoints(values):
    return [
        {
            "node_name": item.node_name,
            "node_namespace": item.node_namespace,
            "topic_type": item.topic_type,
        }
        for item in values
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=float, default=3.0)
    args = parser.parse_args()

    import rclpy
    from audio_track_msgs.action import StartAudioTrack
    from navigation_msgs.action import StartToNavigation
    from rclpy.action import ActionClient
    from rclpy.context import Context
    from rclpy.executors import SingleThreadedExecutor

    context = Context()
    rclpy.init(context=context)
    node = rclpy.create_node("vendor_motion_readonly_audit", context=context)
    executor = SingleThreadedExecutor(context=context)
    executor.add_node(node)
    try:
        follow_action = ActionClient(node, StartAudioTrack, "/start_to_audio_track")
        navigation_action = ActionClient(node, StartToNavigation, "/start_to_navigation")
        keywords = (
            "follow",
            "stop_hold",
            "head_buffer",
            "target",
            "track",
            "navigation",
            "planner",
            "controller",
            "costmap",
            "frame",
            "map",
        )
        report = {
            "schema": "m1-vendor-motion-readonly-audit/v1",
            "read_only": True,
            "actions": {
                "/start_to_audio_track": follow_action.wait_for_server(timeout_sec=args.timeout),
                "/start_to_navigation": navigation_action.wait_for_server(timeout_sec=args.timeout),
            },
            "topics": {
                "/audio_track/polar_target": {
                    "publishers": endpoints(node.get_publishers_info_by_topic("/audio_track/polar_target")),
                    "subscriptions": endpoints(node.get_subscriptions_info_by_topic("/audio_track/polar_target")),
                },
                "/cmd_vel": {
                    "publishers": endpoints(node.get_publishers_info_by_topic("/cmd_vel")),
                    "subscriptions": endpoints(node.get_subscriptions_info_by_topic("/cmd_vel")),
                },
                "/map": {
                    "publishers": endpoints(node.get_publishers_info_by_topic("/map")),
                    "subscriptions": endpoints(node.get_subscriptions_info_by_topic("/map")),
                },
            },
            "lifecycle": {
                "navigator_wrapper": lifecycle_state(node, executor, "/navigator_wrapper/get_state", args.timeout),
                "controller_server": lifecycle_state(node, executor, "/controller_server/get_state", args.timeout),
                "planner_server": lifecycle_state(node, executor, "/planner_server/get_state", args.timeout),
            },
            "parameters": {
                "/vision": read_parameters(node, executor, "/vision", args.timeout, keywords),
                "/audio_track_node": read_parameters(node, executor, "/audio_track_node", args.timeout, keywords),
                "/navigator_wrapper": read_parameters(node, executor, "/navigator_wrapper", args.timeout, keywords),
                "/controller_server": read_parameters(node, executor, "/controller_server", args.timeout, keywords),
            },
        }
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    finally:
        executor.remove_node(node)
        node.destroy_node()
        context.shutdown()


if __name__ == "__main__":
    main()
