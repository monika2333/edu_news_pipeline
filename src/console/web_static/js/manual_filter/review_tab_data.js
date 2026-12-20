// Manual Filter JS - Review Tab

// --- Review Tab Data ---

// 用 Intl 按 Asia/Shanghai 计算自然日，与后端入库日期口径一致
function reviewShanghaiToday() {
    return new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit'
    }).format(new Date());
}

function syncReviewTodayOnlyButton() {
    const btn = elements.reviewTodayOnlyBtn;
    if (!btn) return;
    btn.classList.toggle('active', Boolean(state.reviewTodayOnly));
    btn.setAttribute('aria-pressed', state.reviewTodayOnly ? 'true' : 'false');
    const dateInput = elements.reviewTodayOnlyDate;
    if (dateInput) {
        dateInput.hidden = !state.reviewTodayOnly;
        dateInput.max = reviewShanghaiToday();
        dateInput.value = state.reviewTodayOnly ? state.reviewTodayOnlyDate : '';
    }
}

// 日期框改看其他天；清空或非法时回到今天
async function handleReviewTodayOnlyDateChange() {
    if (!state.reviewTodayOnly || !elements.reviewTodayOnlyDate) return;
    const value = elements.reviewTodayOnlyDate.value;
    state.reviewTodayOnlyDate = /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : reviewShanghaiToday();
    syncReviewTodayOnlyButton();
    await loadReviewData();
}

// 「只看今天」只改变列表取数范围（服务端按入库日期过滤），不写任何数据。
// 开启时排序模式不可用：/order 按传入顺序重写 rank，只传当天子集会打乱
// 与被隐藏条目的相对顺序。
async function toggleReviewTodayOnly() {
    state.reviewTodayOnly = !state.reviewTodayOnly;
    state.reviewTodayOnlyDate = state.reviewTodayOnly ? reviewShanghaiToday() : '';
    if (state.reviewTodayOnly && typeof isSortMode !== 'undefined' && isSortMode) {
        isSortMode = false;
    }
    syncReviewTodayOnlyButton();
    await loadReviewData();
}

async function loadReviewData() {
    if (!elements.reviewList) return;
    const listEmpty = !elements.reviewList.querySelector('.article-card');
    const hasData = state.reviewData && (state.reviewData.selected.length || state.reviewData.backup.length);
    if (!hasData || listEmpty) {
        elements.reviewList.innerHTML = renderSkeleton(5);
    }
    try {
        const now = Date.now();
        const paramsSelected = new URLSearchParams({
            decision: 'selected',
            limit: '200',
            report_type: state.reviewReportType,
            _t: now
        });
        const paramsBackup = new URLSearchParams({
            decision: 'backup',
            limit: '200',
            report_type: state.reviewReportType,
            _t: now
        });
        if (state.reviewTodayOnly) {
            const day = state.reviewTodayOnlyDate || reviewShanghaiToday();
            paramsSelected.set('created_on', day);
            paramsBackup.set('created_on', day);
        }

        const [selRes, bakRes] = await Promise.all([
            workspaceFetch(`${API_BASE}/review?${paramsSelected.toString()}`),
            workspaceFetch(`${API_BASE}/review?${paramsBackup.toString()}`)
        ]);

        const selData = await selRes.json();
        const bakData = await bakRes.json();

        state.reviewData = {
            selected: selData.items || [],
            backup: bakData.items || []
        };
        updateReviewRailCounts();
        renderReviewView();
    } catch (e) {
        elements.reviewList.innerHTML = '<div class="error">加载审阅数据失败</div>';
    }
}

function getReviewDecisionLabel(rawValue) {
    if (rawValue === 'zongbao:selected') return '综报采纳';
    if (rawValue === 'zongbao:backup') return '综报备选';
    if (rawValue === 'wanbao:selected') return '晚报采纳';
    if (rawValue === 'wanbao:backup') return '晚报备选';
    if (rawValue === 'discarded') return '放弃';
    if (rawValue === 'pending') return '待处理';
    return '目标栏目';
}

function buildReviewMoveMessage(count, rawValue) {
    if (rawValue === 'discarded') {
        return `已放弃 ${count} 条新闻`;
    }
    return `已将 ${count} 条新闻移动到${getReviewDecisionLabel(rawValue)}`;
}

async function applyReviewBulkStatus() {
    if (!elements.reviewBulkStatus) return;
    const value = elements.reviewBulkStatus.value;
    if (!value) return;
    const scope = getActiveReviewContainer();
    const targets = scope.querySelectorAll('.review-select:checked');
    if (!targets.length) {
        elements.reviewBulkStatus.value = '';
        showToast('请先选择要移动的条目', 'error');
        return;
    }

    const selected_ids = [];
    const backup_ids = [];
    const discarded_ids = [];
    const pending_ids = [];

    let targetReportType = state.reviewReportType;
    if (value.includes(':')) {
        const [rt, st] = value.split(':');
        targetReportType = rt === 'wanbao' ? 'wanbao' : 'zongbao';
        targets.forEach(cb => {
            const card = cb.closest('.article-card');
            if (!card) return;
            const id = card.dataset.id;
            if (!id) return;
            if (st === 'selected') selected_ids.push(id);
            else if (st === 'backup') backup_ids.push(id);
        });
    } else if (value === 'discarded' || value === 'pending') {
        targets.forEach(cb => {
            const card = cb.closest('.article-card');
            if (!card) return;
            const id = card.dataset.id;
            if (!id) return;
            if (value === 'discarded') discarded_ids.push(id);
            else pending_ids.push(id);
        });
    }

    elements.reviewBulkStatus.value = '';
    if (!selected_ids.length && !backup_ids.length && !discarded_ids.length && !pending_ids.length) {
        return;
    }

    const movedIds = [...selected_ids, ...backup_ids, ...discarded_ids, ...pending_ids];
    const previousView = state.reviewView; // 'selected' or 'backup'
    const previousReportType = state.reviewReportType; // 'zongbao' or 'wanbao'
    const beforeOrder = captureReviewBucketOrder(previousView, previousReportType);

    try {
        isBulkUpdatingReview = true;
        const scrollY = window.scrollY;
        const response = await workspaceFetch(`${API_BASE}/decide`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                selected_ids,
                backup_ids,
                discarded_ids,
                pending_ids,
                versions: collectManualReviewVersions(movedIds),
                report_type: targetReportType
            })
        });
        const mutation = await requireManualMutationSuccess(response, '批量移动失败');
        await loadReviewData();
        window.scrollTo({ top: scrollY, behavior: 'auto' });
        loadStats();
        const totalMoved = movedIds.length;

        // Undo Action
        const undoAction = buildUndoToastAction(
            async () => {
                try {
                    // Determine which list to put them back into based on previousView
                    const undoPayload = {
                        selected_ids: [],
                        backup_ids: [],
                        discarded_ids: [],
                        pending_ids: [],
                        versions: mutation.versions || {},
                        report_type: previousReportType
                    };

                    if (previousView === 'selected') undoPayload.selected_ids = movedIds;
                    else if (previousView === 'backup') undoPayload.backup_ids = movedIds;
                    else undoPayload.pending_ids = movedIds; // Fallback

                    const undoResponse = await workspaceFetch(`${API_BASE}/decide`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(undoPayload)
                    });
                    await requireManualMutationSuccess(undoResponse, '撤销失败');
                    const positionRestored = await restoreReviewPositionsAfterUndo(
                        previousView,
                        previousReportType,
                        beforeOrder,
                        movedIds
                    );

                    showToast(
                        reviewUndoToastMessage(positionRestored),
                        positionRestored ? 'success' : 'error'
                    );
                    await loadReviewData(); // Reload to show items back
                    loadStats();
                } catch (e) {
                    showToast(e.message || '撤销失败', 'error');
                }
            }
        );

        showToast(buildReviewMoveMessage(totalMoved, value), 'success', undoAction);
    } catch (e) {
        showToast(e.message || '批量移动失败', 'error');
    } finally {
        isBulkUpdatingReview = false;
        updateReviewSelectAllState();
    }
}

function syncReviewStateOrder(status, orderedIds) {
    const lookup = {};
    [...(state.reviewData.selected || []), ...(state.reviewData.backup || [])].forEach(item => {
        if (item && item.article_id) lookup[item.article_id] = item;
    });
    const orderedItems = orderedIds.map(id => lookup[id]).filter(Boolean);
    state.reviewData[status] = orderedItems;
}

function collectReviewGroupOrders(list) {
    const groupOrders = {};
    list.querySelectorAll('.sort-group').forEach(group => {
        const key = group.dataset.group;
        if (!key) return;
        groupOrders[key] = Array.from(group.querySelectorAll('.article-card'))
            .map(card => card.dataset.id)
            .filter(Boolean);
    });
    return groupOrders;
}

function syncReviewStateGroups(groupOrders) {
    const lookup = {};
    [...(state.reviewData.selected || []), ...(state.reviewData.backup || [])].forEach(item => {
        if (item && item.article_id) lookup[item.article_id] = item;
    });
    Object.entries(groupOrders).forEach(([groupKey, articleIds]) => {
        const [region, sentiment] = groupKey.split('_');
        articleIds.forEach(articleId => {
            const item = lookup[articleId];
            if (!item) return;
            item.group_key = groupKey;
            item.region = region;
            item.sentiment_key = sentiment;
            item.is_beijing_related = region === 'internal';
            item.sentiment_label = sentiment;
        });
    });
}

async function persistReviewOrder() {
    const list = document.querySelector('#review-items');
    if (!list) return false;

    const orderedIds = Array.from(list.querySelectorAll('.article-card'))
        .map(card => card.dataset.id)
        .filter(Boolean);
    const groupOrders = collectReviewGroupOrders(list);
    syncReviewStateGroups(groupOrders);
    syncReviewStateOrder(state.reviewView, orderedIds);

    const payload = {
        selected_order: (state.reviewData.selected || []).map(item => item.article_id),
        backup_order: (state.reviewData.backup || []).map(item => item.article_id),
        group_orders: groupOrders,
        report_type: state.reviewReportType
    };

    try {
        const response = await workspaceFetch(`${API_BASE}/order`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if (!response.ok) throw new Error(`Order update failed: ${response.status}`);
        showToast('排序已保存');
        return true;
    } catch (e) {
        showToast('保存排序失败', 'error');
        await loadReviewData();
        return false;
    }
}

// --- 撤回回原位 ---
// /decide 把条目恢复到采纳/备选时，服务端会把它排到桶末尾（管理员端 rank 取
// 当前最大值 + 1，值班端 rank 置空、按 NULLS LAST 排）。所以移动前先记下该桶
// 顺序，撤回成功后按「原来排在它前面的邻居」把条目插回去，再经 /order 落库。

function captureReviewBucketOrder(status, reportType) {
    if (status !== 'selected' && status !== 'backup') return null;
    // state.reviewData 只装着当前报别的采纳/备选两桶，别的报别拿不到顺序
    if (reportType !== state.reviewReportType) return null;
    const items = (state.reviewData && state.reviewData[status]) || [];
    return items.map(item => item && item.article_id).filter(Boolean);
}

// 按移动前的顺序把 restoredIds 插回 currentIds：每条插在移动前排在它前面、
// 且现在仍在桶里的最近一条之后；前面一条都不剩就放到最前。
// 撤回期间新进桶的条目保持服务端给的位置。
function computeRestoredReviewOrder(currentIds, beforeIds, restoredIds) {
    const restoring = new Set(
        restoredIds.filter(id => currentIds.includes(id) && beforeIds.includes(id))
    );
    const result = currentIds.filter(id => !restoring.has(id));
    beforeIds.forEach((id, index) => {
        if (!restoring.has(id)) return;
        let insertAt = 0;
        for (let i = index - 1; i >= 0; i -= 1) {
            const anchor = result.indexOf(beforeIds[i]);
            if (anchor !== -1) {
                insertAt = anchor + 1;
                break;
            }
        }
        result.splice(insertAt, 0, id);
    });
    return result;
}

async function restoreReviewPositions(status, reportType, beforeIds, restoredIds) {
    if (!beforeIds || !beforeIds.length) return;
    const params = new URLSearchParams({
        decision: status,
        limit: '200',
        report_type: reportType,
        _t: Date.now()
    });
    const listResponse = await workspaceFetch(`${API_BASE}/review?${params.toString()}`);
    if (!listResponse.ok) throw new Error(`Review list failed: ${listResponse.status}`);
    const data = await listResponse.json();
    const currentIds = (data.items || []).map(item => item && item.article_id).filter(Boolean);
    const desiredIds = computeRestoredReviewOrder(currentIds, beforeIds, restoredIds);
    if (desiredIds.every((id, index) => id === currentIds[index])) return;
    const response = await workspaceFetch(`${API_BASE}/order`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            selected_order: status === 'selected' ? desiredIds : [],
            backup_order: status === 'backup' ? desiredIds : [],
            group_orders: {},
            report_type: reportType
        })
    });
    if (!response.ok) throw new Error(`Order update failed: ${response.status}`);
}

// 撤回本身已经成功，回原位失败只降级为「条目在桶末尾」，不当作撤回失败
async function restoreReviewPositionsAfterUndo(status, reportType, beforeIds, restoredIds) {
    try {
        await restoreReviewPositions(status, reportType, beforeIds, restoredIds);
        return true;
    } catch (e) {
        return false;
    }
}

function reviewUndoToastMessage(positionRestored) {
    return positionRestored ? '已撤销操作' : '已撤销操作，但未能恢复原来的位置';
}

function parseReviewDecision(rawValue, card) {
    let status = rawValue;
    let targetReportType = card.dataset.reportType || state.reviewReportType;
    if (rawValue.includes(':')) {
        const [rt, st] = rawValue.split(':');
        targetReportType = rt === 'wanbao' ? 'wanbao' : 'zongbao';
        status = st;
    }

    return { status, targetReportType };
}

function buildReviewUndoAction(id, prevStatus, prevReportType, versions, beforeOrder) {
    return buildUndoToastAction(
        async () => {
            try {
                const response = await workspaceFetch(`${API_BASE}/decide`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        selected_ids: prevStatus === 'selected' ? [id] : [],
                        backup_ids: prevStatus === 'backup' ? [id] : [],
                        discarded_ids: prevStatus === 'discarded' ? [id] : [],
                        pending_ids: prevStatus === 'pending' ? [id] : [],
                        versions,
                        report_type: prevReportType
                    })
                });
                await requireManualMutationSuccess(response, '撤销失败');
                const positionRestored = await restoreReviewPositionsAfterUndo(
                    prevStatus,
                    prevReportType,
                    beforeOrder,
                    [id]
                );
                showToast(reviewUndoToastMessage(positionRestored), positionRestored ? 'success' : 'error');
                await loadReviewData();
                loadStats();
            } catch (e) {
                showToast(e.message || '撤销失败', 'error');
            }
        }
    );
}

async function applyReviewCardDecision(card, rawValue, successMessage = '已更新状态') {
    const id = card.dataset.id;
    if (!id) return;

    const { status, targetReportType } = parseReviewDecision(rawValue, card);
    const summaryBox = card.querySelector('.summary-box');
    const summary = summaryBox ? summaryBox.value : '';
    const sourceBox = card.querySelector('.source-box');
    const llm_source = sourceBox ? sourceBox.value : '';
    const controls = card.querySelectorAll('.status-select, .review-discard-btn');
    const prevStatus = card.dataset.status || state.reviewView || 'selected';
    const prevReportType = card.dataset.reportType || state.reviewReportType;
    const beforeOrder = captureReviewBucketOrder(prevStatus, prevReportType);

    controls.forEach(control => {
        control.disabled = true;
    });
    try {
        const scrollY = window.scrollY;
        const editResponse = await workspaceFetch(`${API_BASE}/edit`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                edits: { [id]: { summary, llm_source } },
                versions: collectManualReviewVersions([id])
            })
        });
        const editMutation = await requireManualMutationSuccess(editResponse, '保存编辑失败');

        const decisionResponse = await workspaceFetch(`${API_BASE}/decide`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                selected_ids: status === 'selected' ? [id] : [],
                backup_ids: status === 'backup' ? [id] : [],
                discarded_ids: status === 'discarded' ? [id] : [],
                pending_ids: status === 'pending' ? [id] : [],
                versions: editMutation.versions || collectManualReviewVersions([id]),
                report_type: targetReportType
            })
        });
        const decisionMutation = await requireManualMutationSuccess(
            decisionResponse,
            '更新状态失败'
        );

        await loadReviewData();
        window.scrollTo({ top: scrollY, behavior: 'auto' });
        loadStats();

        showToast(
            successMessage,
            'success',
            buildReviewUndoAction(
                id,
                prevStatus,
                prevReportType,
                decisionMutation.versions || {},
                beforeOrder
            )
        );
    } catch (err) {
        showToast(err.message || '更新失败，请重试', 'error');
    } finally {
        controls.forEach(control => {
            control.disabled = false;
        });
    }
}

async function handleReviewStatusChange(e) {
    const select = e.target;
    const card = select.closest('.article-card');
    if (!card) return;
    await applyReviewCardDecision(card, select.value, buildReviewMoveMessage(1, select.value));
}

async function handleReviewDiscardClick(e) {
    const button = e.currentTarget;
    const card = button.closest('.article-card');
    if (!card) return;
    await applyReviewCardDecision(card, 'discarded', buildReviewMoveMessage(1, 'discarded'));
}

async function handleSummaryUpdate(e) {
    const box = e.target;
    const card = box.closest('.article-card');
    if (!card) return;
    const id = card.dataset.id;
    const summary = box.value;
    const sourceBox = card.querySelector('.source-box');
    const llm_source = sourceBox ? sourceBox.value : '';
    try {
        const response = await workspaceFetch(`${API_BASE}/edit`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                edits: { [id]: { summary, llm_source } },
                versions: collectManualReviewVersions([id])
            })
        });
        await requireManualMutationSuccess(response, '摘要保存失败');
        applyReviewEditsToState(id, summary, llm_source);
        showToast('摘要已保存');
    } catch (err) {
        showToast(err.message || '摘要保存失败', 'error');
    }
}

async function handleSourceUpdate(e) {
    const input = e.target;
    const card = input.closest('.article-card');
    if (!card) return;
    const id = input.dataset.id;
    const llm_source = input.value;
    const summaryBox = card.querySelector('.summary-box');
    const summary = summaryBox ? summaryBox.value : '';
    try {
        const response = await workspaceFetch(`${API_BASE}/edit`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                edits: { [id]: { summary, llm_source } },
                versions: collectManualReviewVersions([id])
            })
        });
        await requireManualMutationSuccess(response, '来源保存失败');
        applyReviewEditsToState(id, summary, llm_source);
        showToast('来源已保存');
    } catch (err) {
        showToast(err.message || '来源保存失败', 'error');
    }
}

function applyReviewEditsToState(articleId, summary, llm_source) {
    if (!articleId) return;
    const normalizedSource = (llm_source || '').trim();
    ['selected', 'backup'].forEach(status => {
        const items = state.reviewData[status] || [];
        const target = items.find(item => item && item.article_id === articleId);
        if (!target) return;
        if (summary !== undefined) {
            target.summary = summary;
            target.manual_summary = summary;
        }
        if (llm_source !== undefined) {
            target.llm_source_manual = normalizedSource;
            const raw = (target.llm_source_raw || '').trim();
            const source = (target.source || '').trim();
            target.llm_source_display = normalizedSource || raw || source;
        }
    });
}

// --- Clear Review Buckets (admin review) ---
// 一键清空是服务端集合操作：后端按 scope 清空四个桶，前端不传 article_ids / versions。
// 页面一次只加载当前桶，拿不到全量条目，因此这里只发起调用并展示服务端计数。

let isClearingReviewBuckets = false;

function getReviewBucketCounts() {
    const counts = state.reviewCounts || {};
    const zongbao = counts.zongbao || {};
    const wanbao = counts.wanbao || {};
    return {
        zongbao: {
            selected: Number(zongbao.selected) || 0,
            backup: Number(zongbao.backup) || 0
        },
        wanbao: {
            selected: Number(wanbao.selected) || 0,
            backup: Number(wanbao.backup) || 0
        }
    };
}

function getReviewBucketsTotal(counts) {
    return counts.zongbao.selected + counts.zongbao.backup
        + counts.wanbao.selected + counts.wanbao.backup;
}

function updateClearReviewBucketsButton() {
    const btn = elements.clearReviewBucketsBtn;
    if (!btn) return;
    const total = getReviewBucketsTotal(getReviewBucketCounts());
    btn.disabled = total === 0;
    btn.title = total === 0 ? '四个桶当前都为空' : '';
}

function openClearReviewBucketsModal(counts) {
    const modal = elements.clearReviewBucketsModal;
    if (!modal) return;
    const setCount = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.textContent = `${value} 条`;
    };
    setCount('clear-count-zongbao-selected', counts.zongbao.selected);
    setCount('clear-count-zongbao-backup', counts.zongbao.backup);
    setCount('clear-count-wanbao-selected', counts.wanbao.selected);
    setCount('clear-count-wanbao-backup', counts.wanbao.backup);
    if (elements.clearReviewBucketsTotal) {
        elements.clearReviewBucketsTotal.textContent =
            `合计 ${getReviewBucketsTotal(counts)} 条`;
    }
    if (elements.clearReviewBucketsConfirmBtn) {
        elements.clearReviewBucketsConfirmBtn.disabled = false;
        elements.clearReviewBucketsConfirmBtn.textContent = '确认清空';
    }
    if (elements.clearReviewBucketsCancelBtn) {
        elements.clearReviewBucketsCancelBtn.disabled = false;
    }
    modal.classList.add('active');
    modal.setAttribute('aria-hidden', 'false');
}

function closeClearReviewBucketsModal() {
    const modal = elements.clearReviewBucketsModal;
    if (!modal) return;
    modal.classList.remove('active');
    modal.setAttribute('aria-hidden', 'true');
}

async function handleClearReviewBuckets() {
    const btn = elements.clearReviewBucketsBtn;
    if (!btn || btn.disabled || isClearingReviewBuckets) return;
    btn.disabled = true;
    // 先刷新计数再打开确认框：管理员看到的数字必须是服务端当前值，
    // 与后端实际清掉的数字对不上比不显示更糟。
    const statsLoaded = await loadStats();
    if (!statsLoaded) {
        // loadStats 已弹出失败提示，这里不再叠加；恢复按钮状态后直接返回
        updateClearReviewBucketsButton();
        return;
    }
    const counts = getReviewBucketCounts();
    if (getReviewBucketsTotal(counts) === 0) {
        // 按钮保持禁用（此时状态已与空桶一致），仅作极端竞态下的兜底提示
        showToast('四个桶当前都为空', 'error');
        return;
    }
    btn.disabled = false;
    openClearReviewBucketsModal(counts);
}

async function confirmClearReviewBuckets() {
    const confirmBtn = elements.clearReviewBucketsConfirmBtn;
    if (!confirmBtn || confirmBtn.disabled || isClearingReviewBuckets) return;
    isClearingReviewBuckets = true;
    confirmBtn.disabled = true;
    confirmBtn.textContent = '正在清空…';
    if (elements.clearReviewBucketsCancelBtn) {
        elements.clearReviewBucketsCancelBtn.disabled = true;
    }
    if (elements.clearReviewBucketsBtn) {
        elements.clearReviewBucketsBtn.disabled = true;
    }
    try {
        const res = await workspaceFetch(`${API_BASE}/clear-review-buckets`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ scope: 'all' })
        });
        const result = await requireManualMutationSuccess(res, '清空失败');
        closeClearReviewBucketsModal();
        showToast(`已清空 ${Number(result.total) || 0} 条，条目已置为「放弃」`);
        await loadReviewData();
        await loadStats();
    } catch (e) {
        showToast(e.message || '清空失败', 'error');
    } finally {
        isClearingReviewBuckets = false;
        confirmBtn.disabled = false;
        confirmBtn.textContent = '确认清空';
        if (elements.clearReviewBucketsCancelBtn) {
            elements.clearReviewBucketsCancelBtn.disabled = false;
        }
        updateClearReviewBucketsButton();
    }
}

// --- Cleanup Old News (admin review) ---
// 与全量筛选页的清理旧新闻同构：按收录日期（早于所选日期，不含当天）一次请求
// 预览与清理（多桶合并在一个事务里），「旧」的判据同样是新闻入库时间
// （news_summaries.created_at 上海时区日期）。
// 区别只在圈选维度：这里是报别 × 采纳/备选四个桶，不是京内外 × 正负面。

const REVIEW_CLEANUP_BUCKETS = [
    { key: 'zongbao:selected', report_type: 'zongbao', status: 'selected', label: '综报采纳' },
    { key: 'zongbao:backup', report_type: 'zongbao', status: 'backup', label: '综报备选' },
    { key: 'wanbao:selected', report_type: 'wanbao', status: 'selected', label: '晚报采纳' },
    { key: 'wanbao:backup', report_type: 'wanbao', status: 'backup', label: '晚报备选' }
];

let reviewCleanupPreviewSeq = 0;
let isCleaningUpReview = false;

function getReviewCleanupRows() {
    if (!elements.reviewCleanupBucketList) return [];
    return Array.from(elements.reviewCleanupBucketList.querySelectorAll('.cleanup-category-row'));
}

function reviewCleanupBucket(bucketKey) {
    return REVIEW_CLEANUP_BUCKETS.find((bucket) => bucket.key === bucketKey) || null;
}

function setReviewCleanupConfirmState(enabled, label) {
    if (!elements.reviewCleanupConfirmBtn) return;
    elements.reviewCleanupConfirmBtn.disabled = !enabled;
    elements.reviewCleanupConfirmBtn.textContent = label;
}

function setReviewCleanupStats(message, isError = false) {
    if (!elements.reviewCleanupStats) return;
    elements.reviewCleanupStats.textContent = message;
    elements.reviewCleanupStats.classList.toggle('is-error', Boolean(isError));
}

function resetReviewCleanupRows() {
    getReviewCleanupRows().forEach((row) => {
        const checkbox = row.querySelector('.cleanup-category-check');
        const countEl = row.querySelector('.cleanup-category-count');
        row.classList.remove('is-empty');
        delete row.dataset.count;
        if (checkbox) {
            checkbox.checked = true;
            checkbox.disabled = true;
        }
        if (countEl) countEl.textContent = '';
    });
}

function openReviewCleanupModal() {
    if (!elements.reviewCleanupModal) return;
    reviewCleanupPreviewSeq += 1;
    if (elements.reviewCleanupDateInput) elements.reviewCleanupDateInput.value = '';
    resetReviewCleanupRows();
    setReviewCleanupStats('');
    setReviewCleanupConfirmState(false, '确认清理');
    if (elements.reviewCleanupCancelBtn) elements.reviewCleanupCancelBtn.disabled = false;
    elements.reviewCleanupModal.classList.add('active');
    elements.reviewCleanupModal.setAttribute('aria-hidden', 'false');
}

function closeReviewCleanupModal() {
    if (!elements.reviewCleanupModal) return;
    reviewCleanupPreviewSeq += 1;
    elements.reviewCleanupModal.classList.remove('active');
    elements.reviewCleanupModal.setAttribute('aria-hidden', 'true');
}

function updateReviewCleanupTotal() {
    let total = 0;
    getReviewCleanupRows().forEach((row) => {
        const checkbox = row.querySelector('.cleanup-category-check');
        if (checkbox && checkbox.checked && !checkbox.disabled) {
            total += Number(row.dataset.count) || 0;
        }
    });
    setReviewCleanupStats(`将清理 ${total} 条`);
    if (total > 0) {
        setReviewCleanupConfirmState(true, `清理这 ${total} 条`);
    } else {
        setReviewCleanupConfirmState(false, '确认清理');
    }
}

async function handleReviewCleanupDateChange() {
    const createdBefore = elements.reviewCleanupDateInput
        ? elements.reviewCleanupDateInput.value
        : '';
    if (!createdBefore) {
        reviewCleanupPreviewSeq += 1;
        resetReviewCleanupRows();
        setReviewCleanupStats('');
        setReviewCleanupConfirmState(false, '确认清理');
        return;
    }
    const seq = ++reviewCleanupPreviewSeq;
    setReviewCleanupStats('正在统计…');
    setReviewCleanupConfirmState(false, '确认清理');
    try {
        // 一次预览请求带全部 4 个桶，后端逐桶返回 matched
        const res = await workspaceFetch(`${API_BASE}/cleanup-review-buckets`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                created_before: createdBefore,
                buckets: REVIEW_CLEANUP_BUCKETS.map((bucket) => ({
                    report_type: bucket.report_type,
                    status: bucket.status
                })),
                dry_run: true
            })
        });
        if (!res.ok) throw new Error('failed preview');
        const result = await res.json();
        if (seq !== reviewCleanupPreviewSeq) return;
        const counts = {};
        (result.buckets || []).forEach((bucketResult) => {
            const bucket = REVIEW_CLEANUP_BUCKETS.find((candidate) => (
                candidate.report_type === bucketResult.report_type
                && candidate.status === bucketResult.status
            ));
            if (bucket) counts[bucket.key] = Number(bucketResult.matched) || 0;
        });
        getReviewCleanupRows().forEach((row) => {
            const count = counts[row.dataset.bucket] || 0;
            const checkbox = row.querySelector('.cleanup-category-check');
            const countEl = row.querySelector('.cleanup-category-count');
            row.dataset.count = String(count);
            row.classList.toggle('is-empty', count === 0);
            if (countEl) countEl.textContent = `${count} 条`;
            if (checkbox) {
                checkbox.disabled = count === 0;
                checkbox.checked = count > 0;
            }
        });
        updateReviewCleanupTotal();
    } catch (error) {
        if (seq !== reviewCleanupPreviewSeq) return;
        setReviewCleanupStats('统计失败，请重试', true);
        setReviewCleanupConfirmState(false, '确认清理');
    }
}

// 撤销按桶回退：/decide 一次只接受一个 report_type，每个成功清理的桶
// 用各自返回的版本号整体恢复原状态，版本不符的条目由服务端 409 拒绝
function buildReviewCleanupUndoAction(undoBuckets) {
    return buildUndoToastAction(async () => {
        try {
            const settled = await Promise.allSettled(undoBuckets.map(async (bucket) => {
                const response = await workspaceFetch(`${API_BASE}/decide`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        selected_ids: bucket.status === 'selected' ? bucket.ids : [],
                        backup_ids: bucket.status === 'backup' ? bucket.ids : [],
                        discarded_ids: [],
                        pending_ids: [],
                        versions: bucket.versions,
                        report_type: bucket.report_type
                    })
                });
                return requireManualMutationSuccess(response, '撤销失败');
            }));
            const failed = settled.find((entry) => entry.status === 'rejected');
            if (failed) throw failed.reason;
            showToast('已撤销');
            await loadReviewData();
            loadStats();
        } catch (error) {
            showToast(error.message || '撤销失败，原操作保持不变', 'error');
        }
    });
}

// 从多桶清理的返回结构收集撤销数据：按返回的 buckets 逐桶读取
// discarded（article_id + 放弃时的新版本号），映射回页面的桶定义
function collectReviewCleanupUndo(result) {
    return ((result && result.buckets) || [])
        .map((bucketResult) => {
            const bucket = REVIEW_CLEANUP_BUCKETS.find((candidate) => (
                candidate.report_type === bucketResult.report_type
                && candidate.status === bucketResult.status
            ));
            const ids = [];
            const versions = {};
            (bucketResult.discarded || []).forEach((entry) => {
                if (!entry || !entry.article_id) return;
                const articleId = String(entry.article_id);
                ids.push(articleId);
                versions[articleId] = Number(entry.version);
            });
            return bucket && ids.length ? { ...bucket, ids, versions } : null;
        })
        .filter(Boolean);
}

async function confirmReviewCleanup() {
    const createdBefore = elements.reviewCleanupDateInput
        ? elements.reviewCleanupDateInput.value
        : '';
    const confirmBtn = elements.reviewCleanupConfirmBtn;
    if (!createdBefore || !confirmBtn || confirmBtn.disabled || isCleaningUpReview) return;
    const selectedRows = getReviewCleanupRows().filter((row) => {
        const checkbox = row.querySelector('.cleanup-category-check');
        return checkbox && checkbox.checked && !checkbox.disabled;
    });
    if (!selectedRows.length) return;
    const totalTargets = selectedRows.reduce(
        (sum, row) => sum + (Number(row.dataset.count) || 0), 0
    );
    if (!window.confirm(`确定清理这 ${totalTargets} 条旧新闻吗？`)) return;
    isCleaningUpReview = true;
    setReviewCleanupConfirmState(false, '正在清理…');
    if (elements.reviewCleanupCancelBtn) elements.reviewCleanupCancelBtn.disabled = true;
    try {
        // 一次执行请求带勾选的桶：全部成功或全部失败，没有部分完成状态
        const res = await workspaceFetch(`${API_BASE}/cleanup-review-buckets`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                created_before: createdBefore,
                buckets: selectedRows.map((row) => {
                    const bucket = reviewCleanupBucket(row.dataset.bucket);
                    return { report_type: bucket.report_type, status: bucket.status };
                }),
                dry_run: false
            })
        });
        if (!res.ok) throw new Error('failed apply');
        const result = await res.json();
        closeReviewCleanupModal();
        await Promise.all([loadReviewData(), loadStats()]);
        const undoBuckets = collectReviewCleanupUndo(result);
        const undoAction = undoBuckets.length ? buildReviewCleanupUndoAction(undoBuckets) : null;
        showToast(`已清理 ${Number(result.updated) || 0} 条旧新闻`, 'success', undoAction);
    } catch (error) {
        // 整次操作没有生效：弹窗保持打开，恢复确认按钮可重试
        showToast('清理失败，未做任何改动', 'error');
        setReviewCleanupStats('清理失败，未做任何改动', true);
        setReviewCleanupConfirmState(true, `清理这 ${totalTargets} 条`);
    } finally {
        isCleaningUpReview = false;
        if (elements.reviewCleanupCancelBtn) elements.reviewCleanupCancelBtn.disabled = false;
    }
}
