"""6.1：跑者自述按活动归档、跨报告复用与集中查阅。"""

import html
import json
import os
import subprocess
from pathlib import Path

import pandas as pd
import pytest

from conftest import PROJECT_ROOT
from src.runner_notes import (
    backfill_runner_notes,
    list_runner_notes,
    load_runner_note,
    render_runner_notes_index,
    resolve_runner_note,
    save_runner_note,
)

PY = str(PROJECT_ROOT / '.venv' / 'bin' / 'python')
MAIN = str(PROJECT_ROOT / 'main.py')


@pytest.fixture()
def iso(tmp_path, monkeypatch):
    monkeypatch.setenv('POWERFUN_RUNNER_NOTES_DIR', str(tmp_path / 'notes'))
    monkeypatch.setenv('POWERFUN_RUNNER_NOTES_INDEX', str(tmp_path / 'out' / 'Runner_Notes.html'))
    monkeypatch.setenv('POWERFUN_LLM_RUNTIME_DIR', str(tmp_path / 'runtime'))
    monkeypatch.setenv('POWERFUN_CACHE_DIR', str(tmp_path / 'cache'))
    return tmp_path


def _row(activity_id='123', title='节奏跑', date='2026-11-20 07:00:00'):
    return {'activity_id': activity_id, 'title': title, 'date': date}


def test_archive_reuses_complete_note_and_builds_searchable_index(iso):
    note = '第一段：热身时体感一般。\n第二段：' + '节奏稳定，' * 220
    assert len(note) > 800
    assert resolve_runner_note(_row(), note) == note
    assert load_runner_note('123') == note
    # 第二次及以后不传 --user-note，仍取得同一完整原文。
    assert resolve_runner_note(_row(), None) == note

    index = Path(os.environ['POWERFUN_RUNNER_NOTES_INDEX'])
    page = index.read_text(encoding='utf-8')
    assert '跑者自述档案' in page and '搜索日期、活动或自述内容' in page
    assert note in page and '节奏跑' in page and '共 1 条' in page


def test_same_note_is_idempotent_and_new_note_replaces_canonical_text(iso):
    first = resolve_runner_note(_row(), '体感良好')
    path = Path(os.environ['POWERFUN_RUNNER_NOTES_DIR']) / '123.json'
    before = path.read_bytes()
    assert resolve_runner_note(_row(), '体感良好') == '体感良好'
    assert path.read_bytes() == before
    assert json.loads(path.read_text(encoding='utf-8'))['created_at']

    resolve_runner_note(_row(), '后程有些疲劳')
    assert load_runner_note('123') == '后程有些疲劳'
    assert len(list_runner_notes()) == 1


def test_backfill_recovers_focus_and_standard_legacy_requests(iso):
    runtime = Path(os.environ['POWERFUN_LLM_RUNTIME_DIR'])
    focus_dir = runtime / 'focus' / '101'
    focus_dir.mkdir(parents=True)
    (focus_dir / 'request.md').write_text(
        '说明\n确定性数据：\n' + json.dumps({'user_note': '比赛后程接近极限'}, ensure_ascii=False),
        encoding='utf-8')
    standard_dir = runtime / '102'
    standard_dir.mkdir(parents=True)
    (standard_dir / 'request.md').write_text(
        '## 🏃 跑者自述（体感反馈）\n> 状态一般 &amp; 有些疲劳\n\n## 跑步基本信息\n',
        encoding='utf-8')
    df = pd.DataFrame([_row('101', '半马'), _row('102', '轻松跑')])
    assert backfill_runner_notes(df) == 2
    assert load_runner_note('101') == '比赛后程接近极限'
    assert load_runner_note('102') == '状态一般 & 有些疲劳'
    assert backfill_runner_notes(df) == 0  # 已归档，不重复计数


def test_standard_prompt_does_not_truncate_long_note():
    from src.deep_analyzer import LLMReportGenerator
    note = '完整自述：' + '内容' * 500
    prompt = LLMReportGenerator(df_all=pd.DataFrame())._build_prompt({}, user_note=note)
    assert html.escape(note) in prompt
    assert html.escape(note) + '…' not in prompt


def _run(args, iso):
    env = os.environ.copy()
    env.update({
        'POWERFUN_RUNNER_NOTES_DIR': os.environ['POWERFUN_RUNNER_NOTES_DIR'],
        'POWERFUN_RUNNER_NOTES_INDEX': os.environ['POWERFUN_RUNNER_NOTES_INDEX'],
        'POWERFUN_LLM_RUNTIME_DIR': os.environ['POWERFUN_LLM_RUNTIME_DIR'],
        'POWERFUN_CACHE_DIR': os.environ['POWERFUN_CACHE_DIR'],
    })
    return subprocess.run([PY, MAIN] + args, cwd=PROJECT_ROOT, env=env,
                          capture_output=True, text=True, timeout=120)


def test_deep_prepare_automatically_reuses_archived_note(iso):
    row = _row('659451010', '节奏跑', '2026-11-06 19:20:00')
    note = '出差后状态一般，主体段后程疲劳。'
    save_runner_note(row, note, report_dir=iso / 'out')
    proc = _run(['--load-parquet', '--deep-analyze', '2026-11-06',
                 '--output', str(iso / 'out'), '--prepare-llm'], iso)
    assert proc.returncode == 0, proc.stderr[-2000:]
    request = Path(os.environ['POWERFUN_LLM_RUNTIME_DIR']) / '659451010' / 'request.md'
    assert html.escape(note) in request.read_text(encoding='utf-8')


def test_focus_prepare_automatically_reuses_same_archived_note(iso):
    row = _row('659451010', '节奏跑', '2026-11-06 19:20:00')
    note = '出差后状态一般，主体段后程疲劳。'
    save_runner_note(row, note, report_dir=iso / 'out')
    proc = _run(['--load-parquet', '--focus-analyze', '2026-11-06',
                 '--output', str(iso / 'out'), '--prepare-llm'], iso)
    assert proc.returncode == 0, proc.stderr[-2000:]
    request = Path(os.environ['POWERFUN_LLM_RUNTIME_DIR']) / 'focus' / '659451010' / 'request.md'
    assert note in request.read_text(encoding='utf-8')


def test_empty_archive_renders_empty_state(iso):
    path = render_runner_notes_index()
    assert '还没有归档的跑者自述' in path.read_text(encoding='utf-8')
