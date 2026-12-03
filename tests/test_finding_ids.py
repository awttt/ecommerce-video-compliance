"""命中的稳定 id：确定性、去重后缀、旧数据回填、导出列不变。"""

from __future__ import annotations

import hashlib
import json

from app.core.aggregate import ensure_finding_ids, norm_text
from app.db import Database
from app.schemas import Finding


def _finding(
    start: float = 1.0,
    end: float = 2.0,
    *,
    text: str = "¥99",
    category: str = "价格",
    source: str = "画面",
    finding_id: str = "",
) -> Finding:
    return Finding(
        time_range="00:01-00:02",
        category=category,
        source=source,
        text=text,
        position="画面中",
        confidence="确定",
        reason="看见文字",
        start_sec=start,
        end_sec=end,
        id=finding_id,
    )


def _expected(finding: Finding) -> str:
    basis = (
        f"{finding.category}|{finding.source}|{norm_text(finding.text)}|"
        f"{round(finding.start_sec, 3)}|{round(finding.end_sec, 3)}"
    )
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]


def test_ids_are_deterministic():
    first = _finding()
    second = _finding()
    ensure_finding_ids([first])
    ensure_finding_ids([second])
    assert first.id == second.id == _expected(first)
    assert len(first.id) == 16


def test_duplicate_basis_gets_numeric_suffixes():
    items = [_finding(), _finding(), _finding()]
    ensure_finding_ids(items)
    base = _expected(items[0])
    assert [item.id for item in items] == [base, f"{base}#2", f"{base}#3"]


def test_existing_ids_are_never_overwritten():
    kept = _finding(finding_id="hand-made")
    generated = _finding()
    ensure_finding_ids([kept, generated])
    assert kept.id == "hand-made"
    assert generated.id == _expected(generated)


def test_id_is_in_the_payload_but_not_the_export():
    finding = _finding(finding_id="abc123")
    assert list(finding.export_dict()) == [
        "时间点",
        "类别",
        "来源",
        "原文",
        "位置",
        "置信度",
        "判定理由",
        "备注",
    ]
    # 审核列表要按 id 和遮挡一一对应；坐标框仍只放在剪辑方案的覆盖率里，不进 8 列导出。
    dumped = finding.model_dump(by_alias=True)
    assert dumped["id"] == "abc123"
    assert "box_source" in dumped
    assert "boxes" not in dumped


async def _job(database: Database) -> None:
    await database.conn.execute(
        """
        INSERT INTO jobs (
            id, filename, source_path, status, stage, fps, concurrency, created_at, updated_at
        ) VALUES ('job', 'a.mp4', 'a.mp4', 'done', 'done', 1, 1, 't', 't')
        """
    )
    await database.conn.commit()


async def test_replace_findings_assigns_ids(tmp_path):
    database = Database(tmp_path / "ids.db")
    await database.connect()
    try:
        await _job(database)
        finding = _finding()
        await database.replace_findings("job", [finding])
        assert finding.id
        loaded = await database.get_findings("job")
        assert len(loaded) == 1
        assert loaded[0].id == finding.id
    finally:
        await database.close()


async def test_get_findings_backfills_old_rows_deterministically(tmp_path):
    database = Database(tmp_path / "old.db")
    await database.connect()
    try:
        await _job(database)
        await database.conn.execute(
            """
            INSERT INTO findings (
                job_id, time_range, start_sec, end_sec, category, source,
                text, position, confidence, reason, note
            ) VALUES ('job', '00:01-00:02', 1.0, 2.0, '品牌', '画面',
                      'VideoMate', '右下角', '确定', '看见品牌', '')
            """
        )
        await database.conn.commit()
        first = await database.get_findings("job")
        second = await database.get_findings("job")
        assert first[0].id
        assert first[0].id == second[0].id
        row = await database.conn.execute("SELECT id FROM findings WHERE job_id='job'")
        stored = await row.fetchone()
        # 回填只发生在读取时，不改写旧行。
        assert stored["id"] == 1
        assert json.dumps(first[0].model_dump(by_alias=True), ensure_ascii=False)
    finally:
        await database.close()
