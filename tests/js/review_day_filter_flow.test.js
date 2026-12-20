// 汇总审阅页「入库日期」下拉筛选的浏览器端行为测试。
// 由 tests/test_review_day_filter_js_behavior.py 经 pytest 触发，不要直接用 node 运行。
//
// 覆盖的行为约定（改动这些行为时必须同步更新本文件）：
// 1. 默认「全部」：首次加载的 /review 请求不带 created_on，提示行隐藏；
// 2. 选「今天」「昨天」：两个桶的 /review 都带上海时区对应日期，列表只剩那天的条目，
//    提示行出现并写明日期与「本栏共 N 条，显示 M 条」，当前报别计数写成「M / N」，
//    排序模式按钮禁用；
// 3. 选「指定日期…」才出现日期框，改日期按所选日期取数；
// 4. 提示行「显示全部」回到全部：下拉复位、日期框与提示行隐藏、请求不再带 created_on；
// 5. 不写 localStorage（默认全部、不记忆）。
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { bootPage, waitFor } = require('./manual_filter_harness');

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function shanghaiDay(offsetDays = 0) {
    const today = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'
    }).format(new Date());
    const base = new Date(`${today}T00:00:00Z`);
    base.setUTCDate(base.getUTCDate() + offsetDays);
    return base.toISOString().slice(0, 10);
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
        .map((card) => card.dataset.id)
        .sort();
}

async function drainServer(page) {
    await waitFor(() => page.server.inflight === 0);
    await sleep(10);
}

async function choose(page, value) {
    const before = page.server.requests('review-list').length;
    const select = page.document.getElementById('review-day-filter-select');
    select.value = value;
    page.fireChange(select);
    assert.ok(await waitFor(() => page.server.requests('review-list').length >= before + 2
        && page.server.inflight === 0), `选「${value}」后未重新取数`);
    return page.server.requests('review-list').slice(before);
}

test('入库日期：全部 → 今天 → 昨天 → 指定日期 → 显示全部', async () => {
    const today = shanghaiDay(0);
    const yesterday = shanghaiDay(-1);
    const items = {
        selected: [
            reviewItem('t1', 'selected', today),
            reviewItem('y1', 'selected', yesterday),
            reviewItem('o1', 'selected', '2025-01-01'),
        ],
        backup: [reviewItem('t2', 'backup', today)],
    };
    const page = await bootPage('admin', { reviewItems: items });
    try {
        const { document, server } = page;
        assert.ok(await waitFor(() => server.requests('review-list').length >= 2 && server.inflight === 0));
        const select = document.getElementById('review-day-filter-select');
        const dateInput = document.getElementById('review-day-filter-date');
        const hint = document.getElementById('review-day-filter-hint');
        assert.ok(select && dateInput && hint, '应渲染下拉、日期框与提示行');
        assert.equal(select.value, 'all');
        assert.equal(dateInput.hidden, true);
        assert.equal(hint.hidden, true);
        server.requests('review-list').forEach((entry) => assert.equal(entry.search.created_on, undefined));
        assert.deepEqual(reviewCardIds(page), ['o1', 't1', 'y1']);

        (await choose(page, 'today')).forEach((entry) => assert.equal(entry.search.created_on, today));
        assert.deepEqual(reviewCardIds(page), ['t1']);
        assert.equal(hint.hidden, false);
        const hintText = document.getElementById('review-day-filter-hint-text').textContent;
        assert.match(hintText, new RegExp(`今天（${today}）`));
        assert.match(hintText, /显示 1 条/);
        assert.equal(dateInput.hidden, true, '今天/昨天不需要日期框');
        assert.ok(document.getElementById('btn-toggle-sort').disabled, '筛选时排序模式应禁用');
        const rail = document.querySelector('[data-view="selected"][data-report-type="zongbao"]');
        assert.match(rail.textContent, /\(1 \/ \d+\)/);

        (await choose(page, 'yesterday')).forEach((entry) => assert.equal(entry.search.created_on, yesterday));
        assert.deepEqual(reviewCardIds(page), ['y1']);

        (await choose(page, 'custom')).forEach((entry) => assert.equal(entry.search.created_on, yesterday));
        assert.equal(dateInput.hidden, false, '指定日期应出现日期框');
        assert.equal(dateInput.value, yesterday, '切到指定日期沿用当前生效的那天');

        const beforeDate = server.requests('review-list').length;
        dateInput.value = '2025-01-01';
        page.fireChange(dateInput);
        assert.ok(await waitFor(() => server.requests('review-list').length >= beforeDate + 2
            && server.inflight === 0));
        server.requests('review-list').slice(beforeDate)
            .forEach((entry) => assert.equal(entry.search.created_on, '2025-01-01'));
        assert.deepEqual(reviewCardIds(page), ['o1']);

        const beforeClear = server.requests('review-list').length;
        document.getElementById('review-day-filter-clear').click();
        assert.ok(await waitFor(() => server.requests('review-list').length >= beforeClear + 2
            && server.inflight === 0));
        server.requests('review-list').slice(beforeClear)
            .forEach((entry) => assert.equal(entry.search.created_on, undefined));
        assert.deepEqual(reviewCardIds(page), ['o1', 't1', 'y1']);
        assert.equal(select.value, 'all');
        assert.equal(dateInput.hidden, true);
        assert.equal(hint.hidden, true);
        assert.equal(document.getElementById('btn-toggle-sort').disabled, false);
        const stored = Object.keys(page.window.localStorage).filter((key) => /day|today|created/i.test(key));
        assert.deepEqual(stored, [], '不应记忆筛选状态');
    } finally {
        await drainServer(page);
        page.close();
    }
});
