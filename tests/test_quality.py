"""下载规格（原画 / 1080p / 720p / 480p）端到端契约测试。

重点：默认原画行为逐字不变；抖音按短边判断；fail-closed 不被放宽。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from yt_dlp import YoutubeDL
from yt_dlp.utils import ExtractorError

from app import main as main_module
from app.downloader import DownloaderConfig, MediaDownloader
from app.engine.discovery import _ShortEdgeFormatSelector
from app.file_publish import publish_or_reuse_identical
from app.manager.core import DownloadManager
from app.models import DownloadJob, DownloadQuality, Platform, SourceKind
from app.storage import JsonJobStore


def _job() -> DownloadJob:
    return DownloadJob(
        id="quality-job",
        source_url="https://www.bilibili.com/video/BV1xx411c7mD",
        platform=Platform.BILIBILI,
        source_kind=SourceKind.ITEM,
        output_root="downloads",
        quality=DownloadQuality.P720,
    )


def test_download_quality_short_edge_mapping() -> None:
    assert DownloadQuality.ORIGINAL.max_short_edge is None
    assert DownloadQuality.P1080.max_short_edge == 1080
    assert DownloadQuality.P720.max_short_edge == 720
    assert DownloadQuality.P480.max_short_edge == 480
    assert [value.value for value in DownloadQuality] == [
        "original",
        "1080p",
        "720p",
        "480p",
    ]


def test_download_job_quality_defaults_and_legacy_state() -> None:
    legacy = {
        "id": "legacy",
        "source_url": "https://a.example/item",
        "platform": "douyin",
        "source_kind": "item",
        "output_root": ".",
        "unknown_future_field": 1,
    }
    restored = DownloadJob.model_validate(legacy)
    assert restored.quality is DownloadQuality.ORIGINAL
    dumped = restored.model_dump(mode="json")
    assert dumped["quality"] == "original"
    assert "unknown_future_field" not in dumped

    roundtrip = DownloadJob.model_validate_json(_job().model_dump_json())
    assert roundtrip.quality is DownloadQuality.P720


def test_create_job_api_quality_validation_and_passthrough(monkeypatch) -> None:
    captured: list[dict] = []

    def _create(url, **options):
        captured.append(options)
        job = _job()
        job.quality = options["quality"]
        return job

    monkeypatch.setattr(main_module.manager, "create_job", _create)
    client = TestClient(main_module.app, base_url="http://localhost")
    url = "https://www.bilibili.com/video/BV1xx411c7mD"

    invalid = client.post(
        "/api/jobs", json={"url": url, "auto_start": False, "quality": "360p"}
    )
    assert invalid.status_code == 422
    assert captured == []

    valid = client.post(
        "/api/jobs", json={"url": url, "auto_start": False, "quality": "720p"}
    )
    assert valid.status_code == 201
    assert captured[0]["quality"] is DownloadQuality.P720
    assert valid.json()["quality"] == "720p"

    default = client.post("/api/jobs", json={"url": url, "auto_start": False})
    assert default.status_code == 201
    assert captured[1]["quality"] is DownloadQuality.ORIGINAL
    assert default.json()["quality"] == "original"


def test_manager_persists_quality_and_injects_it_into_engine(tmp_path) -> None:
    manager = DownloadManager(
        state_dir=tmp_path / "state",
        default_output_root=tmp_path / "downloads",
        max_workers=1,
        downloader_config=DownloaderConfig(cookie_browser=None),
    )
    try:
        created = manager.create_job(
            "https://www.bilibili.com/video/BV1xx411c7mD",
            quality=DownloadQuality.P480,
            auto_start=False,
        )
        assert created.quality is DownloadQuality.P480
        persisted = JsonJobStore(tmp_path / "state").get(created.id)
        assert persisted.quality is DownloadQuality.P480
        assert manager._engine_for_job(created).config.requested_quality is DownloadQuality.P480

        legacy = manager.create_job(
            "https://www.bilibili.com/video/BV1xx411c7mD2",
            auto_start=False,
        )
        assert legacy.quality is DownloadQuality.ORIGINAL
    finally:
        manager.shutdown()


def test_ytdlp_format_options_keep_default_strings_and_honor_cap() -> None:
    # 原画档保留历史 yt-dlp 格式串：末尾两档没有高度上限是有意的历史兜底，
    # 仅当 YouTube 完全没有 <=1080 候选时才生效；文档已按此口径描述，
    # 而显式档位一律走 _ShortEdgeFormatSelector 严格限高、无候选即失败。
    original = MediaDownloader(DownloaderConfig(cookie_browser=None))
    assert original._download_format_options(Platform.YOUTUBE) == {
        "format": "bv*[height<=1080]+ba/b[height<=1080]/bestvideo*+bestaudio/best"
    }
    assert original._download_format_options(Platform.BILIBILI) == {
        "format": "bestvideo*+bestaudio/best"
    }
    assert original._download_format_options(Platform.DOUYIN) == {
        "format": "bestvideo*+bestaudio/best",
        "format_sort": ["res"],
    }

    full_hd = MediaDownloader(
        DownloaderConfig(requested_quality=DownloadQuality.P1080)
    )
    # 显式 1080p 档也走短边选择器：竖屏 1080x1920 应归 1080p，
    # 而不是沿用默认串的 height<=1080（会把竖屏误降到 480p）。
    full_hd_selector = full_hd._download_format_options(Platform.YOUTUBE)["format"]
    assert isinstance(full_hd_selector, _ShortEdgeFormatSelector)
    assert full_hd_selector.max_short_edge == 1080

    capped = MediaDownloader(
        DownloaderConfig(requested_quality=DownloadQuality.P720)
    )
    for platform in (Platform.YOUTUBE, Platform.BILIBILI):
        selector = capped._download_format_options(platform)["format"]
        assert isinstance(selector, _ShortEdgeFormatSelector)
        assert selector.max_short_edge == 720
    # 抖音最终选片走已验证候选；此处必须保持原串与 res 排序不变。
    assert capped._download_format_options(Platform.DOUYIN) == {
        "format": "bestvideo*+bestaudio/best",
        "format_sort": ["res"],
    }


def test_ytdlp_short_edge_selector_handles_vertical_videos() -> None:
    """竖屏 1080x1920 必须按短边归 1080p，无候选时失败而非下载最高画质。"""
    formats = [
        {
            "format_id": "v1080",
            "width": 1080,
            "height": 1920,
            "vcodec": "h264",
            "acodec": "none",
            "ext": "mp4",
            "url": "https://media.example/v1080.mp4",
        },
        {
            "format_id": "v720",
            "width": 720,
            "height": 1280,
            "vcodec": "h264",
            "acodec": "none",
            "ext": "mp4",
            "url": "https://media.example/v720.mp4",
        },
        {
            "format_id": "v480",
            "width": 480,
            "height": 854,
            "vcodec": "h264",
            "acodec": "none",
            "ext": "mp4",
            "url": "https://media.example/v480.mp4",
        },
        {
            "format_id": "a",
            "vcodec": "none",
            "acodec": "aac",
            "ext": "m4a",
            "url": "https://media.example/a.m4a",
        },
    ]
    info = {
        "id": "vertical",
        "title": "vertical",
        "extractor": "youtube",
        "extractor_key": "Youtube",
        "formats": formats,
    }
    for cap, expected in ((1080, "v1080"), (720, "v720"), (480, "v480")):
        selector = _ShortEdgeFormatSelector(cap)
        ydl = YoutubeDL(
            {"quiet": True, "skip_download": True, "format": selector}
        )
        selector.bind(ydl)
        result = ydl.process_ie_result(dict(info), download=False)
        assert [fmt["format_id"] for fmt in result["requested_formats"]] == [
            expected,
            "a",
        ]

    selector = _ShortEdgeFormatSelector(360)
    ydl = YoutubeDL({"quiet": True, "skip_download": True, "format": selector})
    selector.bind(ydl)
    with pytest.raises(ExtractorError, match="Requested format is not available"):
        ydl.process_ie_result(dict(info), download=False)


@pytest.mark.parametrize(
    ("format_id", "vcodec", "acodec", "ext"),
    [
        ("c", "h264", "aac", "mp4"),  # 未标注尺寸的合并单文件
        ("a", "none", "aac", "m4a"),  # 纯音频流
    ],
)
def test_short_edge_selector_keeps_formats_without_dimensions(
    format_id: str, vcodec: str, acodec: str, ext: str
) -> None:
    """无宽高元数据时无法按短边判断，显式档位必须与原画档行为一致。"""
    info = {
        "id": "no-dimensions",
        "title": "no-dimensions",
        "extractor": "youtube",
        "extractor_key": "Youtube",
        "formats": [
            {
                "format_id": format_id,
                "vcodec": vcodec,
                "acodec": acodec,
                "ext": ext,
                "url": f"https://media.example/{format_id}.{ext}",
            }
        ],
    }
    for label, fmt in (
        ("original", "bestvideo*+bestaudio/best"),
        ("cap720", None),
    ):
        selector = _ShortEdgeFormatSelector(720) if fmt is None else fmt
        ydl = YoutubeDL({"quiet": True, "skip_download": True, "format": selector})
        if isinstance(selector, _ShortEdgeFormatSelector):
            selector.bind(ydl)
        result = ydl.process_ie_result(dict(info), download=False)
        assert result["format_id"] == format_id, label

    # 只要站点给出了尺寸且都超过上限，仍必须 fail-closed（未标尺寸的兜底不能绕过）。
    sized = dict(info, formats=[{**info["formats"][0], "width": 1440, "height": 2560}])
    selector = _ShortEdgeFormatSelector(720)
    ydl = YoutubeDL({"quiet": True, "skip_download": True, "format": selector})
    selector.bind(ydl)
    with pytest.raises(ExtractorError, match="Requested format is not available"):
        ydl.process_ie_result(sized, download=False)


def test_douyin_verified_format_uses_short_edge_cap() -> None:
    def fmt(name: str, width: int, height: int, bit_rate: int) -> dict:
        return {
            "format_id": f"douyin-api-{name}",
            "url": f"https://media.example/{name}.mp4",
            "width": width,
            "height": height,
            "_douyin_probe_bit_rate": bit_rate,
            "filesize": 1_000 + bit_rate,
        }

    info = {
        "formats": [
            fmt("1080x1920", 1080, 1920, 3_000_000),
            fmt("720x1280", 720, 1280, 2_000_000),
            fmt("480x854", 480, 854, 1_000_000),
            # 未验证的默认源永远不能参与最终选择。
            {
                "format_id": "default",
                "url": "https://media.example/default.mp4",
                "width": 3840,
                "height": 2160,
            },
        ]
    }
    select = MediaDownloader._highest_verified_douyin_format
    assert select(info)["format_id"] == "douyin-api-1080x1920"
    # 竖屏 1080x1920 属于 1080p，不能被误降到 720p。
    assert select(info, max_short_edge=1080)["format_id"] == "douyin-api-1080x1920"
    assert select(info, max_short_edge=720)["format_id"] == "douyin-api-720x1280"
    assert select(info, max_short_edge=480)["format_id"] == "douyin-api-480x854"
    assert select(info, max_short_edge=360) is None


def test_douyin_verified_format_prefers_short_edge_over_area_when_capped() -> None:
    """同档位不同宽高比：面积更大的超宽流不能抢走短边达标的候选。"""
    info = {
        "formats": [
            {
                "format_id": "douyin-api-wide-short",
                "url": "https://media.example/wide.mp4",
                "width": 640,
                "height": 1920,
                "_douyin_probe_bit_rate": 9_000_000,
            },
            {
                "format_id": "douyin-api-target",
                "url": "https://media.example/target.mp4",
                "width": 720,
                "height": 960,
                "_douyin_probe_bit_rate": 2_000_000,
            },
        ]
    }
    select = MediaDownloader._highest_verified_douyin_format
    selected = select(info, max_short_edge=720)
    assert selected is not None
    assert selected["format_id"] == "douyin-api-target"
    # 原画档仍按面积优先，历史选片行为不变。
    assert select(info)["format_id"] == "douyin-api-wide-short"


def test_douyin_verified_format_keeps_exact_bit_rate_tie_break() -> None:
    info = {
        "formats": [
            {
                "format_id": "douyin-api-higher",
                "url": "https://media.example/higher.mp4",
                "width": 720,
                "height": 1280,
                "_douyin_probe_bit_rate": 2_000_001,
            },
            {
                "format_id": "douyin-api-lower",
                "url": "https://media.example/lower.mp4",
                "width": 720,
                "height": 1280,
                "_douyin_probe_bit_rate": 2_000_000,
            },
        ]
    }
    selected = MediaDownloader._highest_verified_douyin_format(
        info, max_short_edge=720
    )
    assert selected is not None
    assert selected["format_id"] == "douyin-api-higher"


def test_different_content_is_published_as_a_sibling_not_reused(tmp_path) -> None:
    destination = tmp_path / "video.mp4"
    first = tmp_path / "first.tmp"
    second = tmp_path / "second.tmp"
    same = tmp_path / "same.tmp"
    first.write_bytes(b"A" * 256)
    second.write_bytes(b"B" * 256)
    same.write_bytes(b"A" * 256)

    assert publish_or_reuse_identical(first, destination) == destination
    published = publish_or_reuse_identical(second, destination)
    assert published.name == "video (2).mp4"
    # 内容完全相同才复用，避免把旧档位文件误当成新档位结果。
    assert publish_or_reuse_identical(same, destination) == destination


def test_frontend_exposes_quality_control_and_sends_it(tmp_path) -> None:
    root = Path(__file__).resolve().parents[1] / "app" / "static"
    html = (root / "index.html").read_text("utf-8")
    js = (root / "home.js").read_text("utf-8")
    assert '<select id="download-quality"' in html
    for value in ("original", "1080p", "720p", "480p"):
        assert f'<option value="{value}"' in html
    assert "下载前选择规格" in html
    assert "竖屏按短边" in html
    assert "quality: selectedQuality()" in js
    assert "downloadQuality: selectedQuality()" in js
    assert "qualityLabel(job.quality)" in js


def test_quality_mismatch_note_only_applies_to_supported_platforms(tmp_path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    source = (Path(__file__).resolve().parents[1] / "app/static/home.js").read_text(
        "utf-8"
    )
    marker = "  initialize();"
    assert marker in source
    source = source.replace(marker, "  window.__qualityMismatchNote = qualityMismatchNote;")
    script = """
const vm = require('vm'), assert = require('assert');
const window = {};
vm.runInNewContext(SOURCE, {
  window, URL, console,
  document: {querySelector: () => null, querySelectorAll: () => []},
  localStorage: {getItem: () => null, setItem: () => {}}
});
const note = window.__qualityMismatchNote;
const cases = [
  ['xiaohongshu', '480p', '1080x1440', ''],
  ['kuaishou', '480p', '1080x1440', ''],
  ['wechat', '720p', '1080x1920', ''],
  ['xhs', '480p', '1080x1440', ''],
  ['douyin', 'original', '1080x1440', ''],
  ['douyin', '480p', '1080x1440', '实际分辨率高于请求规格（480p）'],
  ['selected-douyin', '720p', '1080x1920', '实际分辨率高于请求规格（720p）'],
  ['bilibili', '480p', '1920x1080', '实际分辨率高于请求规格（480p）'],
  ['youtube', '720p', '1080x1920', '实际分辨率高于请求规格（720p）'],
];
for (const [platform, quality, resolution, expected] of cases) {
  assert.strictEqual(note({platform, quality}, {resolution}), expected);
}
""".replace("SOURCE", json.dumps(source, ensure_ascii=False), 1)
    path = tmp_path / "quality-mismatch.js"
    path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [node, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=45
    )
    assert result.returncode == 0, result.stderr
