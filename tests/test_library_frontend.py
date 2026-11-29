"""资料库页码分页 / 时间检索的前端行为测试（Node vm 黑盒执行 home.js）。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

_HOOKS = """
  window.libraryTest = {
    state, loadLibrary, libraryQueryParts, updateLibraryPager,
    scheduleLibraryReload, libraryTimeInvalid, view, invalidateLibraryPending,
    qualityMismatchNote, libraryJob,
    setApi(value) { api = value; },
    setHooks() {
      render = () => {}; updateComposerCompact = () => {}; toast = () => {};
      connection = () => {}; updateLinkInsights = () => {};
      loadPlatformCapabilities = () => {}; loadCache = () => {};
    }
  };
"""

# home.js 在 render/view 中会访问这些节点；测试只提供分页与时间控件所需的最小集合。
_PREAMBLE = """
const vm = require('vm'), assert = require('assert');
const nodes = {
  '#library-pager': {hidden: false},
  '#library-page-label': {textContent: ''},
  '#library-page-prev': {disabled: false},
  '#library-page-next': {disabled: false},
  '#library-page-input': {value: '1', max: '1'},
  '#library-page-status': {textContent: ''},
  '#library-time-error': {textContent: ''},
  '#composer': {hidden: true, classList: {toggle() {}}},
  '#composer-toggle': null,
  '#tasks-section': {dataset: {}},
  '#page-title': {textContent: ''}, '#page-subtitle': {textContent: ''},
  '#tasks-title': {textContent: ''}, '#task-scope': {textContent: ''},
  '#show-all': {hidden: false}, '#show-completed': {hidden: false},
  '#new-download': {hidden: false}, '#manage-completed': {hidden: false, setAttribute() {}, textContent: ''},
  '#task-filters': {hidden: false}, '#task-tabs': {hidden: false, setAttribute() {}},
  '#media-tabs': {hidden: false, setAttribute() {}}, '#completed-controls': {hidden: false},
  '#task-search': {value: '', setAttribute() {}},
  '#task-list': {innerHTML: '', querySelectorAll: () => [], addEventListener() {}},
};
const document = {
  querySelector: selector => nodes[selector] || null,
  querySelectorAll: () => [],
  activeElement: null,
  documentElement: {dataset: {}},
};
const window = {};
vm.runInNewContext(SOURCE_CODE, {window, document, URL, console, AbortController, AbortSignal});
const test = window.libraryTest;
test.setHooks();
test.state.ready = false;
"""


def _source() -> str:
    source = (ROOT / "app/static/home.js").read_text("utf-8")
    marker = "  initialize();"
    assert marker in source
    return source.replace(marker, _HOOKS)


def _run(tmp_path: Path, body: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    script = (_PREAMBLE + body).replace("SOURCE_CODE", json.dumps(_source(), ensure_ascii=False))
    path = tmp_path / "library-pagination-test.js"
    path.write_text(script, encoding="utf-8")
    # Windows CI 上 Node 冷启动 + 全量测试并行时 15s 容易偶发超时，放宽到 45s。
    result = subprocess.run([node, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=45)
    assert result.returncode == 0, result.stderr


def test_library_query_includes_page_and_time_params(tmp_path: Path) -> None:
    _run(tmp_path, """
test.state.view = 'completed';
test.state.library.page = 2;
test.state.library.timeField = 'finished';
test.state.library.dateFrom = '2026-11-24';
test.state.library.dateTo = '2026-11-25';
test.state.library.order = ['j:old'];
const calls = [];
test.setApi(async path => {
  calls.push(path);
  return {
    items: [
      {id: 'new1', title: 't1', platform: 'bilibili', status: 'completed', created_at: '2026-11-24T10:00:00+00:00', media_type: 'video'},
      {id: 'new2', title: 't2', platform: 'bilibili', status: 'completed', created_at: '2026-11-24T11:00:00+00:00', media_type: 'video'},
    ],
    page: 2, page_count: 3, has_prev: true, has_next: true,
    total_estimate: 120, index_status: 'ready', next_cursor: 'cur',
  };
});
(async () => {
  await test.loadLibrary({page: 2});
  assert(calls[0].includes('page=2'));
  const params = new URL('http://x/?' + calls[0]).searchParams;
  assert(params.get('finished_from').startsWith('2026-11-24T00:00:00'));
  assert(params.get('finished_to').startsWith('2026-11-26T00:00:00'));
  assert.deepStrictEqual(test.state.library.order, ['j:new1', 'j:new2']); // 整页替换，不追加
  assert.strictEqual(nodes['#library-page-label'].textContent, '第 2/3 页');
  assert.strictEqual(nodes['#library-page-prev'].disabled, false);
  assert.strictEqual(nodes['#library-page-next'].disabled, false);
  assert(nodes['#library-page-status'].textContent.includes('120'));
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_date_only_filter_is_sent_as_local_midnight_boundary(tmp_path: Path) -> None:
    """日期控件是本地日期，不能让后端把它固定按 UTC 解释。"""
    _run(tmp_path, """
test.state.view = 'completed';
test.state.library.timeField = 'created';
test.state.library.dateFrom = '2026-11-24';
test.state.library.dateTo = '2026-11-24';
const params = new URL('http://x/?' + test.libraryQueryParts().join('&')).searchParams;
const from = params.get('created_from'), to = params.get('created_to');
assert(/^2026-11-24T00:00:00[+-]\\d\\d:\\d\\d$/.test(from), from);
assert(/^2026-11-25T00:00:00[+-]\\d\\d:\\d\\d$/.test(to), to);
for (const [value, day] of [[from, 24], [to, 25]]) {
  const parsed = new Date(value);
  assert.strictEqual(parsed.getFullYear(), 2026);
  assert.strictEqual(parsed.getMonth(), 10);
  assert.strictEqual(parsed.getDate(), day);
  assert.strictEqual(parsed.getHours(), 0); // 回到浏览器本地当日 00:00
}
const offset = -new Date(2026, 10, 24, 0, 0, 0).getTimezoneOffset();
const sign = offset >= 0 ? '+' : '-';
const pad = n => String(Math.abs(n)).padStart(2, '0');
assert(from.endsWith(`${sign}${pad(Math.floor(offset / 60))}:${pad(offset % 60)}`), from);
""")


def test_stale_page_response_is_discarded_and_request_aborted(tmp_path: Path) -> None:
    _run(tmp_path, """
test.state.view = 'completed';
const signals = [], resolvers = [];
test.setApi((path, method, body, options) => {
  signals.push(options && options.signal);
  return new Promise(resolve => { resolvers.push(resolve); });
});
(async () => {
  const first = test.loadLibrary({page: 2});
  const second = test.loadLibrary({page: 3});
  assert.strictEqual(signals[0].aborted, true); // 第二次翻页取消了第一次
  resolvers[0]({items: [{id: 'stale', status: 'completed', platform: 'bilibili', created_at: '2026-11-23T10:00:00+00:00'}], page: 2, page_count: 3, has_prev: true, has_next: true});
  resolvers[1]({items: [{id: 'fresh', status: 'completed', platform: 'bilibili', created_at: '2026-11-23T11:00:00+00:00'}], page: 3, page_count: 3, has_prev: true, has_next: false});
  await Promise.all([first, second]);
  assert.deepStrictEqual(test.state.library.order, ['j:fresh']); // 旧响应未写入
  assert.strictEqual(nodes['#library-page-label'].textContent, '第 3/3 页');
  assert.strictEqual(nodes['#library-page-next'].disabled, true);
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_filter_change_resets_page_and_invalidates_pending(tmp_path: Path) -> None:
    _run(tmp_path, """
test.state.view = 'completed';
test.state.library.page = 3;
test.state.library.timeField = 'created';
test.state.library.dateFrom = '2026-11-24';
test.state.library.dateTo = '2026-11-25';
const calls = [];
test.setApi(async path => {
  calls.push(path);
  return {items: [], page: 1, page_count: 1, has_prev: false, has_next: false, total_estimate: 0};
});
(async () => {
  const before = test.state.library.requestId;
  test.scheduleLibraryReload(); // 调度时立即作废在途请求并归第 1 页
  assert(test.state.library.requestId > before);
  assert.strictEqual(test.state.library.page, 1);
  await new Promise(resolve => process.nextTick(resolve));
  assert(calls[0].includes('page=1'));
  const params = new URL('http://x/?' + calls[0]).searchParams;
  assert(params.get('created_from').startsWith('2026-11-24T00:00:00'));
  assert(params.get('created_to').startsWith('2026-11-26T00:00:00'));
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_wechat_supplement_only_on_first_page_with_time_filter(tmp_path: Path) -> None:
    _run(tmp_path, """
test.state.view = 'completed';
test.state.library.timeField = 'finished';
test.state.library.dateFrom = '2026-11-24';
test.state.library.dateTo = '2026-11-24';
const wechatCalls = [];
test.setApi(async path => {
  if (path.includes('/api/wechat/jobs')) {
    wechatCalls.push(path);
    // 真实 /api/wechat/jobs 返回遗留记录，不保证带时间戳。
    return [
      {id: 'w1', status: 'completed'},
      {id: 'w2', status: 'completed', finished_at: '2026-11-24T12:00:00+00:00'},
      {id: 'w3', status: 'completed'},
      // 创建时间落在区间内但没有完成时间：按完成时间检索不得命中。
      {id: 'w4', status: 'completed', created_at: '2026-11-24T10:00:00+00:00'},
    ];
  }
  return {items: [], page: 1, page_count: 1, has_prev: false, has_next: false, total_estimate: 0};
});
(async () => {
  await test.loadLibrary({page: 1});
  assert.strictEqual(wechatCalls.length, 1);
  assert.deepStrictEqual(test.state.library.wechatKeys, ['w:w2']); // 按完成时间前端过滤
  await test.loadLibrary({page: 2});
  assert.strictEqual(wechatCalls.length, 1); // 翻页不再补微信、不重复条目
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_wechat_time_filter_uses_local_day_not_utc_prefix(tmp_path: Path) -> None:
    """微信补齐记录的时间筛选必须和日期控件的本地日期同口径。"""
    _run(tmp_path, """
const localDay = value => {
  const d = new Date(value), pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
};
const crossMidnight = '2026-11-24T17:00:00+00:00';
const sameLocalDay = '2026-11-23T17:00:00+00:00'; // UTC+8 下同为本地 24 日凌晨
const target = localDay(sameLocalDay);
test.state.view = 'completed';
test.state.library.timeField = 'created';
test.state.library.dateFrom = target;
test.state.library.dateTo = target;
test.setApi(async path => path.includes('/api/wechat/jobs')
  ? [
      {id: 'cross', status: 'completed', created_at: crossMidnight},
      {id: 'local', status: 'completed', created_at: sameLocalDay},
    ]
  : {items: [], page: 1, page_count: 1, has_prev: false, has_next: false, total_estimate: 0});
(async () => {
  await test.loadLibrary({page: 1});
  assert.deepStrictEqual(test.state.library.wechatKeys, ['w:local']);
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_leaving_completed_view_invalidates_pending_request(tmp_path: Path) -> None:
    _run(tmp_path, """
test.state.view = 'completed';
test.state.everLoaded = false; // 避免 view() 触发 refresh()
let signal;
test.setApi((path, method, body, options) => {
  signal = options && options.signal;
  return new Promise(() => {}); // 永不返回，模拟在途请求
});
(async () => {
  test.loadLibrary({page: 2});
  assert(signal && !signal.aborted);
  const before = test.state.library.requestId;
  test.view('home');
  assert(test.state.library.requestId > before);
  assert.strictEqual(signal.aborted, true);
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_invalid_time_range_blocks_request(tmp_path: Path) -> None:
    _run(tmp_path, """
test.state.view = 'completed';
test.state.library.dateFrom = '2026-11-26';
test.state.library.dateTo = '2026-11-24';
let called = false;
test.setApi(async () => { called = true; return {}; });
test.scheduleLibraryReload();
assert.strictEqual(called, false);
assert(nodes['#library-time-error'].textContent.includes('起始日期'));
""")


def test_clamped_last_page_response_does_not_blank_current_page(tmp_path: Path) -> None:
    """回显页码夹到末页时，前端必须用同页的 items 覆盖，而不是显示空末页。"""
    _run(tmp_path, """
test.state.view = 'completed';
test.state.library.order = ['j:old1', 'j:old2'];
test.setApi(async path => {
  assert(path.includes('page=3'));
  return {
    items: [
      {id: 'last', title: '末页', platform: 'bilibili', status: 'completed',
       created_at: '2026-11-24T10:00:00+00:00', media_type: 'video'},
    ],
    page: 3, page_count: 3, has_prev: true, has_next: false, total_estimate: 5,
    index_status: 'ready', next_cursor: null,
  };
});
(async () => {
  await test.loadLibrary({page: 3});
  assert.deepStrictEqual(test.state.library.order, ['j:last']);
  assert.strictEqual(test.state.library.page, 3);
  assert.strictEqual(nodes['#library-page-label'].textContent, '第 3/3 页');
  assert(nodes['#library-page-status'].textContent.includes('5'));
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_restored_invalid_range_blocks_load_and_view_requests(tmp_path: Path) -> None:
    """启动/切回资料库路径也必须拦住持久化的倒序日期区间。"""
    _run(tmp_path, """
(async () => {
  test.state.view = 'completed';
  test.state.library.dateFrom = '2026-11-26';
  test.state.library.dateTo = '2026-11-24';
  let called = false;
  test.setApi(async () => { called = true; return {}; });
  await test.loadLibrary({page: 1});
  assert.strictEqual(called, false); // 不会因为 400 进入离线态
  assert(nodes['#library-time-error'].textContent.includes('起始日期'));

  nodes['#library-time-error'].textContent = '';
  test.state.view = 'home';
  test.state.everLoaded = false; // 避免 view() 触发 refresh()
  test.view('completed');
  assert(nodes['#library-time-error'].textContent.includes('起始日期'));
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_unscheduled_library_reload_failure_is_reported(tmp_path: Path) -> None:
    """fire-and-forget 的翻页/筛选请求失败时不得产生未处理拒绝或静默失败。"""
    _run(tmp_path, """
const unhandled = [];
process.on('unhandledRejection', error => unhandled.push(error));
(async () => {
  test.state.view = 'completed';
  test.state.library.dateFrom = ''; test.state.library.dateTo = '';
  test.setApi(async () => { throw new Error('服务内部错误'); });
  test.scheduleLibraryReload(); // 定时器缺省时内部直接 fire-and-forget 调用
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.strictEqual(unhandled.length, 0);
  assert(nodes['#library-page-status'].textContent.includes('读取失败：服务内部错误'));
  assert.strictEqual(test.state.library.loading, false);
})().catch(error => {console.error(error); process.exitCode = 1;});
""")


def test_library_job_carries_quality_for_detail_and_mismatch_note(tmp_path: Path) -> None:
    """资料库条目必须带 quality，详情规格和分辨率提示才不会失效。"""
    _run(tmp_path, """
const base = {id: 'j1', title: 't', platform: 'douyin', status: 'completed',
              created_at: '2026-11-24T10:00:00+00:00'};
const capped = test.libraryJob({...base, quality: '480p'});
assert.strictEqual(capped.quality, '480p');
const legacy = test.libraryJob(base);
assert.strictEqual(legacy.quality, 'original');
const invalid = test.libraryJob({...base, quality: 'nonsense'});
assert.strictEqual(invalid.quality, 'original');
assert.strictEqual(
  test.qualityMismatchNote(capped, {media_type: 'video', resolution: '1080x1920'}),
  '实际分辨率高于请求规格（480p）');
""")


def test_quality_mismatch_note_skips_douyin_images(tmp_path: Path) -> None:
    """抖音图集/Live Photo 固定按原画保存，不能显示「高于请求规格」。"""
    _run(tmp_path, """
const job = {platform: 'douyin', quality: '480p'};
const video = {media_type: 'video', resolution: '1440x2560'};
const image = {media_type: 'image', resolution: '1440x2560'};
const live = {media_type: 'image', metadata: {live_photo: true}, resolution: '1440x2560'};
assert(test.qualityMismatchNote(job, video).includes('实际分辨率高于请求规格（480p）'));
assert.strictEqual(test.qualityMismatchNote(job, image), '');
assert.strictEqual(test.qualityMismatchNote(job, live), '');
const bili = {platform: 'bilibili', quality: '480p'};
assert(test.qualityMismatchNote(bili, video).includes('实际分辨率高于请求规格'));
""")


def test_aborted_page_request_does_not_leak_unhandled_rejection(tmp_path: Path) -> None:
    """快速翻页时旧请求被 abort，其取消错误必须被 loadLibrary 内部吞掉。"""
    _run(tmp_path, """
const unhandled = [];
process.on('unhandledRejection', error => unhandled.push(error));
test.state.view = 'completed';
let resolveSecond;
test.setApi((path, method, body, options) => new Promise((resolve, reject) => {
  if (options && options.signal) {
    options.signal.addEventListener('abort', () => {
      const error = new Error('请求已取消'); error.aborted = true; reject(error);
    }, {once: true});
  }
  if (path.includes('page=3')) resolveSecond = resolve;
}));
(async () => {
  const first = test.loadLibrary({page: 2}); // 调用方不 await，模拟 goLibraryPage
  const second = test.loadLibrary({page: 3}); // 主动取消 first
  resolveSecond({items: [], page: 3, page_count: 3, has_prev: true, has_next: false});
  await Promise.all([first, second]); // first 应正常 resolve，而非 reject
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.strictEqual(unhandled.length, 0);
  assert.strictEqual(first.constructor.name, 'Promise');
})().catch(error => {console.error(error); process.exitCode = 1;});
""")
