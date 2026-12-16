// Manual Filter JS - Score Feedback

const SCORE_FEEDBACK_MAX_NOTES = 500;
let activeScoreFeedbackControl = null;

function escapeScoreFeedbackHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function getScoreFeedbackPresentation(feedbackType) {
    if (feedbackType === 'too_high') {
        return { symbol: '▲', label: '评分反馈：偏高', className: 'is-too-high' };
    }
    if (feedbackType === 'too_low') {
        return { symbol: '▼', label: '评分反馈：偏低', className: 'is-too-low' };
    }
    return { symbol: 'ⓘ', label: '评分反馈', className: 'is-empty' };
}

// options.valueText / options.valueClass：覆盖分数前缀文案与样式类
// （原文抽屉头部写成「63 分」并沿用 content-drawer-score 样式），默认「分数: 63」。
function renderScoreFeedbackControl(item, options = {}) {
    const safe = item || {};
    const feedback = safe.score_feedback || null;
    const feedbackType = feedback && ['too_high', 'too_low'].includes(feedback.feedback_type)
        ? feedback.feedback_type
        : '';
    const notes = feedbackType ? (feedback.notes || '') : '';
    const presentation = getScoreFeedbackPresentation(feedbackType);
    const escapedArticleId = escapeScoreFeedbackHtml(safe.article_id || '');
    const escapedNotes = escapeScoreFeedbackHtml(notes);
    const valueText = options.valueText !== undefined
        ? options.valueText
        : `分数: ${formatScore(safe.external_importance_score)}`;
    const valueClass = options.valueClass ? ` ${options.valueClass}` : '';
    return `
        <div class="meta-item score-feedback-control ${presentation.className}"
            data-article-id="${escapedArticleId}" data-feedback-type="${feedbackType}">
            <span class="score-feedback-value${valueClass}">${escapeScoreFeedbackHtml(valueText)}</span>
            <button type="button" class="score-feedback-trigger" aria-label="${presentation.label}"
                aria-haspopup="dialog" aria-expanded="false">${presentation.symbol}</button>
            <div class="score-feedback-popover" role="dialog" aria-label="评分反馈" hidden>
                <div class="score-feedback-title">这条分数</div>
                <div class="score-feedback-directions">
                    <button type="button" class="score-feedback-direction is-high" data-feedback-type="too_high"
                        aria-pressed="${feedbackType === 'too_high'}">偏高</button>
                    <button type="button" class="score-feedback-direction is-low" data-feedback-type="too_low"
                        aria-pressed="${feedbackType === 'too_low'}">偏低</button>
                </div>
                <label class="score-feedback-notes-label">
                    备注（选填）
                    <textarea class="score-feedback-notes" maxlength="${SCORE_FEEDBACK_MAX_NOTES}"
                        placeholder="${feedbackType ? '说明你判断偏高或偏低的理由…' : '请先选择偏高或偏低'}"
                        ${feedbackType ? '' : 'disabled'}>${escapedNotes}</textarea>
                </label>
                <div class="score-feedback-count" aria-live="polite">${notes.length}/${SCORE_FEEDBACK_MAX_NOTES}</div>
            </div>
        </div>
    `;
}

// 原文抽屉头部「N 分 ⓘ」：复用同一控件与委托交互，走通用 /api/articles 接口
// （抽屉可从检索、存档、值班汇总等任意页面打开，文章不一定在当前工作区范围内）。
// data 为 /api/articles/content 的响应；scoreText 为已取整的分数文本。
function createArticleScoreFeedbackControl(data, scoreText) {
    const wrap = document.createElement('div');
    wrap.innerHTML = renderScoreFeedbackControl(
        {
            article_id: data.article_id,
            score_feedback: data.score_feedback,
            external_importance_score: data.external_importance_score
        },
        { valueText: `${scoreText} 分`, valueClass: 'content-drawer-score' }
    );
    const control = wrap.firstElementChild;
    control.dataset.scoreFeedbackScope = 'article';
    return control;
}

// 同一篇文章可能同时出现在列表卡片和原文抽屉里：一处改了反馈，
// 其余同 article_id 的控件同步回显，并广播事件让抽屉更新正文缓存。
function syncScoreFeedbackControls(sourceControl, feedbackType, notes) {
    const articleId = sourceControl.dataset.articleId || '';
    if (!articleId) return;
    document.querySelectorAll('.score-feedback-control').forEach(control => {
        if (control === sourceControl || control.dataset.articleId !== articleId) return;
        setScoreFeedbackState(control, feedbackType, notes);
    });
    const normalizedType = ['too_high', 'too_low'].includes(feedbackType) ? feedbackType : '';
    document.dispatchEvent(new CustomEvent('score-feedback-changed', {
        detail: {
            articleId,
            scoreFeedback: normalizedType
                ? { feedback_type: normalizedType, notes: notes || null }
                : null
        }
    }));
}

function updateScoreFeedbackCount(control) {
    const notes = control.querySelector('.score-feedback-notes');
    const count = control.querySelector('.score-feedback-count');
    if (!notes || !count) return;
    count.textContent = `${notes.value.length}/${SCORE_FEEDBACK_MAX_NOTES}`;
    notes.style.height = 'auto';
    notes.style.height = `${Math.max(72, notes.scrollHeight)}px`;
}

function setScoreFeedbackBusy(control, busy, disableDirections = true) {
    control.dataset.busy = busy ? 'true' : 'false';
    if (disableDirections) {
        control.querySelectorAll('.score-feedback-direction').forEach(button => {
            button.disabled = busy;
        });
    }
}

function setScoreFeedbackState(control, feedbackType, notes) {
    const normalizedType = ['too_high', 'too_low'].includes(feedbackType) ? feedbackType : '';
    const normalizedNotes = normalizedType ? String(notes || '') : '';
    const presentation = getScoreFeedbackPresentation(normalizedType);
    const trigger = control.querySelector('.score-feedback-trigger');
    const notesBox = control.querySelector('.score-feedback-notes');
    control.dataset.feedbackType = normalizedType;
    control.classList.remove('is-empty', 'is-too-high', 'is-too-low');
    control.classList.add(presentation.className);
    if (trigger) {
        trigger.textContent = presentation.symbol;
        trigger.setAttribute('aria-label', presentation.label);
    }
    control.querySelectorAll('.score-feedback-direction').forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.feedbackType === normalizedType));
    });
    if (notesBox) {
        notesBox.disabled = !normalizedType;
        notesBox.value = normalizedNotes;
        notesBox.dataset.savedNotes = normalizedNotes;
        notesBox.placeholder = normalizedType
            ? '说明你判断偏高或偏低的理由…'
            : '请先选择偏高或偏低';
    }
    updateScoreFeedbackCount(control);
}

// 提示通知：筛选页用 showToast；其他页面回退到 showToastAt + 页面 toast 元素
// （值班汇总/管理员页是 #toast，存档库页是 #archive-toast）。
function notifyScoreFeedback(message, type) {
    if (typeof showToast === 'function') {
        showToast(message, type);
        return;
    }
    const toastEl = document.getElementById('toast') || document.getElementById('archive-toast');
    if (toastEl && typeof showToastAt === 'function') {
        showToastAt(toastEl, message, type);
    }
}

// 控件带 data-score-feedback-scope="article" 时走通用文章接口
// （全库检索卡片：文章不一定在当前工作区范围内，不能用工作区接口），
// 否则保持原工作区行为（管理员 /api/manual_filter，值班 shift 作用域）。
async function requestScoreFeedback(path, method, payload, control) {
    const useArticleApi = Boolean(
        control && control.dataset.scoreFeedbackScope === 'article'
    );
    const base = useArticleApi ? '/api/articles' : API_BASE;
    const fetchImpl = useArticleApi || typeof workspaceFetch !== 'function'
        ? window.fetch.bind(window)
        : workspaceFetch;
    const response = await fetchImpl(`${base}${path}`, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
        const fallback = '评分反馈保存失败';
        throw new Error(
            typeof formatApiError === 'function' ? formatApiError(data, fallback) : fallback
        );
    }
    return data;
}

async function saveScoreFeedbackNotes(control, { showSuccess = true } = {}) {
    const feedbackType = control.dataset.feedbackType || '';
    const notesBox = control.querySelector('.score-feedback-notes');
    if (!feedbackType || !notesBox || notesBox.value === (notesBox.dataset.savedNotes || '')) {
        return true;
    }
    if (control.scoreFeedbackPromise) {
        await control.scoreFeedbackPromise;
        return notesBox.value === (notesBox.dataset.savedNotes || '');
    }
    const requestedNotes = notesBox.value;
    setScoreFeedbackBusy(control, true, false);
    control.scoreFeedbackPromise = requestScoreFeedback('/score-feedback', 'PUT', {
        article_id: control.dataset.articleId,
        feedback_type: feedbackType,
        notes: requestedNotes
    }, control);
    try {
        const data = await control.scoreFeedbackPromise;
        const saved = data.score_feedback || {};
        notesBox.value = saved.notes || '';
        notesBox.dataset.savedNotes = notesBox.value;
        updateScoreFeedbackCount(control);
        syncScoreFeedbackControls(control, feedbackType, notesBox.value);
        if (showSuccess) notifyScoreFeedback('备注已保存', 'success');
        return true;
    } catch (error) {
        notifyScoreFeedback('备注保存失败', 'error');
        return false;
    } finally {
        control.scoreFeedbackPromise = null;
        setScoreFeedbackBusy(control, false, false);
    }
}

async function handleScoreFeedbackDirection(control, targetType) {
    if (control.dataset.directionBusy === 'true') return;
    if (control.scoreFeedbackPromise) {
        await control.scoreFeedbackPromise.catch(() => null);
        await Promise.resolve();
    }
    if (control.dataset.directionBusy === 'true') return;
    control.dataset.directionBusy = 'true';
    const previousType = control.dataset.feedbackType || '';
    const notesBox = control.querySelector('.score-feedback-notes');
    const previousNotes = notesBox ? notesBox.value : '';
    setScoreFeedbackBusy(control, true);
    try {
        if (targetType === previousType) {
            await requestScoreFeedback('/score-feedback/clear', 'POST', {
                article_id: control.dataset.articleId
            }, control);
            setScoreFeedbackState(control, '', '');
            syncScoreFeedbackControls(control, '', '');
        } else {
            const requestedNotes = previousType ? '' : previousNotes;
            const data = await requestScoreFeedback('/score-feedback', 'PUT', {
                article_id: control.dataset.articleId,
                feedback_type: targetType,
                notes: requestedNotes
            }, control);
            const saved = data.score_feedback || {};
            setScoreFeedbackState(control, targetType, saved.notes || requestedNotes);
            syncScoreFeedbackControls(control, targetType, saved.notes || requestedNotes);
            if (notesBox) notesBox.focus();
        }
    } catch (error) {
        setScoreFeedbackState(control, previousType, previousNotes);
        notifyScoreFeedback(error.message || '评分反馈保存失败', 'error');
    } finally {
        setScoreFeedbackBusy(control, false);
        control.dataset.directionBusy = 'false';
    }
}

async function closeScoreFeedback(control, { restoreFocus = true } = {}) {
    if (!control) return true;
    if (control.scoreFeedbackPromise) await control.scoreFeedbackPromise;
    const saved = await saveScoreFeedbackNotes(control);
    if (!saved) return false;
    const popover = control.querySelector('.score-feedback-popover');
    const trigger = control.querySelector('.score-feedback-trigger');
    if (popover) popover.hidden = true;
    if (trigger) trigger.setAttribute('aria-expanded', 'false');
    if (activeScoreFeedbackControl === control) activeScoreFeedbackControl = null;
    if (restoreFocus && trigger) trigger.focus();
    return true;
}

async function openScoreFeedback(control) {
    if (activeScoreFeedbackControl && activeScoreFeedbackControl !== control) {
        const closed = await closeScoreFeedback(activeScoreFeedbackControl, { restoreFocus: false });
        if (!closed) return;
    }
    const popover = control.querySelector('.score-feedback-popover');
    const trigger = control.querySelector('.score-feedback-trigger');
    if (!popover || !trigger) return;
    const opening = popover.hidden;
    if (!opening) {
        await closeScoreFeedback(control);
        return;
    }
    const notesBox = control.querySelector('.score-feedback-notes');
    if (notesBox && notesBox.dataset.savedNotes === undefined) {
        notesBox.dataset.savedNotes = notesBox.value;
    }
    popover.hidden = false;
    trigger.setAttribute('aria-expanded', 'true');
    activeScoreFeedbackControl = control;
    const selected = control.querySelector('.score-feedback-direction[aria-pressed="true"]');
    (selected || control.querySelector('.score-feedback-direction'))?.focus();
    updateScoreFeedbackCount(control);
}

// 幂等：manual_filter/init.js 会显式调用一次，其他页面（值班汇总/存档库）
// 靠文件末尾的自启动注册，两边都可能走到，不能重复绑定 document 监听。
let scoreFeedbackReady = false;

function setupScoreFeedback() {
    if (scoreFeedbackReady) return;
    scoreFeedbackReady = true;
    document.addEventListener('click', async event => {
        const trigger = event.target.closest('.score-feedback-trigger');
        if (trigger) {
            event.stopPropagation();
            await openScoreFeedback(trigger.closest('.score-feedback-control'));
            return;
        }
        const direction = event.target.closest('.score-feedback-direction');
        if (direction) {
            event.stopPropagation();
            await handleScoreFeedbackDirection(
                direction.closest('.score-feedback-control'),
                direction.dataset.feedbackType
            );
            return;
        }
        if (event.target.closest('.score-feedback-popover')) return;
        if (activeScoreFeedbackControl) {
            await closeScoreFeedback(activeScoreFeedbackControl, { restoreFocus: false });
        }
    });
    document.addEventListener('change', async event => {
        if (!event.target.matches('.score-feedback-notes')) return;
        await saveScoreFeedbackNotes(event.target.closest('.score-feedback-control'));
    });
    document.addEventListener('input', event => {
        if (!event.target.matches('.score-feedback-notes')) return;
        updateScoreFeedbackCount(event.target.closest('.score-feedback-control'));
    });
    document.addEventListener('keydown', async event => {
        if (event.key !== 'Escape' || !activeScoreFeedbackControl) return;
        event.preventDefault();
        await closeScoreFeedback(activeScoreFeedbackControl);
    });
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', setupScoreFeedback, { once: true });
} else {
    setupScoreFeedback();
}
