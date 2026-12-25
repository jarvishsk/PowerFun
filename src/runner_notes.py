"""跑者自述归档：按活动保存、跨报告复用，并生成可检索的本地汇总页。

归档原文是唯一事实源；标准深析和重点专项分析不得分别保存不同版本。
所有内容仅写入本机 data/ 与 reports/，不上传，不进入 Garmin 主表。
"""

import html
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.config import DEFAULT_CONFIG


def runner_notes_dir() -> Path:
    return Path(os.environ.get(
        'POWERFUN_RUNNER_NOTES_DIR',
        str(Path(DEFAULT_CONFIG['data_dir']) / 'runner_notes'),
    )).expanduser()


def runner_notes_index_path(report_dir=None) -> Path:
    configured = os.environ.get('POWERFUN_RUNNER_NOTES_INDEX')
    if configured:
        return Path(configured).expanduser()
    return Path(report_dir or DEFAULT_CONFIG['report_dir']) / 'Runner_Notes.html'


def _note_path(activity_id) -> Path:
    return runner_notes_dir() / f'{activity_id}.json'


def load_runner_note(activity_id) -> Optional[str]:
    """读取活动的当前自述原文；不存在或内容为空时返回 None。"""
    path = _note_path(activity_id)
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        note = record.get('note')
        return note if isinstance(note, str) and note.strip() else None
    except (OSError, json.JSONDecodeError):
        return None


def list_runner_notes() -> list:
    """读取全部有效归档，按活动日期倒序，便于回顾。"""
    root = runner_notes_dir()
    if not root.exists():
        return []
    records = []
    for path in root.glob('*.json'):
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(record.get('note'), str) and record['note'].strip():
            records.append(record)
    return sorted(records, key=lambda r: (r.get('date', ''), str(r.get('activity_id', ''))),
                  reverse=True)


def save_runner_note(activity_row, note: str, report_dir=None,
                     render_index: bool = True) -> dict:
    """保存某活动的完整自述；同一活动重复提交相同内容时幂等。"""
    if not isinstance(note, str) or not note.strip():
        raise ValueError('跑者自述不能为空')
    activity_id = str(activity_row.get('activity_id'))
    if not activity_id or activity_id.lower() in ('none', 'nan', 'unknown'):
        raise ValueError('保存跑者自述需要有效 activity_id')

    path = _note_path(activity_id)
    old = {}
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            old = {}
    record = {
        'activity_id': activity_id,
        'date': str(activity_row.get('date') or '')[:19],
        'title': str(activity_row.get('title') or '跑步'),
        'note': note,
        'created_at': old.get('created_at') or datetime.now().isoformat(timespec='seconds'),
        'updated_at': datetime.now().isoformat(timespec='seconds'),
    }
    comparable_old = {k: old.get(k) for k in ('activity_id', 'date', 'title', 'note')}
    comparable_new = {k: record[k] for k in comparable_old}
    if comparable_old != comparable_new or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n',
                        encoding='utf-8')
    if render_index:
        render_runner_notes_index(report_dir=report_dir)
    return record


def _legacy_request_note(activity_id) -> Optional[str]:
    """从升级前的运行时请求回填自述；优先使用未截断的 focus JSON。"""
    runtime = Path(os.environ.get(
        'POWERFUN_LLM_RUNTIME_DIR', DEFAULT_CONFIG['llm_runtime_dir']))
    focus_request = runtime / 'focus' / str(activity_id) / 'request.md'
    try:
        text = focus_request.read_text(encoding='utf-8')
        marker = '\n确定性数据：\n'
        if marker in text:
            payload = json.loads(text.split(marker, 1)[1])
            note = payload.get('user_note')
            if isinstance(note, str) and note.strip():
                return note
    except (OSError, json.JSONDecodeError):
        pass

    standard_request = runtime / str(activity_id) / 'request.md'
    try:
        text = standard_request.read_text(encoding='utf-8')
        match = re.search(
            r'## 🏃 跑者自述（体感反馈）\n> (.*?)(?=\n## |\Z)', text, re.DOTALL)
        if match:
            note = html.unescape(match.group(1)).rstrip()
            if note.strip():
                return note
    except OSError:
        pass
    return None


def resolve_runner_note(activity_row, user_note: Optional[str] = None,
                        report_dir=None) -> Optional[str]:
    """新自述优先归档；未传自述时读取归档，再尝试回填旧请求。"""
    activity_id = str(activity_row.get('activity_id'))
    if isinstance(user_note, str) and user_note.strip():
        save_runner_note(activity_row, user_note, report_dir=report_dir)
        return user_note
    archived = load_runner_note(activity_id)
    if archived is not None:
        return archived
    legacy = _legacy_request_note(activity_id)
    if legacy is not None:
        save_runner_note(activity_row, legacy, report_dir=report_dir)
    return legacy


def backfill_runner_notes(df, report_dir=None) -> int:
    """回填所有仍能从旧请求恢复的自述，返回新增归档数量。"""
    count = 0
    for _, row in df.iterrows():
        activity_id = row.get('activity_id')
        if not activity_id or load_runner_note(activity_id) is not None:
            continue
        if resolve_runner_note(row, None, report_dir=report_dir) is not None:
            count += 1
    render_runner_notes_index(report_dir=report_dir)
    return count


def render_runner_notes_index(report_dir=None) -> Path:
    """生成完全本地、可搜索的全部自述汇总页。"""
    records = list_runner_notes()
    cards = []
    for record in records:
        date = html.escape(str(record.get('date') or '日期未知'))
        title = html.escape(str(record.get('title') or '跑步'))
        activity_id = html.escape(str(record.get('activity_id') or ''))
        note = html.escape(record['note'])
        cards.append(
            f'<article class="note-card"><div class="note-meta">{date} · {title} · '
            f'活动 {activity_id}</div><div class="note-text">{note}</div></article>')
    body = '\n'.join(cards) if cards else '<p class="empty">还没有归档的跑者自述。</p>'
    page = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>跑者自述档案 · PowerFun</title>
<style>
:root{{--ink:#263238;--muted:#6b7780;--line:#e5e9ec;--accent:#4169e1}}
*{{box-sizing:border-box}}body{{margin:0;background:#f5f7fa;color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;line-height:1.75}}
main{{max-width:920px;margin:0 auto;padding:28px 18px 50px}}h1{{margin:0 0 6px;font-size:28px}}.sub{{color:var(--muted);margin-bottom:20px}}
.toolbar{{display:flex;gap:12px;align-items:center;margin:18px 0}}input{{width:100%;padding:12px 14px;border:1px solid var(--line);border-radius:10px;font-size:16px;background:#fff}}
.count{{white-space:nowrap;color:var(--muted);font-size:14px}}.note-card{{background:#fff;border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin:14px 0;box-shadow:0 3px 12px #26323808}}
.note-meta{{font-weight:600;color:var(--accent);margin-bottom:8px}}.note-text{{white-space:pre-wrap;overflow-wrap:anywhere}}.empty{{color:var(--muted)}}
.back{{display:inline-block;margin-top:16px;color:var(--accent);text-decoration:none}}@media(max-width:600px){{main{{padding:20px 12px}}.toolbar{{align-items:stretch;flex-direction:column;gap:6px}}}}
</style></head><body><main>
<h1>📝 跑者自述档案</h1><div class="sub">按活动统一保存，标准深析与重点专项分析共用同一份原文。</div>
<div class="toolbar"><input id="search" type="search" placeholder="搜索日期、活动或自述内容" aria-label="搜索自述"><span class="count" id="count">共 {len(records)} 条</span></div>
<div id="notes">{body}</div><a class="back" href="PowerFun.html">返回综合分析报告</a>
</main><script>
const input=document.getElementById('search');const cards=[...document.querySelectorAll('.note-card')];const count=document.getElementById('count');
input.addEventListener('input',()=>{{const q=input.value.trim().toLowerCase();let shown=0;cards.forEach(c=>{{const visible=c.textContent.toLowerCase().includes(q);c.hidden=!visible;if(visible)shown++;}});count.textContent=q?`匹配 ${{shown}} 条`:`共 ${{cards.length}} 条`;}});
</script></body></html>"""
    path = runner_notes_index_path(report_dir=report_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding='utf-8')
    return path
