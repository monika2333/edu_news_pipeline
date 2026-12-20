// Manual Filter JS - Utils

function formatScore(value) {
    if (value === null || value === undefined || value === '') return '-';
    const score = Number(value);
    return Number.isFinite(score) ? String(Math.round(score)) : '-';
}

// 控制台共用的本地时间格式化（内容抽屉、检索抽屉归因共用）。
// 后端返回带 Z 的 UTC 时间，必须经 new Date 按本地时区取值；
// 直接截字符串等于把 UTC 当本地时间显示，凌晨入库的文章日期会差一天。
function formatLocalDateTime(iso) {
    if (!iso) return '-';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return String(iso);
    const pad = value => String(value).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
        + `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

// 空格分隔的多词检索：按 Unicode 空白切分、大小写不敏感去重（保留首次写法与顺序）。
// 与后端 search_terms.normalize_search_terms 的切词/去重语义一致；10 词上限只在后端校验。
// 纯函数，被 admin.js 与两套原文抽屉共用，不依赖 state/elements。
function splitSearchTerms(value) {
    const terms = [];
    const seen = new Set();
    String(value ?? '').split(/\s+/).forEach(raw => {
        const term = raw.trim();
        if (!term) return;
        const key = term.toLowerCase();
        if (seen.has(key)) return;
        seen.add(key);
        terms.push(term);
    });
    return terms;
}

function getManualReviewVersion(articleId) {
    const card = Array.from(document.querySelectorAll('.article-card[data-id]'))
        .find(candidate => candidate.dataset.id === articleId);
    const domVersion = Number(card?.dataset.version);
    if (Number.isInteger(domVersion) && domVersion > 0) return domVersion;
    const reviewItems = [
        ...(state.reviewData?.selected || []),
        ...(state.reviewData?.backup || [])
    ];
    const item = reviewItems.find(candidate => candidate?.article_id === articleId);
    const stateVersion = Number(item?.version);
    return Number.isInteger(stateVersion) && stateVersion > 0 ? stateVersion : null;
}

function collectManualReviewVersions(articleIds) {
    const versions = {};
    (articleIds || []).forEach(articleId => {
        const version = getManualReviewVersion(articleId);
        if (version !== null) versions[articleId] = version;
    });
    return versions;
}

function applyManualReviewVersions(versions) {
    Object.entries(versions || {}).forEach(([articleId, rawVersion]) => {
        const version = Number(rawVersion);
        if (!Number.isInteger(version) || version <= 0) return;
        document.querySelectorAll('.article-card[data-id]').forEach(card => {
            if (card.dataset.id === articleId) card.dataset.version = String(version);
        });
        ['selected', 'backup'].forEach(status => {
            const item = (state.reviewData?.[status] || [])
                .find(candidate => candidate?.article_id === articleId);
            if (item) item.version = version;
        });
    });
}

async function requireManualMutationSuccess(response, fallbackMessage) {
    const payload = await response.json().catch(() => ({}));
    if (response.status === 409) {
        throw new Error('该记录已被其他操作更新，请刷新后重试');
    }
    if (!response.ok) {
        throw new Error(formatApiError(payload, fallbackMessage));
    }
    applyManualReviewVersions(payload.versions);
    return payload;
}

// 报送重复标记（已报送/疑似已报送）的徽章 markup，筛选页与审阅页卡片共用。
function renderSubmissionDuplicateBadge(item) {
    const safe = item || {};
    const duplicate = safe.submission_duplicate;
    const duplicateState = duplicate?.has_confirmed ? 'confirmed'
        : duplicate?.has_suspected ? 'suspected'
            : '';
    if (!duplicateState) return '';
    const duplicateLabel = duplicateState === 'confirmed' ? '已报送' : '疑似已报送';
    const duplicateTitle = (duplicate?.matches || []).map(match => {
        const reportLabel = {
            zongbao: '综报',
            wanbao: '晚报',
            feedback: '反馈'
        }[match.report_type] || match.report_type || '存档';
        const score = Number(match.similarity);
        const scoreText = Number.isFinite(score) ? `（相似度 ${score.toFixed(2)}）` : '';
        const extraCount = Number(match.extra_count) || 0;
        const extraText = extraCount > 0 ? `，另有 ${extraCount} 条记录` : '';
        return `${match.report_date || ''} ${reportLabel}：${match.title || ''}${scoreText}${extraText}`;
    }).join('\n');
    return `
        <span class="submission-duplicate-wrap">
            <button type="button" class="submission-duplicate-badge ${duplicateState}"
                data-article-id="${safeHtml(safe.article_id || '')}"
                data-duplicate-state="${duplicateState}"
                title="${safeHtml(duplicateTitle)}">${duplicateLabel}</button>
            ${duplicateState === 'suspected' ? `
            <button type="button" class="submission-duplicate-dismiss"
                data-article-id="${safeHtml(safe.article_id || '')}">不是重复</button>
            ` : ''}
        </span>
    `;
}

function renderArticleCard(item, { showStatus = true, collapsed = false } = {}) {
    const safe = item || {};
    const currentStatus = safe.manual_status || safe.status || 'pending';
    const sourcePlaceholder = safe.llm_source_raw ? `(LLM: ${safe.llm_source_raw})` : '留空则回退抓取来源';
    // 浅红高亮只用于京内桶（京内正面/京内负面）：京外与未归类卡片即使命中加分词也保持白底。
    const bonusClass = safe.bonus_keywords && safe.bonus_keywords.length && safe.is_beijing_related ? ' has-bonus' : '';
    const duplicateBadge = renderSubmissionDuplicateBadge(safe);
    // 地域与情感合并成一个分类标签（京内正面/京内负面/京外正面/京外负面），
    // 不再分别展示 sentiment 原文和「京内: 是/否」两处；未归类时留中性占位。
    const category = articleCategoryBadge(safe);
    const statusGroup = showStatus ? `
        <div class="radio-group" role="radiogroup">
            <div class="radio-option">
                <input type="radio" name="status-${safe.article_id}" value="selected" id="sel-${safe.article_id}" ${currentStatus === 'selected' ? 'checked' : ''}>
                <label for="sel-${safe.article_id}" class="radio-label">采纳</label>
            </div>
            <div class="radio-option">
                <input type="radio" name="status-${safe.article_id}" value="backup" id="bak-${safe.article_id}" ${currentStatus === 'backup' ? 'checked' : ''}>
                <label for="bak-${safe.article_id}" class="radio-label">备选</label>
            </div>
            <div class="radio-option">
                <input type="radio" name="status-${safe.article_id}" value="discarded" id="dis-${safe.article_id}" ${currentStatus === 'discarded' ? 'checked' : ''}>
                <label for="dis-${safe.article_id}" class="radio-label">放弃</label>
            </div>
        </div>
    ` : '';

    return `
        <div class="article-card${bonusClass}${collapsed ? ' collapsed' : ''}" data-id="${safe.article_id || ''}" data-status="${currentStatus}" data-version="${safe.version || 0}" ${collapsed ? 'style="display:none;"' : ''}>
            <div class="card-header">
                <h3 class="article-title">
                    ${safeHtml(safe.title || '(No Title)')}
                    <button type="button" class="content-drawer-trigger"
                        data-article-id="${escapeAttr(safe.article_id || '')}"
                        data-bonus-keywords="${escapeAttr((safe.bonus_keywords || []).join('\n'))}"
                        title="查看原文">原文</button>
                    <button type="button" class="copy-article-btn"
                        data-source="${escapeAttr(safe.source || '')}"
                        title="复制标题、摘要和来源">复制</button>
                    ${duplicateBadge}
                </h3>
                ${statusGroup}
            </div>

            <div class="meta-row">
                <div class="meta-item meta-item-source" data-source-fill="${escapeAttr(safe.source || '')}" title="双击填入人工来源">来源: ${safe.source || '-'}</div>
                ${renderScoreFeedbackControl(safe)}
                <div class="meta-item">
                    <span class="badge search-category-badge ${category ? category.sentimentClass : 'neutral'}">${category ? category.label : '-'}</span>
                </div>
    ${safe.bonus_keywords && safe.bonus_keywords.length ?
            `<div class="meta-item">加分词: ${safe.bonus_keywords.join(', ')}</div>` : ''
        }
            </div>

    <textarea class="summary-box" id="summary-${safe.article_id}">${safe.summary || ''}</textarea>
    <input class="source-box" id="source-${safe.article_id}" value="${safe.llm_source_display || ''}" placeholder="${sourcePlaceholder}">
        </div>
    `;
}

function setupTabs() {
    const syncWorkspaceTabActions = currentTab => {
        document.querySelectorAll('[data-workspace-action-tab]').forEach(action => {
            action.hidden = action.dataset.workspaceActionTab !== currentTab;
        });
    };

    syncWorkspaceTabActions(state.currentTab);
    elements.tabs.forEach(tab => {
        tab.addEventListener('click', () => {
            elements.tabs.forEach(t => t.classList.remove('active'));
            elements.contents.forEach(c => c.classList.remove('active'));

            tab.classList.add('active');
            document.getElementById(`${tab.dataset.tab}-tab`).classList.add('active');
            state.currentTab = tab.dataset.tab;
            syncWorkspaceTabActions(state.currentTab);

            // Reset tab state to defaults
            if (state.currentTab === 'filter') {
                state.filterCategory = 'internal_positive';
                state.filterPage = 1;
                if (elements.filterTabButtons) {
                    elements.filterTabButtons.forEach(btn => {
                        btn.classList.toggle('active', btn.dataset.category === 'internal_positive');
                    });
                }
            } else if (state.currentTab === 'review') {
                state.reviewView = 'selected';
            }

            reloadCurrentTab();
        });
    });
}

function reloadCurrentTab() {
    if (state.currentTab === 'filter') loadFilterData();
    else if (state.currentTab === 'review') {
        loadReviewData();
        if (IS_DUTY_WORKSPACE) loadDutyFinalizationStatus();
    }
    else if (state.currentTab === 'discard') loadDiscardData();
}

function updateReviewRailCounts() {
    if (!elements.reviewRailButtons || !elements.reviewRailButtons.length) return;
    elements.reviewRailButtons.forEach(btn => {
        const baseLabel = btn.dataset.label || btn.textContent.trim();
        btn.dataset.label = baseLabel;
        const rt = btn.dataset.reportType === 'wanbao' ? 'wanbao' : 'zongbao';
        const view = btn.dataset.view === 'backup' ? 'backup' : 'selected';
        const count = (state.reviewCounts[rt] && state.reviewCounts[rt][view]) || 0;
        // 「只看今天」时当前报别的列表只装着所选那天的子集，计数写成「当天 / 全部」
        if (state.reviewTodayOnly && rt === state.reviewReportType && state.reviewData) {
            const todayCount = (state.reviewData[view] || []).length;
            btn.textContent = `${baseLabel} (当天 ${todayCount} / ${count})`;
        } else {
            btn.textContent = `${baseLabel} (${count})`;
        }
    });
    if (typeof updateDuplicateReviewJobUI === 'function') {
        updateDuplicateReviewJobUI();
    }
}

function updateFilterCountsUI() {
    if (!elements.filterTabButtons || !elements.filterTabButtons.length) return;
    elements.filterTabButtons.forEach(btn => {
        const baseLabel = btn.dataset.label || btn.textContent.trim();
        btn.dataset.label = baseLabel;
        const key = btn.dataset.category || '';
        const count = state.filterCounts[key] || 0;
        btn.textContent = `${baseLabel} (${count})`;
    });
}

// review-tab 当前桶（报别 × 采纳/备选）。只影响 review 列表与值班收尾，不影响 filter-tab 的归入报别。
function setReviewReportType(value) {
    const normalized = value === 'wanbao' ? 'wanbao' : 'zongbao';
    if (state.reviewReportType === normalized) return;

    state.reviewReportType = normalized;
    // Update rail buttons active state based on new report type
    if (elements.reviewRailButtons && elements.reviewRailButtons.length) {
        elements.reviewRailButtons.forEach(btn => {
            btn.classList.toggle(
                'active',
                btn.dataset.reportType === normalized && btn.dataset.view === state.reviewView
            );
        });
    }
    updateReviewRailCounts();
    loadReviewData();
    if (IS_DUTY_WORKSPACE) loadDutyFinalizationStatus();
}

// filter-tab「采纳/备选归入」报别（页面右缘报别 dock）。与 review-tab 当前桶相互独立，不联动。
function setFilterAssignReportType(value) {
    const normalized = value === 'wanbao' ? 'wanbao' : 'zongbao';
    if (state.filterAssignReportType === normalized) return;

    state.filterAssignReportType = normalized;
    try {
        localStorage.setItem(ASSIGN_REPORT_TYPE_KEY, normalized);
    } catch (error) {
        // 写入失败仅影响持久化，不影响本次切换
    }
    if (elements.reportTypeTabText) {
        elements.reportTypeTabText.textContent = normalized === 'wanbao' ? '晚报' : '综报';
    }
    if (elements.reportTypeButtons && elements.reportTypeButtons.length) {
        elements.reportTypeButtons.forEach(btn => {
            const isActive = btn.dataset.type === normalized;
            btn.classList.toggle('active', isActive);
            btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
        });
    }
    loadStats();
}

// filter-tab「只看值班编辑未处理」开关（仅管理员侧渲染）。与检索关键词是叠加关系，切换时不动 filterQuery。
function setFilterDutyScope(value) {
    const normalized = value === 'unprocessed' ? 'unprocessed' : 'all';
    if (state.filterDutyScope === normalized) return;

    state.filterDutyScope = normalized;
    try {
        localStorage.setItem(FILTER_DUTY_SCOPE_KEY, normalized);
    } catch (error) {
        // 写入失败仅影响持久化，不影响本次切换
    }
    syncFilterDutyScopeButtons();
    // 过滤范围变了，停在上一个页码可能落在不存在的页上，回到第 1 页重拉列表与计数
    state.filterPage = 1;
    loadFilterData();
    loadFilterCounts();
}

function syncFilterDutyScopeButtons() {
    if (!elements.filterDutyScopeButtons || !elements.filterDutyScopeButtons.length) return;
    elements.filterDutyScopeButtons.forEach(btn => {
        const isActive = btn.dataset.dutyProcessScope === state.filterDutyScope;
        btn.classList.toggle('is-active', isActive);
        btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
    });
}

function setReviewView(view) {
    const normalized = view === 'backup' ? 'backup' : 'selected';
    if (state.reviewView === normalized && state.reviewData[normalized]?.length) {
        // Optional: if view is same and we have data, we could just render (or do nothing if already rendered?)
        // But let's allow re-render in case of sort mode toggles etc,
        // Just don't reload data.
    }
    state.reviewView = normalized;
    if (elements.reviewRailButtons && elements.reviewRailButtons.length) {
        elements.reviewRailButtons.forEach(btn => {
            btn.classList.toggle(
                'active',
                btn.dataset.reportType === state.reviewReportType && btn.dataset.view === normalized
            );
        });
    }
    updateReviewRailCounts();
    renderReviewView();
}

async function loadStats() {
    try {
        const [zbRes, wbRes] = await Promise.all([
            workspaceFetch(`${API_BASE}/stats?report_type=zongbao`),
            workspaceFetch(`${API_BASE}/stats?report_type=wanbao`)
        ]);
        const zbData = await zbRes.json();
        const wbData = await wbRes.json();
        state.reviewCounts = {
            zongbao: { selected: zbData.selected || 0, backup: zbData.backup || 0 },
            wanbao: { selected: wbData.selected || 0, backup: wbData.backup || 0 }
        };
        // pending / discarded 不分报别，两个响应里的数值一致；采纳 / 备选徽标按归入报别取值
        const currentData = state.filterAssignReportType === 'wanbao' ? wbData : zbData;
        const badgeValues = {
            pending: zbData.pending,
            discarded: zbData.discarded,
            selected: currentData.selected,
            backup: currentData.backup
        };
        Object.entries(badgeValues).forEach(([key, value]) => {
            if (elements.stats[key] && value !== undefined && value !== null) {
                elements.stats[key].textContent = value;
            }
        });
        updateReviewRailCounts();
        // 所有计数刷新都汇合到 loadStats，在这里同步一键清空按钮的空态，
        // 覆盖归档 / 批量移动 / 定稿回流等所有改动桶数量的路径
        updateClearReviewBucketsButton();
        return true;
    } catch (e) {
        showToast('加载统计信息失败', 'error');
        return false;
    }
}

function getSentimentClass(label) {
    if (!label) return 'neutral';
    label = label.toLowerCase();
    if (label === 'positive') return 'positive';
    if (label === 'negative') return 'negative';
    return 'neutral';
}

// 分类标签（京内/京外 × 正面/负面）口径的唯一实现：筛选页卡片、全库检索卡片与两套原文抽屉共用。
// 地域（geo-classify）或情感（summarize）任一判定未就绪时视为未归类，返回 null；
// 未归类的兜底展示由调用方决定（筛选页卡片留「-」占位，检索卡片与抽屉不渲染徽章）。
function articleCategoryBadge(item) {
    if (!item) return null;
    if (item.is_beijing_related === null || item.is_beijing_related === undefined) return null;
    if (!item.sentiment_label) return null;
    const region = item.is_beijing_related ? '京内' : '京外';
    const sentiment = String(item.sentiment_label).toLowerCase() === 'negative' ? '负面' : '正面';
    return {
        label: `${region}${sentiment}`,
        sentimentClass: getSentimentClass(item.sentiment_label)
    };
}

// 原文抽屉头部的「分类 + 该分类下的重要性分」徽章数据。
// 分类口径见 articleCategoryBadge；未归类时分数也不单独展示——分数只在分类语境下有意义。
// 筛选页与存档/值班页的两套抽屉脚本都从 /api/articles/content 拿数据，共用此入口。
function contentDrawerCategoryBadge(data) {
    const category = articleCategoryBadge(data);
    if (!category) return null;
    const score = data.external_importance_score;
    return {
        label: category.label,
        sentimentClass: category.sentimentClass,
        score: (score === null || score === undefined) ? null : formatScore(score)
    };
}

// Global timeout variable to clear previous timeouts
let toastTimeout;

const UNDO_ACTION_ICON = `<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
  <path d="M9 10h7a4 4 0 0 1 0 8h-1" />
  <path d="M12 7l-3 3 3 3" />
</svg>`;

const TOAST_CLOSE_ICON = `<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
  <path d="M18 6 6 18" />
  <path d="m6 6 12 12" />
</svg>`;

function buildUndoToastAction(callback, title = '撤销操作') {
    return {
        icon: UNDO_ACTION_ICON,
        title,
        callback
    };
}

function showToastAt(toastElement, msg, type = 'success', action = null) {
    if (toastTimeout) {
        clearTimeout(toastTimeout);
        toastTimeout = null;
    }

    // Reset content first
    toastElement.innerHTML = '';
    toastElement.textContent = '';

    const span = document.createElement('span');
    span.textContent = msg;
    toastElement.appendChild(span);

    if (action && (action.text || action.icon) && action.callback) {
        const btn = document.createElement('button');
        if (action.icon) {
            btn.innerHTML = action.icon;
            btn.title = action.title || '撤销'; // Tooltip
        } else {
            btn.textContent = action.text;
        }

        btn.className = 'btn-action';
        // marginLeft removed, handled by gap in .toast flex container
        btn.style.color = 'var(--toast-action-color)'; // 主题色，暗色下自动适配
        btn.style.background = 'transparent';
        btn.style.border = 'none';
        btn.style.cursor = 'pointer';
        btn.style.padding = '4px';
        btn.style.display = 'inline-flex';
        btn.style.alignItems = 'center';

        if (action.text) {
            btn.style.textDecoration = 'underline';
            btn.style.fontSize = 'inherit';
        }

        btn.onclick = (e) => {
            e.stopPropagation();
            action.callback();
            toastElement.classList.remove('show');
        };
        toastElement.appendChild(btn);
    }

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'toast-close';
    closeBtn.title = '关闭提示';
    closeBtn.setAttribute('aria-label', '关闭提示');
    closeBtn.innerHTML = TOAST_CLOSE_ICON;
    closeBtn.onclick = (e) => {
        e.stopPropagation();
        if (toastTimeout) {
            clearTimeout(toastTimeout);
            toastTimeout = null;
        }
        toastElement.classList.remove('show');
    };
    toastElement.appendChild(closeBtn);

    toastElement.className = `toast show ${type}`;

    // Increase timeout if there is an action to give user more time
    const duration = action ? 5000 : 3000;

    toastTimeout = setTimeout(() => {
        toastElement.classList.remove('show');
    }, duration);
}

function updatePagination(tab, total, currentPage, pageSize) {
    // pageSize comes from the list response's limit field; fall back to 10.
    const size = Math.max(1, Math.floor(Number(pageSize)) || 10);
    const totalPages = Math.ceil(total / size);
    const container = document.getElementById(`${tab}-pagination`);
    if (!container) return;

    container.innerHTML = `
        <button class="btn btn-secondary" ${currentPage <= 1 ? 'disabled' : ''} onclick="changePage('${tab}', ${currentPage - 1})">上一页</button>
        <span>第 ${currentPage} 页 / 共 ${totalPages} 页</span>
        <button class="btn btn-secondary" ${currentPage >= totalPages ? 'disabled' : ''} onclick="changePage('${tab}', ${currentPage + 1})">下一页</button>
    `;
}

function setupPagination() {
    // Pagination buttons are rendered with inline changePage handlers.
}

window.changePage = function (tab, page) {
    if (tab === 'filter') state.filterPage = page;
    else if (tab === 'discard') state.discardPage = page;
    reloadCurrentTab();
};


const safeHtml = (str) => {
    if (!str) return '';
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
};

const escapeAttr = (str) => String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');

// --- DOM Helpers ---
function createEl(tag, className, textOrChildren = '', attributes = {}) {
    const el = document.createElement(tag);
    if (className) el.className = className;

    // Check if textOrChildren is a string (text/HTML) or an array/Node (children)
    if (typeof textOrChildren === 'string') {
        el.textContent = textOrChildren;
    } else if (Array.isArray(textOrChildren)) {
        textOrChildren.forEach(child => {
            if (child) el.appendChild(child);
        });
    } else if (textOrChildren instanceof Node) {
        el.appendChild(textOrChildren);
    }

    Object.entries(attributes).forEach(([key, value]) => {
        if (key === 'dataset') {
            Object.entries(value).forEach(([dKey, dVal]) => el.dataset[dKey] = dVal);
        } else if (key === 'style' && typeof value === 'object') {
            Object.assign(el.style, value);
        } else if (key === 'onclick' && typeof value === 'function') {
            el.addEventListener('click', value);
        } else {
            el.setAttribute(key, value);
        }
    });

    return el;
}

function clearEl(el) {
    if (typeof el === 'string') el = document.getElementById(el);
    if (el) el.innerHTML = '';
}

function renderSkeleton(count = 3) {
    return Array(count).fill(0).map(() => `
        <div class="skeleton-card">
            <div class="skeleton-header">
                <div class="skeleton-line title"></div>
                <div class="skeleton-line short"></div>
            </div>
            <div class="skeleton-line full"></div>
            <div class="skeleton-line full"></div>
            <div class="skeleton-line short"></div>
        </div>
    `).join('');
}
