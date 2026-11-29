from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import main as main_module
from app.index.backend import InMemoryIndexBackend
from app.index.indexer import JobIndexer
from app.models import (
    DownloadItem,
    DownloadJob,
    DownloadQuality,
    ItemStatus,
    JobStatus,
    Platform,
    SourceKind,
)


def _job(tmp_path: Path, job_id: str, status: JobStatus, *, with_file: bool) -> DownloadJob:
    media = tmp_path / f"{job_id}.mp4"
    if with_file:
        media.write_bytes(b"data")
    return DownloadJob(
        id=job_id,
        source_url=f"https://www.bilibili.com/video/{job_id}",
        platform=Platform.BILIBILI,
        source_kind=SourceKind.ITEM,
        output_root=str(tmp_path),
        status=status,
        items=[
            DownloadItem(
                id=f"{job_id}-item",
                source_url=f"https://www.bilibili.com/video/{job_id}",
                title=f"作品-{job_id}",
                media_type="video",
                status=ItemStatus.COMPLETED,
                output_paths=[str(media)] if with_file else [],
            )
        ],
        total_items=1,
        completed_items=1,
    )


def _indexer(tmp_path: Path, enabled: bool = True) -> JobIndexer:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return JobIndexer(
        state,
        tmp_path / "jobs.sqlite",
        enabled=enabled,
        debounce_seconds=0,
        backend=InMemoryIndexBackend(),
    )


def test_library_view_filters_dead_files_and_keeps_v1(monkeypatch, tmp_path: Path) -> None:
    jobs = [
        _job(tmp_path, "job-live", JobStatus.COMPLETED, with_file=True),
        _job(tmp_path, "job-dead", JobStatus.PARTIAL, with_file=False),
        _job(tmp_path, "job-active", JobStatus.DOWNLOADING, with_file=True),
    ]
    indexer = _indexer(tmp_path)
    for job in jobs:
        (tmp_path / "state" / f"{job.id}.json").write_text(
            job.model_dump_json(), encoding="utf-8"
        )
    monkeypatch.setattr(main_module, "indexer", indexer)
    client = TestClient(main_module.app, base_url="http://localhost")

    response = client.get("/api/jobs?view=library")
    assert response.status_code == 200
    page = response.json()
    assert page["index_status"] == "ready"
    assert [item["id"] for item in page["items"]] == ["job-live"]
    assert page["total_estimate"] == 1

    legacy = client.get("/api/jobs")
    assert legacy.status_code == 200
    assert isinstance(legacy.json(), list)


def test_library_page_filters_dead_files_before_small_pages(monkeypatch, tmp_path: Path) -> None:
    jobs = [
        _job(tmp_path, "job-dead-new", JobStatus.PARTIAL, with_file=False),
        _job(tmp_path, "job-live", JobStatus.COMPLETED, with_file=True),
        _job(tmp_path, "job-dead-old", JobStatus.PARTIAL, with_file=False),
    ]
    for job in jobs:
        job.created_at = job.created_at.replace(year=2026, month=11, day=24)
    indexer = _indexer(tmp_path)
    for job in jobs:
        (tmp_path / "state" / f"{job.id}.json").write_text(job.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(main_module, "indexer", indexer)
    client = TestClient(main_module.app, base_url="http://localhost")
    page = client.get("/api/jobs?view=library&limit=1&sort=created_asc").json()
    assert page["total_estimate"] == 1
    assert [item["id"] for item in page["items"]] == ["job-live"]
    assert page["next_cursor"] is None

    monkeypatch.setattr(main_module, "indexer", _indexer(tmp_path, enabled=False))
    monkeypatch.setattr(main_module.manager, "list_jobs", lambda: jobs)
    page = client.get("/api/jobs?view=library&limit=1&sort=created_asc").json()
    assert page["index_status"] == "fallback"
    assert page["total_estimate"] == 1
    assert [item["id"] for item in page["items"]] == ["job-live"]
    assert page["next_cursor"] is None


def test_library_view_rejects_invalid_limit(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(main_module, "indexer", _indexer(tmp_path))
    client = TestClient(main_module.app, base_url="http://localhost")
    response = client.get("/api/jobs?view=library&limit=101")
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_input"


def test_library_view_falls_back_when_disabled(monkeypatch, tmp_path: Path) -> None:
    job = _job(tmp_path, "job-fallback", JobStatus.COMPLETED, with_file=True)
    monkeypatch.setattr(main_module, "indexer", _indexer(tmp_path, enabled=False))
    monkeypatch.setattr(main_module.manager, "list_jobs", lambda: [job])
    client = TestClient(main_module.app, base_url="http://localhost")
    page = client.get("/api/jobs?view=library").json()
    assert page["index_status"] == "fallback"
    assert [item["id"] for item in page["items"]] == ["job-fallback"]


# ---- 页码分页与时间检索 ----------------------------------------------------


def _dated_job(tmp_path: Path, job_id: str, created: str, finished: str | None = None) -> DownloadJob:
    job = _job(tmp_path, job_id, JobStatus.COMPLETED, with_file=True)
    job.created_at = datetime.fromisoformat(created)
    if finished is not None:
        job.finished_at = datetime.fromisoformat(finished)
    return job


def _seed_jobs(monkeypatch, tmp_path: Path, jobs: list[DownloadJob], *, enabled: bool = True) -> None:
    indexer = _indexer(tmp_path, enabled=enabled)
    for job in jobs:
        (tmp_path / "state" / f"{job.id}.json").write_text(
            job.model_dump_json(), encoding="utf-8"
        )
    monkeypatch.setattr(main_module, "indexer", indexer)
    monkeypatch.setattr(main_module.manager, "list_jobs", lambda: jobs)


def test_library_page_navigation_and_out_of_range(monkeypatch, tmp_path: Path) -> None:
    jobs = [
        _dated_job(tmp_path, f"job-{index}", f"2026-11-2{index}T10:00:00+00:00")
        for index in range(5)
    ]
    _seed_jobs(monkeypatch, tmp_path, jobs)
    client = TestClient(main_module.app, base_url="http://localhost")

    first = client.get("/api/jobs?view=library&limit=2&page=1").json()
    assert [item["id"] for item in first["items"]] == ["job-4", "job-3"]
    assert first["page"] == 1 and first["page_count"] == 3
    assert first["has_prev"] is False and first["has_next"] is True
    assert first["next_cursor"]  # 游标兼容字段仍生成

    second = client.get("/api/jobs?view=library&limit=2&page=2").json()
    assert [item["id"] for item in second["items"]] == ["job-2", "job-1"]
    assert second["has_prev"] is True and second["has_next"] is True

    third = client.get("/api/jobs?view=library&limit=2&page=3").json()
    assert [item["id"] for item in third["items"]] == ["job-0"]
    assert third["has_prev"] is True and third["has_next"] is False

    beyond = client.get("/api/jobs?view=library&limit=2&page=99").json()
    # 回显夹到末页时 items 必须来自末页窗口，不能是越界 offset 的空列表。
    assert [item["id"] for item in beyond["items"]] == ["job-0"]
    assert beyond["page"] == 3 and beyond["page_count"] == 3
    assert beyond["has_prev"] is True and beyond["has_next"] is False


def test_library_cursor_page_indicators_match_window_in_fallback(
    monkeypatch, tmp_path: Path
) -> None:
    jobs = [
        _dated_job(tmp_path, f"job-{index}", f"2026-11-2{index}T10:00:00+00:00")
        for index in range(3)
    ]
    _seed_jobs(monkeypatch, tmp_path, jobs, enabled=False)
    client = TestClient(main_module.app, base_url="http://localhost")
    first = client.get("/api/jobs?view=library&limit=2&sort=created_asc").json()
    assert first["index_status"] == "fallback"
    second = client.get(
        "/api/jobs?view=library&limit=2&sort=created_asc"
        f"&cursor={first['next_cursor']}"
    ).json()
    assert [item["id"] for item in second["items"]] == ["job-2"]
    assert second["page"] == 2 and second["page_count"] == 2
    assert second["has_prev"] is True and second["has_next"] is False


def test_library_items_expose_selected_quality(monkeypatch, tmp_path: Path) -> None:
    """资料库详情需要任务创建时的规格；旧任务默认原画。"""
    jobs = [
        _dated_job(tmp_path, "job-480p", "2026-11-24T10:00:00+00:00"),
        _dated_job(tmp_path, "job-legacy", "2026-11-23T10:00:00+00:00"),
    ]
    jobs[0].quality = DownloadQuality.P480
    _seed_jobs(monkeypatch, tmp_path, jobs)
    client = TestClient(main_module.app, base_url="http://localhost")

    ready = client.get("/api/jobs?view=library").json()
    qualities = {item["id"]: item["quality"] for item in ready["items"]}
    assert qualities == {"job-480p": "480p", "job-legacy": "original"}

    monkeypatch.setattr(main_module, "indexer", _indexer(tmp_path, enabled=False))
    fallback = client.get("/api/jobs?view=library").json()
    qualities = {item["id"]: item["quality"] for item in fallback["items"]}
    assert qualities == {"job-480p": "480p", "job-legacy": "original"}


def test_library_page_rejects_invalid_params(monkeypatch, tmp_path: Path) -> None:
    _seed_jobs(monkeypatch, tmp_path, [])
    client = TestClient(main_module.app, base_url="http://localhost")
    for query in ("page=0", "page=-1", "page=10001", "page=2&cursor=abc"):
        response = client.get(f"/api/jobs?view=library&{query}")
        assert response.status_code == 400, query
        assert response.json()["detail"]["code"] == "invalid_input"


def test_library_time_filter_created_half_open(monkeypatch, tmp_path: Path) -> None:
    jobs = [
        _dated_job(tmp_path, "job-22", "2026-11-22T10:00:00+00:00"),
        _dated_job(tmp_path, "job-23", "2026-11-23T10:00:00+00:00"),
        _dated_job(tmp_path, "job-24", "2026-11-24T10:00:00+00:00"),
        _dated_job(tmp_path, "job-25", "2026-11-25T10:00:00+00:00"),
    ]
    _seed_jobs(monkeypatch, tmp_path, jobs)
    client = TestClient(main_module.app, base_url="http://localhost")

    # 仅日期的 to 含当天（扩到次日 00:00 排他）。
    page = client.get(
        "/api/jobs?view=library&created_from=2026-11-23&created_to=2026-11-24"
    ).json()
    assert [item["id"] for item in page["items"]] == ["job-24", "job-23"]
    assert page["total_estimate"] == 2

    # 带时刻的 to 是排他时刻；Z 归一为 UTC。
    page = client.get(
        "/api/jobs?view=library&created_from=2026-11-23T00:00:00Z"
        "&created_to=2026-11-24T00:00:00Z"
    ).json()
    assert [item["id"] for item in page["items"]] == ["job-23"]


def test_library_time_boundary_accepts_local_utc_offset(monkeypatch, tmp_path: Path) -> None:
    """前端按本地日期下发带偏移的边界，UTC+8 凌晨任务必须落在当天。"""
    jobs = [
        _dated_job(tmp_path, "local-early", "2026-11-23T17:00:00+00:00"),
        _dated_job(tmp_path, "local-next", "2026-11-24T16:00:00+00:00"),
    ]
    _seed_jobs(monkeypatch, tmp_path, jobs)
    client = TestClient(main_module.app, base_url="http://localhost")
    page = client.get(
        "/api/jobs?view=library"
        "&created_from=2026-11-24T00:00:00%2B08:00"
        "&created_to=2026-11-25T00:00:00%2B08:00"
    ).json()
    assert [item["id"] for item in page["items"]] == ["local-early"]
    assert page["total_estimate"] == 1


def test_library_time_filter_finished_and_item_field(monkeypatch, tmp_path: Path) -> None:
    jobs = [
        _dated_job(
            tmp_path, "job-f23", "2026-11-23T09:00:00+00:00", "2026-11-23T12:00:00+00:00"
        ),
        _dated_job(
            tmp_path, "job-f24", "2026-11-24T09:00:00+00:00", "2026-11-24T12:00:00+00:00"
        ),
        _dated_job(tmp_path, "job-nofinish", "2026-11-24T09:00:00+00:00"),
    ]
    _seed_jobs(monkeypatch, tmp_path, jobs)
    client = TestClient(main_module.app, base_url="http://localhost")

    page = client.get(
        "/api/jobs?view=library&finished_from=2026-11-24&finished_to=2026-11-24"
    ).json()
    assert [item["id"] for item in page["items"]] == ["job-f24"]
    assert page["items"][0]["finished_at"] == "2026-11-24T12:00:00+00:00"
    assert page["total_estimate"] == 1

    # 只填「结束日期」时只发 finished_to，空完成时间的旧任务不得计入。
    only_to = client.get("/api/jobs?view=library&finished_to=2026-11-24").json()
    assert [item["id"] for item in only_to["items"]] == ["job-f24", "job-f23"]
    assert only_to["total_estimate"] == 2


def test_library_finished_to_only_index_and_fallback_agree(monkeypatch, tmp_path: Path) -> None:
    jobs = [
        _dated_job(
            tmp_path, "job-finished", "2026-11-24T09:00:00+00:00", "2026-11-24T12:00:00+00:00"
        ),
        _dated_job(tmp_path, "job-nofinish", "2026-11-24T09:00:00+00:00"),
    ]
    _seed_jobs(monkeypatch, tmp_path, jobs)
    client = TestClient(main_module.app, base_url="http://localhost")
    url = "/api/jobs?view=library&finished_to=2026-11-25&limit=1&page=1"

    ready = client.get(url).json()
    assert ready["index_status"] == "ready"
    assert [item["id"] for item in ready["items"]] == ["job-finished"]
    assert ready["total_estimate"] == 1
    assert ready["page_count"] == 1

    monkeypatch.setattr(main_module, "indexer", _indexer(tmp_path, enabled=False))
    fallback = client.get(url).json()
    assert fallback["index_status"] == "fallback"
    assert [item["id"] for item in fallback["items"]] == [
        item["id"] for item in ready["items"]
    ]
    assert fallback["total_estimate"] == ready["total_estimate"]
    assert fallback["page_count"] == ready["page_count"]


def test_library_time_filter_rejects_invalid_values(monkeypatch, tmp_path: Path) -> None:
    _seed_jobs(monkeypatch, tmp_path, [])
    client = TestClient(main_module.app, base_url="http://localhost")
    for query in (
        "created_from=not-a-date",
        "created_from=2026-11-25&created_to=2026-11-24",
        "finished_from=x",
        "finished_to=2026-11-25&finished_from=2026-11-26",
        "created_from=" + "x" * 60,
    ):
        response = client.get(f"/api/jobs?view=library&{query}")
        assert response.status_code == 400, query
        assert response.json()["detail"]["code"] == "invalid_input"


def test_library_time_and_page_fallback_matches_index(monkeypatch, tmp_path: Path) -> None:
    jobs = [
        _dated_job(tmp_path, f"job-{d}", f"2026-11-{d}T10:00:00+00:00")
        for d in (22, 23, 24, 25)
    ]
    _seed_jobs(monkeypatch, tmp_path, jobs)
    client = TestClient(main_module.app, base_url="http://localhost")
    url = (
        "/api/jobs?view=library&limit=2&page=2&sort=created_asc"
        "&created_from=2026-11-23&created_to=2026-11-25"
    )
    ready = client.get(url).json()
    assert ready["index_status"] == "ready"

    monkeypatch.setattr(main_module, "indexer", _indexer(tmp_path, enabled=False))
    fallback = client.get(url).json()
    assert fallback["index_status"] == "fallback"
    assert [item["id"] for item in fallback["items"]] == [
        item["id"] for item in ready["items"]
    ]
    assert fallback["total_estimate"] == ready["total_estimate"]
    assert fallback["page"] == ready["page"]
    assert fallback["page_count"] == ready["page_count"]


def test_library_cursor_legacy_path_unchanged(monkeypatch, tmp_path: Path) -> None:
    jobs = [
        _dated_job(tmp_path, f"job-{index}", f"2026-11-2{index}T10:00:00+00:00")
        for index in range(3)
    ]
    _seed_jobs(monkeypatch, tmp_path, jobs)
    client = TestClient(main_module.app, base_url="http://localhost")

    first = client.get("/api/jobs?view=library&limit=2&sort=created_asc").json()
    assert [item["id"] for item in first["items"]] == ["job-0", "job-1"]
    assert first["page"] == 1
    cursor = first["next_cursor"]
    assert cursor
    second = client.get(
        f"/api/jobs?view=library&limit=2&sort=created_asc&cursor={cursor}"
    ).json()
    assert [item["id"] for item in second["items"]] == ["job-2"]
    assert second["next_cursor"] is None
    # 游标窗口是第二页，页码指示器不能仍按默认 page=1 计算。
    assert second["page"] == 2 and second["page_count"] == 2
    assert second["has_prev"] is True and second["has_next"] is False