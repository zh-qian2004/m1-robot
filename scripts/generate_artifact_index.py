"""Regenerate the navigable index of checked-in experiment reports."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts"


def group(path: Path) -> str:
    name = path.relative_to(ARTIFACTS).parts[0]
    if name.startswith(("audio", "speaker", "tts")):
        return "音频与声纹"
    if name.startswith(("expression", "emotion", "show-text", "visual-expression")):
        return "屏幕与交互"
    if name.startswith(("vision", "lidar", "person", "head", "horizontal")):
        return "视觉、头部与测距"
    return "呼叫、靠近与厂家运动"


def title(path: Path) -> str:
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if line.startswith("# "):
            return line[2:].strip().replace("]", "\\]")
    return path.parent.name.replace("-", " ")


def main() -> None:
    reports = [
        path for path in ARTIFACTS.rglob("*.md")
        if path != ARTIFACTS / "README.md"
        and not any(part.startswith(".") for part in path.relative_to(ARTIFACTS).parts)
    ]
    lines = [
        "# 实验与诊断报告", "",
        "这里按主题索引 `artifacts/` 内的 Markdown 证据。报告记录当时的环境与结论，",
        "不能代替[当前功能状态](../README.md)或[工程 TODO](../TODO.md)。", "",
        "原始录音、视频、运行日志和临时包留在本地或设备端，不随仓库发布。",
        "厂家资料与可公开性仍需按[发布检查](../docs/open-source-release.md)核实。", "",
        "## 建议先看", "",
        "- [厂家原生运动能力审计](vendor-motion-reuse-audit-20261129/report.md)",
        "- [FullPlan 极坐标目标契约](vendor-fullplan-polar-contract-20261129/report.md)",
        "- [前半球现场搜索](v2-live-search-20261129/report.md)",
        "- [最近一次靠近未运动分析](approach-20261203-no-motion/report.md)", "",
        "## 全部 Markdown 资料", "",
    ]
    for category in ("呼叫、靠近与厂家运动", "音频与声纹", "视觉、头部与测距", "屏幕与交互"):
        paths = sorted((p for p in reports if group(p) == category), key=lambda p: p.as_posix())
        if not paths:
            continue
        lines += [f"### {category}", ""]
        for path in paths:
            relative = path.relative_to(ARTIFACTS).as_posix()
            lines.append(f"- [{title(path)}]({relative}) — `{relative}`")
        lines.append("")
    (ARTIFACTS / "README.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"Indexed {len(reports)} Markdown files")


if __name__ == "__main__":
    main()
