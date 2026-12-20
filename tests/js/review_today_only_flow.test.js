// 汇总审阅页「只看今天」开关的浏览器端行为测试。
// 由 tests/test_review_today_only_js_behavior.py 经 pytest 触发，不要直接用 node 运行。
//
// 覆盖的行为约定（改动这些行为时必须同步更新本文件）：
// 1. 默认关闭：首次加载的 /review 请求不带 created_on，列表显示全部；
// 2. 点开后两个桶的 /review 请求都带 created_on=上海时区今天，列表只剩当天条目，
//    按钮 aria-pressed=true，当前报别的计数写成「今天 N / 全部」；
// 3. 开启时排序模式按钮禁用；再点一次关闭后恢复全部条目、排序按钮可用；
// 4. 不写 localStorage（默认关、不记忆）；
// 5. 开启后出现日期框（默认今天），改日期后按所选日期重新取数，关闭后日期框隐藏。
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { bootPage, waitFor } = require('./manual_filter_harness');

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function shanghaiToday() {
    return new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'
    }).format(new Date());
}

function reviewItem(id, status, createdDate) {
    return {
        article_id: id,
        title: `标题${id}`,
        summary: '摘要内容',
        llm_summary: 'LLM摘要',
        llm_source_display: '测试来源',
        source: 'toutiao',
        url: `https://example.com/${id}`,
        report_type: 'zongbao',
        status,
        version: 1,
        group_key: 'internal_positive',
        bonus_keywords: [],
        llm_source_raw: null,
        created_date: createdDate,
    };
}

function reviewCardIds(page) {
    return [...page.document.querySelectorAll('#review-list .article-card')]
        .map((card) => card.dataset.id);
}

async function drainServer(page) {
    await waitFor(() => page.server.inflight === 0);
    await sleep(10);
}

test('只看今天：默认关，开启后按上海今天取数，关闭后恢复全部', async () => {
    const today = shanghaiToday();
    const items = {
        selected: [reviewItem('t1', 'selected', today), reviewItem('o1', 'selected', '2025-01-01')],
        backup: [
            reviewItem('t2', 'backup', today),
            reviewItem('o2', 'backup', '2025-01-01'),
            reviewItem('o3', 'backup', '2025-01-02'),
        ],
    };
    const page = await bootPage('admin', { reviewItems: items });
    try {
        const { document, server } = page;
        assert.ok(await waitFor(() => server.requests('review-list').length >= 2 && server.inflight === 0));
        const btn = document.getElementById('btn-review-today-only');
        assert.ok(btn, '应渲染「只看今天」按钮');
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        server.requests('review-list').forEach((entry) => {
            assert.equal(entry.search.created_on, undefined, '默认不应带 created_on');
        });
        assert.deepEqual(reviewCardIds(page).sort(), ['o1', 't1']);

        const before = server.requests('review-list').length;
        btn.click();
        assert.ok(await waitFor(() => server.requests('review-list').length >= before + 2
            && server.inflight === 0));
        const filtered = server.requests('review-list').slice(before);
        assert.equal(filtered.length, 2);
        filtered.forEach((entry) => assert.equal(entry.search.created_on, today));
        assert.deepEqual(reviewCardIds(page), ['t1']);
        assert.equal(btn.getAttribute('aria-pressed'), 'true');
        assert.ok(btn.classList.contains('active'));
        assert.ok(document.getElementById('btn-toggle-sort').disabled, '只看今天时排序模式应禁用');
        const railText = [...document.querySelectorAll('[data-view="backup"][data-report-type="zongbao"]')]
            .map((el) => el.textContent).join(' ');
        assert.match(railText, /当天 1 \//);
        const dateInput = document.getElementById('review-today-only-date');
        assert.equal(dateInput.hidden, false, '开启后应出现日期框');
        assert.equal(dateInput.value, today);

        const beforeDate = server.requests('review-list').length;
        dateInput.value = '2025-01-01';
        page.fireChange(dateInput);
        assert.ok(await waitFor(() => server.requests('review-list').length >= beforeDate + 2
            && server.inflight === 0));
        server.requests('review-list').slice(beforeDate)
            .forEach((entry) => assert.equal(entry.search.created_on, '2025-01-01'));
        assert.deepEqual(reviewCardIds(page), ['o1']);

        const again = server.requests('review-list').length;
        btn.click();
        assert.ok(await waitFor(() => server.requests('review-list').length >= again + 2
            && server.inflight === 0));
        server.requests('review-list').slice(again)
            .forEach((entry) => assert.equal(entry.search.created_on, undefined));
        assert.deepEqual(reviewCardIds(page).sort(), ['o1', 't1']);
        assert.equal(btn.getAttribute('aria-pressed'), 'false');
        assert.equal(document.getElementById('review-today-only-date').hidden, true);
        assert.equal(document.getElementById('btn-toggle-sort').disabled, false);
        const stored = Object.keys(page.window.localStorage).filter((key) => /today/i.test(key));
        assert.deepEqual(stored, [], '不应记忆开关状态');
    } finally {
        await drainServer(page);
        page.close();
    }
});
