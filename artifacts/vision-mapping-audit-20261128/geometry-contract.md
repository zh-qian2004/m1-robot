# Detector geometry contract audit

- Date: 2026-11-28
- Scope: read-only binary/configuration/log inspection; no robot motion and no image recording.

## Proven stage: camera NV12 source to detector model plane

The vendor `MultitaskDetector::preprocess(unsigned char const*, int, int)` symbol is present at virtual address `0x3f3260` in the archived `libvision_server_plugin.so`.

Its control flow establishes the following pipeline:

1. Compare the input width/height with the model width/height.
2. If they differ, call `hobot::dnn_node::ImageProc::Nv12ToBGR` (PLT `0x24ffe0`).
3. Construct a `cv::Size` from the model width/height and call `cv::resize` (PLT `0x251270`) on the full BGR matrix.
4. Call `hobot::dnn_node::ImageProc::BGRToNv12` (PLT `0x250290`).
5. Copy the complete resized NV12 planes to the model input buffers.

The deployed runtime logs `Resizing image from 640x640 to 960x544`, and the result JSON reports a `960x544` model plane. There is no crop, padding or letterbox operation in this preprocessing function. The exact affine from detector coordinates `(u_d, v_d)` to the subscribed `640x640` NV12 plane is therefore:

```text
u_source = u_d * 640 / 960
v_source = v_d * 640 / 544
```

This contract applies only to the archived vendor binary hash/version and must be invalidated if that binary or model input size changes.

## Unproven stage: square NV12 source to calibrated CameraInfo plane

The camera process exposes these parallel outputs from the same RGB sensor:

- high JPEG and CameraInfo: `2560x1440`;
- low JPEG: `640x480`;
- detector NV12: `640x640`.

Startup logs prove the dimensions, but the inspected configuration does not state whether the VSE path creates `640x640` by full-frame anisotropic scaling, center crop, another ROI, or a device-specific transform. The factory intrinsics belong to the `2560x1440` plane. Therefore the combined detector-to-CameraInfo affine is still unverified and must not be inferred from dimensions alone.

## Consequence

The project may now treat the detector-to-`640x640` source mapping as a proven vendor preprocessing contract. It may not yet use the `2560x1440` CameraInfo matrix to convert detector boxes to physical bearings. A small independent point/angle validation on the intended robot pose is still required to determine the square-source ROI and verify optical-axis sign/offset.
