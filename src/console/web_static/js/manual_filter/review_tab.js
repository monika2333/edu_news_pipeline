// Manual Filter JS - Review Tab

// --- Review Tab View ---

function buildReviewSearchText(item) {
    return [
        item.title,
        item.summary,
        item.llm_summary,
        item.llm_source_display,
        item.llm_source_raw,
        item.source
    ]
        .map(value => String(value || '').trim())
        .filter(Boolean)
        .join(' ')
        .toLowerCase();
}

function escapeReviewAttr(value) {
    return String(value || '')
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

function countReviewSummaryChars(value) {
    const plainText = String(value || '')
        .replace(/\s+/g, '');
    return Array.from(plainText).length;
}

function formatReviewSummaryCount(value) {
    return Number(value || 0).toLocaleString('zh-CN');
}

function getReviewGroupStateKey(groupKey) {
    const reportType = state.reviewReportType || 'zongbao';
    const view = state.reviewView === 'backup' ? 'backup' : 'selected';
    return `${reportType}:${view}:${groupKey}`;
}

function isReviewGroupCollapsed(groupKey) {
    return Boolean(state.reviewCollapsedGroups[getReviewGroupStateKey(groupKey)]);
}

function setReviewGroupCollapsed(groupKey, collapsed) {
    const stateKey = getReviewGroupStateKey(groupKey);
    if (collapsed) {
        state.reviewCollapsedGroups[stateKey] = true;
    } else {
        delete state.reviewCollapsedGroups[stateKey];
    }
}

function updateReviewSummaryCount(box) {
    const wrap = box.closest('.review-summary-wrap');
    if (!wrap) return;
    const countEl = wrap.querySelector('.review-summary-count');
    if (!countEl) return;
    countEl.textContent = `${formatReviewSummaryCount(countReviewSummaryChars(box.value))}字`;
}

function resizeReviewSummaryBox(box) {
    const style = window.getComputedStyle(box);
    const bottomPadding = parseFloat(style.paddingBottom) || 0;
    const baseBottomPadding = 12;
    const reservedPadding = Math.max(0, bottomPadding - baseBottomPadding);
    box.style.height = 'auto';
    box.style.height = `${box.scrollHeight - reservedPadding}px`;
}

function resizeReviewSummaryBoxes() {
    if (!elements.reviewList) return;
    const summaries = elements.reviewList.querySelectorAll('.summary-box');
    summaries.forEach(box => resizeReviewSummaryBox(box));
}

function refreshReviewSummaryBox(box) {
    updateReviewSummaryCount(box);
    resizeReviewSummaryBox(box);
}

function filterReviewItems(term) {
    if (!elements.reviewList) return;
    const terms = term.split(/\s+/).filter(Boolean);
    const cards = elements.reviewList.querySelectorAll('.article-card');
    cards.forEach(card => {
        if (!terms.length) {
            card.style.display = '';
            return;
        }
        const titleEl = card.querySelector('.article-title');
        const summaryEl = card.querySelector('.summary-box');
        const title = titleEl ? titleEl.textContent.toLowerCase() : '';
        const summary = summaryEl ? summaryEl.value.toLowerCase() : '';
        const searchText = [
            card.dataset.searchText || '',
            title,
            summary
        ].join(' ').toLowerCase();

        if (terms.every(t => searchText.includes(t))) {
            card.style.display = '';
        } else {
            card.style.display = 'none';
        }
    });
    updateReviewSelectAllState();
}

function syncReviewSearchClearButton() {
    if (!elements.reviewSearchClear || !elements.reviewSearchInput) return;
    elements.reviewSearchClear.hidden = !elements.reviewSearchInput.value;
}

function applyReviewSearchFilter() {
    if (!elements.reviewSearchInput) return;
    const term = elements.reviewSearchInput.value.trim().toLowerCase();
    filterReviewItems(term);
    syncReviewSearchClearButton();
}

function renderReviewView() {
    const currentView = state.reviewView === 'backup' ? 'backup' : 'selected';
    const items = state.reviewData[currentView] || [];
    const content = isSortMode ? renderSortableReviewItems(items) : renderGroupedReviewItems(items);

    elements.reviewList.innerHTML = `
        <div class="review-grid single-view" data-view="${currentView}">
            <div class="review-items" id="review-items">
                ${content}
            </div>
        </div>
    `;
    applyReviewViewMode();
    bindReviewSelectionControls();
    applySortModeState();
    applyReviewSearchFilter();
    bindReviewGroupToggles();
    if (typeof syncReviewDayFilterHint === 'function') {
        syncReviewDayFilterHint();
    }
}

function renderGroupedReviewItems(items) {
    if (!items || !items.length) {
        return state.reviewCreatedOn
            ? '<div class="empty">这一天入库的新闻里没有条目</div>'
            : '<div class="empty">当前列表为空</div>';
    }
    const buckets = {};
    items.forEach(item => {
        const key = resolveGroupKey(item);
        if (!buckets[key]) buckets[key] = [];
        buckets[key].push(item);
    });

    const renderCards = (list) => list.map(renderReviewCard).join('');
    let html = '';
    GROUP_ORDER.forEach(group => {
        const groupItems = buckets[group.key] || [];
        if (!groupItems.length) {
            return;
        }
        if (state.showGroups) {
            const collapsedClass = isReviewGroupCollapsed(group.key) ? ' collapsed' : '';
            html += `
                <div class="review-group${collapsedClass}" data-group="${group.key}">
                    <div class="review-group-header" title="点击展开/收起">
                        <span class="toggle-icon">▼</span>
                         ${group.label} (${groupItems.length})
                    </div>
                    <div class="review-group-body">
                        ${renderCards(groupItems)}
                    </div>
                </div>
            `;
        } else {
            html += renderCards(groupItems);
        }
    });
    return html;
}

function getGroupLabel(key) {
    const found = GROUP_ORDER.find(g => g.key === key);
    return found ? found.label : (key || '未分组');
}

function bindReviewGroupToggles() {
    if (!elements.reviewList) return;
    const headers = elements.reviewList.querySelectorAll('.review-group-header');
    headers.forEach(header => {
        header.addEventListener('click', () => {
            const group = header.closest('.review-group');
            if (group) {
                const isCollapsed = group.classList.toggle('collapsed');
                setReviewGroupCollapsed(group.dataset.group, isCollapsed);
                updateReviewSelectAllState();
            }
        });
    });
}

function renderSortableReviewItems(items) {
    if (!items || !items.length) {
        return state.reviewCreatedOn
            ? '<div class="empty">这一天入库的新闻里没有条目</div>'
            : '<div class="empty">当前列表为空</div>';
    }
    const buckets = {};
    items.forEach(item => {
        const key = resolveGroupKey(item);
        if (!buckets[key]) buckets[key] = [];
        buckets[key].push(item);
    });

    let html = '';
    GROUP_ORDER.forEach(group => {
        const groupItems = buckets[group.key] || [];
        html += `
            <div class="review-group sort-group${isReviewGroupCollapsed(group.key) ? ' collapsed' : ''}" data-group="${group.key}">
                <div class="review-group-header" title="点击展开/收起">
                    <span class="toggle-icon">▼</span>
                     ${group.label} (${groupItems.length})
                </div>
                <div class="review-group-body sort-group-body${groupItems.length ? '' : ' is-empty'}">
                    ${groupItems.map(item => {
            const currentStatus = item.manual_status || item.status || state.reviewView || 'selected';
            const title = item.title || '(No Title)';
            const link = item.url ? `<a href="${item.url}" target="_blank" rel="noopener noreferrer">${title}</a>` : title;
            const searchText = escapeReviewAttr(buildReviewSearchText(item));
            return `
                            <div class="article-card sort-card" data-id="${item.article_id || ''}" data-status="${currentStatus}" data-version="${item.version || 0}" data-search-text="${searchText}">
                                <div class="card-header sort-header">
                                    <span class="drag-handle" title="拖动排序">&#8942;</span>
                                    <h4 class="article-title">${link}</h4>
                                </div>
                            </div>
                        `;
        }).join('')}
                </div>
            </div>
        `;
    });
    return html || '<div class="empty">当前列表为空</div>';
}

function renderReviewCard(item) {
    const currentStatus = item.manual_status || item.status || state.reviewView || 'selected';
    const currentReportType = item.report_type || state.reviewReportType || 'zongbao';
    const placeholder = item.llm_source_raw ? `(LLM: ${item.llm_source_raw})` : '留空则回退抓取来源';
    const sourceText = item.source || item.llm_source_display || '-';
    const bonusText = (item.bonus_keywords && item.bonus_keywords.length) ? item.bonus_keywords.join(', ') : '';
    // 浅红高亮只用于京内（与筛选页 renderArticleCard 同口径）：京外与未归类命中加分词保持白底。
    const bonusClass = bonusText && item.is_beijing_related ? ' has-bonus' : '';
    const searchText = escapeReviewAttr(buildReviewSearchText(item));
    const summaryCount = countReviewSummaryChars(item.summary);
    const selectValue =
        currentStatus === 'selected' || currentStatus === 'backup'
            ? `${currentReportType}:${currentStatus}`
            : currentStatus;
    return `
        <div class="article-card${bonusClass}" data-id="${item.article_id || ''}" data-status="${currentStatus}" data-version="${item.version || 0}" data-report-type="${currentReportType}" data-search-text="${searchText}">
            <div class="card-header">
                <label class="review-select-wrap" title="选择">
                    <input type="checkbox" class="review-select">
                </label>
                <span class="drag-handle" title="拖动排序">&#8942;</span>
                <h4 class="article-title">
                    ${item.title || '(No Title)'}
                    <button type="button" class="content-drawer-trigger"
                        data-article-id="${escapeReviewAttr(item.article_id || '')}"
                        data-bonus-keywords="${escapeReviewAttr((item.bonus_keywords || []).join('\n'))}"
                        title="查看原文">原文</button>
                    <button type="button" class="copy-article-btn"
                        data-source="${escapeReviewAttr(item.source || '')}"
                        title="复制标题、摘要和来源">复制</button>
                    ${renderSubmissionDuplicateBadge(item)}
                </h4>
                <div class="review-card-actions">
                    <button type="button" class="review-discard-btn" data-id="${item.article_id || ''}" title="放弃新闻" aria-label="放弃新闻">🗑️</button>
                    <select class="status-select" data-id="${item.article_id || ''}">
                        <option value="zongbao:selected" ${selectValue === 'zongbao:selected' ? 'selected' : ''}>综报采纳</option>
                        <option value="zongbao:backup" ${selectValue === 'zongbao:backup' ? 'selected' : ''}>综报备选</option>
                        <option value="wanbao:selected" ${selectValue === 'wanbao:selected' ? 'selected' : ''}>晚报采纳</option>
                        <option value="wanbao:backup" ${selectValue === 'wanbao:backup' ? 'selected' : ''}>晚报备选</option>
                        <option value="discarded" ${selectValue === 'discarded' ? 'selected' : ''}>放弃</option>
                        <option value="pending" ${selectValue === 'pending' ? 'selected' : ''}>待处理</option>
                    </select>
                </div>
            </div>
            <div class="meta-row">
                <div class="meta-item meta-item-source" data-source-fill="${escapeReviewAttr(sourceText === '-' ? '' : sourceText)}" title="双击填入人工来源">来源: ${sourceText}</div>
                ${renderScoreFeedbackControl(item)}
                ${bonusText ? `<div class="meta-item">加分词: ${bonusText}</div>` : ''}
            </div>
            <div class="review-summary-wrap">
                <textarea class="summary-box" data-id="${item.article_id || ''}">${item.summary || ''}</textarea>
                <span class="review-summary-count" title="摘要非空白字符数">${formatReviewSummaryCount(summaryCount)}字</span>
            </div>
            <input class="source-box" data-id="${item.article_id || ''}" value="${item.llm_source_display || ''}" placeholder="${placeholder}">
        </div>
    `;
}

function bindReviewSelectionControls() {
    const checkboxes = elements.reviewList.querySelectorAll('.review-select');
    checkboxes.forEach(cb => {
        cb.addEventListener('change', updateReviewSelectAllState);
    });

    const statusSelects = elements.reviewList.querySelectorAll('.status-select');
    statusSelects.forEach(sel => {
        sel.addEventListener('change', handleReviewStatusChange);
    });

    const discardButtons = elements.reviewList.querySelectorAll('.review-discard-btn');
    discardButtons.forEach(btn => {
        btn.addEventListener('click', handleReviewDiscardClick);
    });

    const summaries = elements.reviewList.querySelectorAll('.summary-box');
    summaries.forEach(box => {
        resizeReviewSummaryBox(box);
        box.addEventListener('input', () => refreshReviewSummaryBox(box));
        box.addEventListener('change', event => {
            pendingReviewEditPromise = pendingReviewEditPromise
                .then(() => handleSummaryUpdate(event));
        });
    });
    const sources = elements.reviewList.querySelectorAll('.source-box');
    sources.forEach(input => {
        input.addEventListener('change', event => {
            pendingReviewEditPromise = pendingReviewEditPromise
                .then(() => handleSourceUpdate(event));
        });
    });
    updateReviewSelectAllState();
}

function updateReviewSelectAllState() {
    const selectAll = elements.reviewSelectAll;
    if (!selectAll) return;
    const checkboxes = getVisibleReviewCheckboxes();
    const total = checkboxes.length;
    const checkedCount = Array.from(checkboxes).filter(cb => cb.checked).length;
    selectAll.indeterminate = checkedCount > 0 && checkedCount < total;
    selectAll.checked = total > 0 && checkedCount === total;
}

function toggleReviewSelectAll(checked) {
    const checkboxes = getVisibleReviewCheckboxes();
    checkboxes.forEach(cb => {
        cb.checked = checked;
    });
    updateReviewSelectAllState();
}

function getVisibleReviewCheckboxes() {
    const scope = getActiveReviewContainer();
    const checkboxes = scope.querySelectorAll('.review-select');
    return Array.from(checkboxes).filter(cb => {
        const card = cb.closest('.article-card');
        if (!card) return false;
        return card.getClientRects().length > 0;
    });
}

function applyReviewViewMode() {
    if (elements.reviewRailButtons && elements.reviewRailButtons.length) {
        elements.reviewRailButtons.forEach(btn => {
            btn.classList.toggle(
                'active',
                btn.dataset.reportType === state.reviewReportType && btn.dataset.view === state.reviewView
            );
        });
    }
    document.querySelectorAll('.duty-finalization-action').forEach(button => {
        button.style.display = state.reviewView === 'selected' ? '' : 'none';
    });
    updateReviewRailCounts();
    initReviewSortable();
}

function getActiveReviewContainer() {
    const container = document.getElementById('review-items');
    return container || elements.reviewList;
}
