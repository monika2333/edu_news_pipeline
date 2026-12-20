// 人工筛选页（管理员 /manual_filter 与值班 /duty）的 jsdom 行为测试夹具。
//
// 页面 HTML 由 pytest 包装层（tests/test_manual_filter_js_behavior.py）经真实路由渲染后
// 写入临时文件，通过环境变量传入；脚本按模板中的 <script> 顺序内联执行，
// 走真实的 DOMContentLoaded 启动流程。后端由 FakeWorkspaceServer 模拟：
// 校验乐观锁版本（不符返回 409），并可按请求类型「扣住」下一次请求，
// 由测试显式放行，从而确定地构造并发时序，不依赖固定等待。
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { JSDOM, VirtualConsole } = require('jsdom');

const STATIC_DIR = process.env.CONSOLE_STATIC_DIR;
const PAGE_HTML = {
    duty: process.env.FILTER_PAGE_DUTY_HTML,
    admin: process.env.FILTER_PAGE_ADMIN_HTML,
};

const unhandledRejections = [];
process.on('unhandledRejection', (reason) => {
    unhandledRejections.push(String((reason && reason.stack) || reason));
});

function nextTick() {
    return new Promise((resolve) => setImmediate(resolve));
}

// 轮询等待条件成立；只用于「最终会成立」的正向条件，超时即失败。
async function waitFor(predicate, timeoutMs = 3000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
        try {
            if (predicate()) return true;
        } catch (error) {
            // 条件依赖的 DOM 可能尚未渲染，继续等待
        }
        await new Promise((resolve) => setTimeout(resolve, 5));
    }
    return false;
}

function inlineScripts(html) {
    if (!STATIC_DIR) throw new Error('CONSOLE_STATIC_DIR 未设置');
    return html.replace(/<script\s+src="([^"]+)"[^>]*>\s*<\/script>/g, (match, src) => {
        const cleanSrc = src.split('?')[0];
        if (!cleanSrc.startsWith('/static/')) return '';
        if (cleanSrc.includes('/vendor/')) {
            return '<script>window.Sortable = function () { return { destroy() {} }; };'
                + 'window.Sortable.create = () => ({ destroy() {} });</script>';
        }
        const file = path.join(STATIC_DIR, cleanSrc.slice('/static/'.length));
        if (!fs.existsSync(file)) throw new Error(`模板引用的脚本不存在：${cleanSrc}`);
        const code = fs.readFileSync(file, 'utf8').replace(/<\/script>/gi, '<\\/script>');
        return `<script>${code}</script>`;
    });
}

class FakeWorkspaceServer {
    constructor({
        articleCount = 0,
        clusters = null,
        reviewItems = null,
        discardedItems = null,
        // article_id -> { is_beijing_related, sentiment_label }，用于覆盖卡片分类标签；
        // 未指定的文章沿用默认的「京内 + positive」（筛选页候选列表本身按分类桶查询）
        articleCategories = null,
        // article_id -> /api/articles/content 响应体（可只给差异字段，其余自动补全）；
        // 未播种的 id 返回与后端一致的全 null 兜底响应
        articleContents = null,
        // /preview-header 的响应体；null / available=false 表示「没有期号基准」
        previewHeader = null,
        // /duplicate-check 的响应：二维数组，每组是重复新闻的 article_id。
        // 组内条目必须在 reviewItems 里（弹窗渲染时会按当前审阅列表过滤）。
        duplicateGroups = null,
    } = {}) {
        this.articles = new Map();
        for (let index = 0; index < articleCount; index += 1) {
            const id = `a${String(index).padStart(2, '0')}`;
            this.articles.set(id, {
                article_id: id,
                title: `标题${id}`,
                llm_summary: `LLM摘要${id}`,
                llm_source_display: `来源${id}`,
                manual_summary: null,
                manual_source: null,
                version: 1,
                decision: 'pending',
                ...((articleCategories && articleCategories[id]) || {}),
            });
        }
        // clusters：二维数组，每组是一个聚类的文章 id；未列出的文章各自成为单条聚类
        this.clusterGroups = clusters || [];
        // 审阅页数据：GET /api/manual_filter/review 按条目自身的 status 过滤返回。
        // 兼容两种入参：数组（全部视为 selected，需自带 status 字段）或
        // { selected: [...], backup: [...] } 对象。
        if (Array.isArray(reviewItems)) {
            this.reviewItems = reviewItems;
        } else {
            this.reviewItems = [
                ...((reviewItems && reviewItems.selected) || []),
                ...((reviewItems && reviewItems.backup) || []),
            ];
        }
        // 放弃页数据：/discarded（管理员）与 /reviews?decision=discarded（值班）共用，
        // 条件参数（q / 分类 / 分数 / decided_since / batch_decided_at）在此模拟
        this.discardedItems = discardedItems || [];
        this.articleContents = articleContents || {};
        this.previewHeader = previewHeader;
        this.duplicateGroups = duplicateGroups || [];
        this.log = [];
        this.inflight = 0;
        this.holds = {};
        this.held = [];
        this.failNext = {};
        this.failNextStatus = {};
    }

    // /decide 同时服务候选列表与审阅页：候选在 articles，审阅条目在 reviewItems
    reviewRecord(id) {
        return this.articles.get(id)
            || this.reviewItems.find((item) => item.article_id === id)
            || null;
    }

    // /order：把 ids 对应条目当前占据的槽位，按 ids 的顺序重新填回
    reorderReviewItems(ids) {
        const records = ids
            .map((id) => this.reviewItems.find((item) => item.article_id === id))
            .filter(Boolean);
        const slots = records
            .map((record) => this.reviewItems.indexOf(record))
            .sort((a, b) => a - b);
        slots.forEach((slot, index) => {
            this.reviewItems[slot] = records[index];
        });
    }

    // /duplicate-check 响应里的单个条目：字段与后端 _response_item 同构，
    // 只补测试关心的字段，其余交给弹窗侧的 reconcile 用当前审阅数据覆盖
    duplicateReviewResponseItem(articleId) {
        const record = this.reviewRecord(articleId) || {};
        return {
            article_id: articleId,
            title: record.title || `标题${articleId}`,
            summary: record.summary || record.llm_summary || '',
            source: record.source || 'toutiao',
            llm_source_display: record.llm_source_display || record.source || '测试来源',
            llm_source_raw: record.llm_source_raw || '',
            llm_source_manual: record.llm_source_manual || '',
            url: record.url || '',
            status: record.status || 'selected',
            report_type: record.report_type || 'zongbao',
            score: record.external_importance_score === undefined
                ? 80
                : record.external_importance_score,
            bonus_keywords: record.bonus_keywords || [],
        };
    }

    pendingArticles() {
        return [...this.articles.values()].filter((article) => article.decision === 'pending');
    }

    serializeItem(article) {
        return {
            article_id: article.article_id,
            title: article.title,
            summary: article.manual_summary ?? article.llm_summary,
            llm_source_display: article.manual_source ?? article.llm_source_display,
            version: article.version,
            status: 'pending',
            is_beijing_related: article.is_beijing_related === undefined ? true : article.is_beijing_related,
            sentiment_label: article.sentiment_label === undefined ? 'positive' : article.sentiment_label,
            bonus_keywords: article.bonus_keywords === undefined ? [] : article.bonus_keywords,
        };
    }

    clusterPage(params) {
        const limit = Number(params.get('limit') || 10);
        const offset = Number(params.get('offset') || 0);
        const pendingIds = new Set(this.pendingArticles().map((article) => article.article_id));
        const grouped = new Set(this.clusterGroups.flat());
        const clusters = [];
        this.clusterGroups.forEach((group, index) => {
            const members = group.filter((id) => pendingIds.has(id));
            if (members.length) clusters.push({ cluster_id: `c${index}`, members });
        });
        this.pendingArticles()
            .filter((article) => !grouped.has(article.article_id))
            .forEach((article) => {
                clusters.push({ cluster_id: `single-${article.article_id}`, members: [article.article_id] });
            });
        const page = clusters.slice(offset, offset + limit).map((cluster) => ({
            cluster_id: cluster.cluster_id,
            bucket_key: 'internal_positive',
            item_ids: cluster.members,
            items: cluster.members.map((id) => this.serializeItem(this.articles.get(id))),
            size: cluster.members.length,
        }));
        return {
            clusters: page,
            items: [],
            total: clusters.length,
            item_total: pendingIds.size,
            limit,
            offset,
            view_mode: 'browse',
        };
    }

    classify(url) {
        const pathname = url.pathname;
        if (pathname === '/api/articles/content') return 'article-content';
        if (pathname === '/api/articles/score-feedback') return 'article-score-feedback';
        if (pathname === '/api/articles/score-feedback/clear') return 'article-score-feedback-clear';
        if (pathname.endsWith('/preview-header')) return 'preview-header';
        if (pathname.endsWith('/clusters')) return 'list';
        // cleanup-candidates 必须在 candidates 之前判断（endsWith 会误匹配）
        if (pathname.endsWith('/cleanup-candidates')) return 'cleanup-candidates';
        if (pathname.endsWith('/candidates')) {
            // 管理员列表走 candidates?cluster=true；侧栏计数走 cluster=false，单独归类，避免占用列表扣押
            return url.searchParams.get('cluster') === 'true' ? 'list' : 'counts';
        }
        if (pathname.endsWith('/edit')) return 'edit';
        if (pathname.endsWith('/decide')) return 'decide';
        if (pathname.endsWith('/duplicate-check')) return 'duplicate-check';
        if (pathname.endsWith('/bulk-discard')) return 'bulk-discard';
        if (pathname.endsWith('/cleanup-review-buckets')) return 'cleanup-review-buckets';
        if (pathname.endsWith('/review')) return 'review-list';
        if (pathname.endsWith('/reviews')) {
            return url.searchParams.get('decision') === 'discarded' ? 'discard-list' : 'review-list';
        }
        if (pathname.endsWith('/discarded')) return 'discard-list';
        if (pathname.endsWith('/discarded-batches')) return 'discard-batches';
        if (pathname.endsWith('/bulk-restore')) return 'bulk-restore';
        if (pathname.endsWith('/order')) return 'review-order';
        return 'other';
    }

    // 与后端口径一致：decided_at 按 Asia/Shanghai 本地日期比较
    shanghaiLocalDate(value) {
        return new Intl.DateTimeFormat('en-CA', {
            timeZone: 'Asia/Shanghai',
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
        }).format(new Date(value));
    }

    filterDiscarded(params) {
        let items = this.discardedItems.slice();
        const q = (params.get('q') || '').trim().toLowerCase();
        if (q) items = items.filter((item) => (item.title || '').toLowerCase().includes(q));
        const region = params.get('region');
        if (region) items = items.filter((item) => (region === 'internal') === Boolean(item.is_beijing_related));
        const sentiment = params.get('sentiment');
        if (sentiment) items = items.filter((item) => (item.sentiment_label || '').toLowerCase() === sentiment);
        const minScore = params.get('min_score');
        if (minScore) items = items.filter((item) => Number(item.external_importance_score) >= Number(minScore));
        const maxScore = params.get('max_score');
        if (maxScore) items = items.filter((item) => Number(item.external_importance_score) <= Number(maxScore));
        const since = params.get('decided_since');
        if (since) items = items.filter((item) => item.decided_at && this.shanghaiLocalDate(item.decided_at) >= since);
        const batch = params.get('batch_decided_at');
        if (batch) items = items.filter((item) => item.decided_at === batch);
        return items;
    }

    discardedPage(params) {
        const limit = Number(params.get('limit') || 30);
        const offset = Number(params.get('offset') || 0);
        const items = this.filterDiscarded(params);
        return {
            items: items.slice(offset, offset + limit),
            total: items.length,
            limit,
            offset,
        };
    }

    respond(url, body) {
        const pathname = url.pathname;
        if (pathname === '/api/articles/content') {
            // 响应体与后端 NewsArticleContentResponse 同构；播种对象只写差异字段
            const id = url.searchParams.get('article_id') || '';
            const seeded = this.articleContents[id];
            if (seeded) return [200, { article_id: id, ...seeded }];
            return [200, {
                article_id: id,
                title: null,
                source: null,
                url: null,
                created_at: null,
                content_markdown: null,
                is_beijing_related: null,
                sentiment_label: null,
                external_importance_score: null,
                score_feedback: null,
            }];
        }
        // 原文抽屉/全库检索的评分反馈走通用文章接口：原样回显请求里的方向与备注
        if (pathname === '/api/articles/score-feedback') {
            return [200, {
                score_feedback: {
                    article_id: body.article_id,
                    feedback_type: body.feedback_type,
                    notes: body.notes || null,
                },
            }];
        }
        if (pathname === '/api/articles/score-feedback/clear') {
            return [200, { score_feedback: null }];
        }
        if (pathname.endsWith('/preview-header')) {
            const reportType = url.searchParams.get('report_type') || 'zongbao';
            if (this.previewHeader && this.previewHeader.available) {
                return [200, { report_type: reportType, ...this.previewHeader }];
            }
            return [200, {
                report_type: reportType,
                available: false,
                lines: [],
                title_line: '',
                issue_line: '',
                date_line: '',
                notices: ['尚未录入该报别的报送存档，无法推算期号'],
            }];
        }
        if (pathname === '/api/duty/shifts') {
            return [200, {
                items: [{
                    id: 's1',
                    status: 'active',
                    starts_at: '2026-09-11T00:00:00Z',
                    ends_at: '2026-09-12T00:00:00Z',
                }],
            }];
        }
        if (pathname.endsWith('/bulk-restore')) {
            const params = new URLSearchParams();
            Object.entries(body || {}).forEach(([key, value]) => {
                if (value !== null && value !== undefined && value !== '') params.set(key, String(value));
            });
            const dryRun = !body || body.dry_run !== false;
            const matched = this.filterDiscarded(params);
            if (dryRun) return [200, { matched: matched.length, updated: 0 }];
            const matchedIds = new Set(matched.map((item) => item.article_id));
            this.discardedItems = this.discardedItems.filter(
                (item) => !matchedIds.has(item.article_id)
            );
            return [200, { matched: matched.length, updated: matched.length }];
        }
        if (pathname.endsWith('/discarded')
            || (pathname.endsWith('/reviews') && url.searchParams.get('decision') === 'discarded')) {
            return [200, this.discardedPage(url.searchParams)];
        }
        if (pathname.endsWith('/discarded-batches')) {
            // 与后端口径一致：按 decided_at 分组、条数 >= 2、倒序取最近 10 个
            const groups = new Map();
            for (const item of this.discardedItems) {
                if (!item.decided_at) continue;
                groups.set(item.decided_at, (groups.get(item.decided_at) || 0) + 1);
            }
            const items = [...groups.entries()]
                .filter(([, count]) => count >= 2)
                .sort((a, b) => (a[0] < b[0] ? 1 : -1))
                .slice(0, 10)
                .map(([decided_at, count]) => ({ decided_at, count }));
            return [200, { items }];
        }
        // 值班端的审阅列表：workspace.js 的 loadAllDutyItems 按 /reviews 分页聚合
        if (pathname.endsWith('/reviews')) {
            const decision = url.searchParams.get('decision') || 'selected';
            const items = this.reviewItems.filter(
                (item) => (item.status || 'selected') === decision
            );
            return [200, { items, total: items.length, limit: 200, offset: 0 }];
        }
        if (pathname.endsWith('/stats')) {
            return [200, { pending: this.pendingArticles().length, selected: 0, backup: 0, discarded: 0 }];
        }
        if (pathname.endsWith('/clusters')) return [200, this.clusterPage(url.searchParams)];
        if (pathname.endsWith('/review')) {
            const decision = url.searchParams.get('decision');
            const reportType = url.searchParams.get('report_type') || 'zongbao';
            // created_on：汇总审阅「入库日期」筛选按入库日期过滤；假条目用 created_date 模拟
            const createdOn = url.searchParams.get('created_on');
            const items = this.reviewItems.filter(
                (item) => (item.status || 'selected') === decision
                    && (item.report_type || 'zongbao') === reportType
                    && (!createdOn || item.created_date === createdOn)
            );
            return [200, { items }];
        }
        if (pathname.endsWith('/order')) {
            // 与后端口径一致：按提交顺序重写名次。这里把被排序的条目
            // 在 reviewItems 中占据的槽位按提交顺序重新填回
            this.reorderReviewItems(body.selected_order || []);
            this.reorderReviewItems(body.backup_order || []);
            return [200, { success: true }];
        }
        if (pathname.endsWith('/candidates')) {
            if (url.searchParams.get('cluster') === 'true') return [200, this.clusterPage(url.searchParams)];
            const items = this.pendingArticles().map((article) => this.serializeItem(article));
            return [200, { items, total: items.length, limit: 200, offset: 0 }];
        }
        if (pathname.endsWith('/edit')) {
            // 候选（articles）与审阅条目（reviewItems）都可能被编辑：
            // 审阅页改状态前会先 /edit 保存摘要与来源
            const edits = Object.entries(body.edits || {});
            for (const [id] of edits) {
                const record = this.reviewRecord(id);
                if (!record || (body.versions || {})[id] !== record.version) {
                    return [409, { detail: 'Review version is stale' }];
                }
            }
            const versions = {};
            for (const [id, edit] of edits) {
                const article = this.reviewRecord(id);
                article.manual_summary = edit.summary;
                article.manual_source = edit.llm_source;
                article.version += 1;
                versions[id] = article.version;
            }
            return [200, { updated: edits.length, versions }];
        }
        if (pathname.endsWith('/decide')) {
            const groups = {
                selected: body.selected_ids || [],
                backup: body.backup_ids || [],
                discarded: body.discarded_ids || [],
                pending: body.pending_ids || [],
            };
            for (const ids of Object.values(groups)) {
                for (const id of ids) {
                    // 放弃页条目不在候选池里（reviewRecord 无记录），跳过版本校验、
                    // 以请求携带的版本号为准
                    const record = this.reviewRecord(id);
                    if (record && (body.versions || {})[id] !== record.version) {
                        return [409, { detail: 'Review version is stale' }];
                    }
                }
            }
            const versions = {};
            for (const [decision, ids] of Object.entries(groups)) {
                for (const id of ids) {
                    const record = this.reviewRecord(id);
                    if (!record) {
                        versions[id] = Number((body.versions || {})[id] || 1) + 1;
                        continue;
                    }
                    record.decision = decision;
                    if (this.reviewItems.includes(record)) {
                        record.status = decision;
                        if ((decision === 'selected' || decision === 'backup') && body.report_type) {
                            record.report_type = body.report_type;
                        }
                        // 与后端口径一致：进入采纳/备选的条目排到桶末尾
                        // （管理员端 rank = 最大值 + 1，值班端 rank 置空 NULLS LAST）
                        if (decision === 'selected' || decision === 'backup') {
                            this.reviewItems.splice(this.reviewItems.indexOf(record), 1);
                            this.reviewItems.push(record);
                        }
                    }
                    record.version += 1;
                    versions[id] = record.version;
                }
            }
            return [200, { versions }];
        }
        if (pathname.endsWith('/duplicate-check')) {
            // 与后端 check_duplicates 同构：只统计当前报别/采纳桶的条目，
            // 组内条目按当前审阅列表过滤（弹窗 reconcile 也会再过滤一遍）
            const reportType = body.report_type || 'zongbao';
            const decision = body.decision || 'selected';
            const scopeItems = this.reviewItems.filter(
                (item) => (item.status || 'selected') === decision
                    && (item.report_type || 'zongbao') === reportType
            );
            const scopeIds = new Set(scopeItems.map((item) => item.article_id));
            const groups = this.duplicateGroups
                .map((ids) => ids.filter((id) => scopeIds.has(id)))
                .filter((ids) => ids.length >= 2)
                .map((ids, index) => ({
                    group_id: `duplicate-${index + 1}`,
                    items: ids.map((id) => this.duplicateReviewResponseItem(id)),
                }));
            return [200, {
                checked_count: scopeItems.length,
                checked_article_ids: scopeItems.map((item) => item.article_id),
                current_count: scopeItems.length,
                added_count: 0,
                removed_count: 0,
                model: 'fake-duplicate-model',
                report_type: reportType,
                decision,
                groups,
            }];
        }
        if (pathname.endsWith('/bulk-discard')) {
            // 夹具数据都是京内正面，其余桶一律空；apply 按放弃时的最新版本返回明细供撤销
            const targets = (body.region === 'internal' && body.sentiment === 'positive')
                ? this.pendingArticles()
                : [];
            if (body.dry_run) {
                return [200, { matched: targets.length, updated: 0, skipped_finalized: 0, discarded: [] }];
            }
            const discarded = targets.map((article) => {
                article.decision = 'discarded';
                article.version += 1;
                return { article_id: article.article_id, version: article.version };
            });
            return [200, {
                matched: discarded.length,
                updated: discarded.length,
                skipped_finalized: 0,
                discarded,
            }];
        }
        if (pathname.endsWith('/cleanup-candidates')) {
            // 全量筛选页清理旧新闻：多分类一次请求；夹具数据都是京内正面
            // pending，其余桶一律空；apply 按放弃时的最新版本返回明细供撤销
            const bucketResults = [];
            const discarded = [];
            let matchedTotal = 0;
            for (const bucket of (body.buckets || [])) {
                const targets = (bucket.region === 'internal' && bucket.sentiment === 'positive')
                    ? this.pendingArticles()
                    : [];
                matchedTotal += targets.length;
                if (body.dry_run) {
                    bucketResults.push({
                        region: bucket.region,
                        sentiment: bucket.sentiment,
                        matched: targets.length,
                        updated: 0,
                    });
                    continue;
                }
                const bucketDiscarded = targets.map((article) => {
                    article.decision = 'discarded';
                    article.version += 1;
                    return { article_id: article.article_id, version: article.version };
                });
                discarded.push(...bucketDiscarded);
                bucketResults.push({
                    region: bucket.region,
                    sentiment: bucket.sentiment,
                    matched: targets.length,
                    updated: bucketDiscarded.length,
                });
            }
            if (body.dry_run) {
                return [200, { buckets: bucketResults, matched: matchedTotal, updated: 0, discarded: [] }];
            }
            return [200, {
                buckets: bucketResults,
                matched: matchedTotal,
                updated: discarded.length,
                discarded,
            }];
        }
        if (pathname.endsWith('/cleanup-review-buckets')) {
            // 汇总审阅页清理旧新闻：多桶一次请求，
            // apply 逐桶按清理时的最新版本返回明细供撤销
            const bucketResults = [];
            let matchedTotal = 0;
            let updatedTotal = 0;
            for (const bucket of (body.buckets || [])) {
                const targets = this.reviewItems.filter((item) => (
                    item.status !== 'discarded'
                    && (item.report_type || 'zongbao') === bucket.report_type
                    && item.status === bucket.status
                ));
                matchedTotal += targets.length;
                if (body.dry_run) {
                    bucketResults.push({
                        report_type: bucket.report_type,
                        status: bucket.status,
                        matched: targets.length,
                        updated: 0,
                        discarded: [],
                    });
                    continue;
                }
                const bucketDiscarded = targets.map((item) => {
                    item.status = 'discarded';
                    item.version += 1;
                    return { article_id: item.article_id, version: item.version };
                });
                updatedTotal += bucketDiscarded.length;
                bucketResults.push({
                    report_type: bucket.report_type,
                    status: bucket.status,
                    matched: targets.length,
                    updated: bucketDiscarded.length,
                    discarded: bucketDiscarded,
                });
            }
            return [200, { buckets: bucketResults, matched: matchedTotal, updated: updatedTotal }];
        }
        return [200, {}];
    }

    async fetch(input, options = {}) {
        const url = new URL(String(input), 'http://localhost/');
        const kind = this.classify(url);
        const body = options.body ? JSON.parse(options.body) : null;
        const entry = {
            kind,
            path: url.pathname,
            search: Object.fromEntries(url.searchParams.entries()),
            body,
            status: null,
            done: false,
        };
        this.log.push(entry);
        this.inflight += 1;
        const willFail = (this.failNext[kind] || 0) > 0;
        if (willFail) this.failNext[kind] -= 1;
        const failStatus = this.failNextStatus[kind] || 500;
        // 列表在请求发出时取快照，模拟「先发出的请求带旧数据、后返回」；
        // 放弃列表同样处理——被扣住时若放行才生成响应，数据已变，新旧响应无差别
        const snapshot = kind === 'list' || kind === 'discard-list'
            ? this.respond(url, body)
            : null;
        try {
            if ((this.holds[kind] || 0) > 0) {
                this.holds[kind] -= 1;
                await new Promise((release) => this.held.push({ kind, release }));
            } else {
                await nextTick();
            }
            const [status, payload] = willFail
                ? [failStatus, { detail: 'injected failure' }]
                : (snapshot || this.respond(url, body));
            entry.status = status;
            return new Response(JSON.stringify(payload), {
                status,
                headers: { 'Content-Type': 'application/json' },
            });
        } finally {
            entry.done = true;
            this.inflight -= 1;
        }
    }

    // 扣住接下来 count 个指定类型的请求，直到 release(kind)
    hold(kind, count = 1) {
        this.holds[kind] = (this.holds[kind] || 0) + count;
    }

    // 让接下来 count 个指定类型的请求失败（默认 500，可指定如 409）
    fail(kind, count = 1, status = 500) {
        this.failNext[kind] = (this.failNext[kind] || 0) + count;
        this.failNextStatus[kind] = status;
    }

    heldCount(kind) {
        return this.held.filter((entry) => entry.kind === kind).length;
    }

    release(kind) {
        const releasing = this.held.filter((entry) => entry.kind === kind);
        this.held = this.held.filter((entry) => entry.kind !== kind);
        releasing.forEach((entry) => entry.release());
    }

    requests(kind) {
        return this.log.filter((entry) => entry.kind === kind);
    }
}

async function bootPage(mode, serverOptions = {}) {
    const htmlFile = PAGE_HTML[mode];
    if (!htmlFile) throw new Error(`缺少 ${mode} 页面 HTML（应由 pytest 包装层提供）`);
    const server = new FakeWorkspaceServer(serverOptions);
    const scriptErrors = [];
    const virtualConsole = new VirtualConsole();
    virtualConsole.on('jsdomError', (error) => scriptErrors.push(error.message));
    const dom = new JSDOM(inlineScripts(fs.readFileSync(htmlFile, 'utf8')), {
        url: mode === 'duty' ? 'http://localhost/duty' : 'http://localhost/manual_filter',
        runScripts: 'dangerously',
        pretendToBeVisual: true,
        virtualConsole,
        beforeParse(window) {
            window.fetch = (input, options) => server.fetch(input, options);
            window.Response = Response;
            window.Request = Request;
            window.Headers = Headers;
            window.scrollTo = () => {};
            // 「包含题头」的偏好存在 localStorage，启动前种入以验证「记住上次选择」
            if (serverOptions.previewHeaderEnabled === false) {
                window.localStorage.setItem('manual_filter_preview_header', 'false');
            }
            window.HTMLElement.prototype.scrollIntoView = () => {};
            window.matchMedia = () => ({
                matches: false,
                addListener() {},
                removeListener() {},
                addEventListener() {},
                removeEventListener() {},
            });
        },
    });
    const window = dom.window;
    const page = {
        window,
        document: window.document,
        server,
        cardIds() {
            return [...window.document.querySelectorAll('#filter-list .article-card')]
                .map((card) => card.dataset.id);
        },
        toastText() {
            return window.document.getElementById('toast').textContent;
        },
        listHtml() {
            return window.document.getElementById('filter-list').innerHTML;
        },
        card(id) {
            return window.document.querySelector(`#filter-list .article-card[data-id="${id}"]`);
        },
        setEditValue(id, selector, value) {
            const box = page.card(id).querySelector(selector);
            box.value = value;
            return box;
        },
        fireChange(element) {
            element.dispatchEvent(new window.Event('change', { bubbles: true }));
        },
        chooseRadio(radio) {
            radio.checked = true;
            radio.dispatchEvent(new window.Event('change', { bubbles: true }));
        },
        close() {
            window.close();
        },
    };
    const expectedCards = Math.min(serverOptions.articleCount || 0, 10) > 0;
    const booted = await waitFor(
        () => (!expectedCards || page.cardIds().length > 0) && server.inflight === 0
    );
    if (!booted || scriptErrors.length) {
        throw new Error(`页面启动失败：${scriptErrors.join(' | ') || page.listHtml().slice(0, 200)}`);
    }
    // 启动期请求不计入各场景的断言
    server.log.length = 0;
    return page;
}

module.exports = { bootPage, waitFor, unhandledRejections };
