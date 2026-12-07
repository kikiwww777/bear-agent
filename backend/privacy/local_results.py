"""Format local-only file tool results for the terminal."""
from __future__ import annotations

from backend.privacy.display import LocalDisplayRenderer


def _value(item, key, default=None):
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def format_local_result(renderer: LocalDisplayRenderer, session: str, name: str, projected: dict, raw_result=None) -> list[str]:
    def path(ref):
        return renderer.render(session, ref) if ref else ""

    if name == "search_files":
        return [f"搜索结果：{projected['total_files']} 个，当前页 {projected['page']}",
                *(path(item["ref"]) for item in projected["files"])]
    if name == "find_duplicates":
        lines = [f"重复文件：{projected['total_groups']} 组"]
        for index, group in enumerate(projected["groups"], 1):
            lines.append(f"第 {index} 组：")
            lines.extend(path(item["ref"]) for item in group["files"])
        return lines
    if name == "file_stats":
        lines = [f"目录统计：{path(projected['directory'])}，{projected['file_count']} 个文件"]
        lines.extend(path(item["ref"]) for item in projected["largest_files"])
        return lines
    if name == "file_metadata":
        records = projected.get("items", [projected])
        raw_records = raw_result if isinstance(raw_result, list) else [raw_result]
        lines = []
        for index, item in enumerate(records):
            if not item.get("ref"):
                continue
            error = _value(raw_records[index], "error") if index < len(raw_records) and raw_records[index] is not None else None
            lines.append(f"文件信息：{path(item['ref'])}" + (f"，失败：{error}" if error else ""))
        return lines
    if name in {"copy_files", "move_files", "delete_files"}:
        lines = [f"{name}：成功 {projected['success_count']}，失败 {projected['fail_count']}，跳过 {projected['skipped_count']}"]
        if raw_result is not None:
            for item in _value(raw_result, "failed_files", []):
                lines.append(f"失败：{_value(item, 'source')}，{_value(item, 'error') or '原因未知'}")
        else:
            lines.extend(f"失败：{path(item['ref'])}" for item in projected["failed_files"])
        return lines
    if name == "rename_file":
        line = f"重命名：{path(projected['old_ref'])} -> {path(projected['new_ref'])}"
        error = _value(raw_result, "error") if raw_result is not None else None
        return [line + (f"，失败：{error}" if error else "")]
    return []
