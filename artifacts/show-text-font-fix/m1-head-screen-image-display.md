---
name: Displaying images and text on the M1 head screen
description: The head screen accepts image frames; m1_show_text renders Chinese or English with a bundled CJK font and displays it, while m1_draw_image is only for generated artwork.
type: project
category: mcp_experience
keywords:
  - "head screen image display"
  - "m1_show_text Chinese font"
  - "m1_draw_image submitted"
  - "m1_show_image file_path"
  - "generated-images path"
  - "expression resumes after display"
  - "head screen text output"
usage_scenarios:
  - "Displaying Chinese or English text on the robot head screen"
  - "Drawing something onto the robot head screen"
  - "Re-showing an earlier generated image"
---

- For any request to display plain text on the head screen, call `mcp__m1-image__m1_show_text`. It renders locally and then submits the frame to the screen; do not use `m1_draw_image` for plain text.
- `m1_show_text` bundles `NotoSansCJKsc-Regular.otf`, supports Chinese and English, and does not depend on `/usr/share/fonts`. Do not inspect the system font directory before using it.
- `m1_show_text` accepts `text`, `duration_seconds` (5–120), `font_size` (16–40), `text_color`, and `background_color`. It automatically wraps text, shrinks it when needed, and restores the face/expression after the duration.
- Use `mcp__m1-image__m1_draw_image` only when the user asks for an illustration or generated visual. It generates with Bailian, saves the file, and submits it to the screen.
- Output images land under `/userdata/developer/audio-agent/data/generated-images/`. To show an existing picture again, use `mcp__m1-image__m1_show_image` with its `file_path`.
- `display.state: "submitted"` confirms submission, not physical rendering. Report the distinction accurately if the user asks for display confirmation.
