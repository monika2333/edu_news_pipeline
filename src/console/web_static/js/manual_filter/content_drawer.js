// Manual Filter JS - Article Content Drawer (原文抽屉)
//
// 右侧抽屉展示单篇正文全文，无遮罩，打开时挤压列表宽度。
// 正文通过 /api/articles/content 按需单篇获取，页面会话内内存缓存。

const contentDrawerState = {
    open: false,
    articleId: null,
    anchorCard: null,
    // 仅从查重弹窗打开时为 true：点击抽屉外任意区域自动收起（检索抽屉场景
    // 由它自己的遮罩处理，页面列表场景保持挤压布局、不点外收起）
    dismissOnOutsideClick: false,
    // 当前已渲染的文章数据与加分词，供抽屉内检索时重绘正文
    currentData: null,
    currentBonusKeywords: [],
    searchMatches: [],
    searchIndex: -1
};

// article_id -> 接口响应数据；仅内存缓存，不写 localStorage
const articleContentCache = new Map();
// 抽屉或列表里改了评分反馈后同步缓存，重新打开同一篇不会回显旧的 ▲/▼
document.addEventListener('score-feedback-changed', event => {
    const { articleId, scoreFeedback } = event.detail || {};
    const cached = articleContentCache.get(articleId);
    if (cached) cached.score_feedback = scoreFeedback;
});
let contentDrawerRequestSeq = 0;

function getContentDrawerEls() {
    return {
        drawer: document.getElementById('content-drawer'),
        closeBtn: document.getElementById('content-drawer-close'),
        title: document.getElementById('content-drawer-title'),
        meta: document.getElementById('content-drawer-meta'),
        sourceLink: document.getElementById('content-drawer-source-link'),
        body: document.getElementById('content-drawer-body'),
        search: document.getElementById('content-drawer-search'),
        searchCount: document.getElementById('content-drawer-search-count'),
        searchPrev: document.getElementById('content-drawer-search-prev'),
        searchNext: document.getElementById('content-drawer-search-next')
    };
}

// formatLocalDateTime 已移至 utils.js（检索抽屉共用），此处不再重复定义。

function resolveContentDrawerBonusKeywords(triggerBtn) {
    const bonusRaw = triggerBtn.dataset.bonusKeywords || '';
    return bonusRaw.split('\n').map(kw => kw.trim()).filter(Boolean);
}

function setContentDrawerOpen(open, { anchor = true } = {}) {
    const { drawer } = getContentDrawerEls();
    if (!drawer || contentDrawerState.open === open) return;
    const anchorCard = contentDrawerState.anchorCard;
    const previousTop = anchor && anchorCard && anchorCard.isConnected
        ? anchorCard.getBoundingClientRect().top
        : null;
    contentDrawerState.open = open;
    drawer.classList.toggle('active', open);
    drawer.setAttribute('aria-hidden', open ? 'false' : 'true');
    document.body.classList.toggle('content-drawer-open', open);
    // 叠加模式与点外收起随抽屉关闭一并解除
    if (!open) {
        document.body.classList.remove('content-drawer-overlay');
        contentDrawerState.dismissOnOutsideClick = false;
    }
    // anchor:false 时由调用方在完成所有布局变化后统一补偿，避免连续宽度变化重复锚定
    if (anchor) relayoutListsAfterWidthChange(anchorCard, previousTop);
}

function closeContentDrawer() {
    setContentDrawerOpen(false);
}

function appendHighlightedText(parent, text, terms) {
    let rest = String(text);
    while (rest) {
        let earliestIndex = -1;
        let matchedTerm = null;
        terms.forEach(item => {
            const idx = rest.toLowerCase().indexOf(item.term.toLowerCase());
            if (idx !== -1 && (earliestIndex === -1 || idx < earliestIndex)) {
                earliestIndex = idx;
                matchedTerm = item;
            }
        });
        if (!matchedTerm) {
            parent.appendChild(document.createTextNode(rest));
            return;
        }
        if (earliestIndex > 0) {
            parent.appendChild(document.createTextNode(rest.slice(0, earliestIndex)));
        }
        const mark = document.createElement('mark');
        mark.className = matchedTerm.className;
        mark.textContent = rest.slice(earliestIndex, earliestIndex + matchedTerm.term.length);
        parent.appendChild(mark);
        rest = rest.slice(earliestIndex + matchedTerm.term.length);
    }
}

function buildHighlightTerms(bonusKeywords, searchTerm) {
    const terms = [];
    const seen = new Set();
    (bonusKeywords || []).forEach(rawTerm => {
        const term = String(rawTerm || '').trim();
        if (!term) return;
        const key = term.toLowerCase();
        if (seen.has(key)) return;
        seen.add(key);
        terms.push({ term, className: 'content-hl-bonus' });
    });
    // 检索框按空格分隔多词：逐词高亮，全部命中都进入上一个/下一个的序列
    splitSearchTerms(searchTerm).forEach(term => {
        const key = term.toLowerCase();
        if (seen.has(key)) return;
        seen.add(key);
        terms.push({ term, className: 'content-hl-search' });
    });
    return terms;
}

// 正文一次性完整渲染进 DOM；抽屉顶栏的检索框可对当前正文做高亮定位
function renderContentDrawerBody(content, bonusKeywords, searchTerm) {
    const { body } = getContentDrawerEls();
    clearEl(body);
    const terms = buildHighlightTerms(bonusKeywords, searchTerm);
    const paragraphs = String(content)
        .replace(/\r\n/g, '\n')
        .split(/\n\s*\n/)
        .map(paragraph => paragraph.trim())
        .filter(Boolean);
    paragraphs.forEach(paragraphText => {
        const p = document.createElement('p');
        appendHighlightedText(p, paragraphText, terms);
        body.appendChild(p);
    });
    body.scrollTop = 0;
}

function renderContentDrawerHeader(data) {
    const { title, meta, sourceLink } = getContentDrawerEls();
    title.textContent = data.title || '(无标题)';
    clearEl(meta);
    // 分类徽章 + 该分类下的重要性分放在元信息行最前面；
    // 判定未就绪（未入库/未走到分类环节）的文章两项都不显示。
    // 有分类时在其后补一条竖线，与来源等事实信息隔开。
    const category = contentDrawerCategoryBadge(data);
    if (category) {
        meta.appendChild(createEl(
            'span',
            `badge search-category-badge ${category.sentimentClass}`,
            category.label
        ));
        if (category.score !== null) {
            // 分数旁带 ⓘ 评分反馈入口（score_feedback.js 的委托处理交互）：
            // 报送稿在但分数偏低时，可在这里标「偏低」并写理由。未加载该脚本时只显示分数。
            meta.appendChild(
                typeof createArticleScoreFeedbackControl === 'function' && data.article_id
                    ? createArticleScoreFeedbackControl(data, category.score)
                    : createEl('span', 'content-drawer-score', `${category.score} 分`)
            );
        }
        meta.appendChild(createEl('span', 'content-drawer-meta-divider', '|'));
    }
    const items = [
        `来源: ${data.source || '-'}`,
        `收录时间: ${formatLocalDateTime(data.created_at)}`
    ];
    items.forEach(text => meta.appendChild(createEl('span', '', text)));
    if (data.url) {
        sourceLink.href = data.url;
        sourceLink.hidden = false;
    } else {
        sourceLink.hidden = true;
    }
}

function renderContentDrawerFallback(data) {
    const { body } = getContentDrawerEls();
    clearEl(body);
    const fallback = createEl('div', 'content-drawer-fallback');
    fallback.appendChild(createEl(
        'p',
        '',
        '暂未抓取到该新闻的正文内容，无法在此展示。可前往源站查看原文。'
    ));
    if (data.url) {
        fallback.appendChild(createEl('a', 'content-drawer-fallback-link', '前往源站查看原文', {
            href: data.url,
            target: '_blank',
            rel: 'noopener noreferrer'
        }));
    }
    body.appendChild(fallback);
    body.scrollTop = 0;
}

function renderContentDrawerError(articleId, bonusKeywords) {
    const { body } = getContentDrawerEls();
    clearEl(body);
    const wrap = createEl('div', 'content-drawer-fallback');
    wrap.appendChild(createEl('p', '', '正文加载失败，请检查网络后重试。'));
    wrap.appendChild(createEl('button', 'btn btn-secondary', '重试', {
        type: 'button',
        onclick: () => loadContentDrawerArticle(articleId, bonusKeywords)
    }));
    body.appendChild(wrap);
}

function renderContentDrawerArticle(data, bonusKeywords) {
    const content = String(data.content_markdown || '').trim();
    contentDrawerState.currentData = data;
    contentDrawerState.currentBonusKeywords = bonusKeywords || [];
    renderContentDrawerHeader(data);
    if (!content) {
        renderContentDrawerFallback(data);
        return;
    }
    const { search } = getContentDrawerEls();
    renderContentDrawerBody(content, bonusKeywords, search ? search.value : '');
}

async function loadContentDrawerArticle(articleId, bonusKeywords) {
    const { body, title, meta, sourceLink, search, searchCount } = getContentDrawerEls();
    const seq = ++contentDrawerRequestSeq;
    // 清空上一条的头部信息与检索状态，避免加载期间展示串台内容
    title.textContent = '';
    clearEl(meta);
    sourceLink.hidden = true;
    if (search) search.value = '';
    if (searchCount) searchCount.textContent = '';
    contentDrawerState.currentData = null;
    contentDrawerState.currentBonusKeywords = [];
    contentDrawerState.searchMatches = [];
    contentDrawerState.searchIndex = -1;
    body.innerHTML = renderSkeleton(2);
    body.scrollTop = 0;

    if (articleContentCache.has(articleId)) {
        renderContentDrawerArticle(articleContentCache.get(articleId), bonusKeywords);
        return;
    }

    try {
        const res = await window.fetch(
            `/api/articles/content?article_id=${encodeURIComponent(articleId)}`
        );
        if (!res.ok) throw new Error(`content fetch failed: ${res.status}`);
        const data = await res.json();
        articleContentCache.set(articleId, data);
        if (seq !== contentDrawerRequestSeq) return;
        renderContentDrawerArticle(data, bonusKeywords);
    } catch (error) {
        if (seq !== contentDrawerRequestSeq) return;
        renderContentDrawerError(articleId, bonusKeywords);
    }
}

function updateContentDrawerSearchCount(term) {
    const { searchCount } = getContentDrawerEls();
    if (!searchCount) return;
    if (!term) {
        searchCount.textContent = '';
        return;
    }
    const total = contentDrawerState.searchMatches.length;
    searchCount.textContent = total
        ? `${contentDrawerState.searchIndex + 1}/${total}`
        : '0/0';
}

function focusContentDrawerSearchMatch(index) {
    const matches = contentDrawerState.searchMatches;
    if (!matches.length) return;
    const next = ((index % matches.length) + matches.length) % matches.length;
    matches.forEach(mark => mark.classList.remove('content-hl-search-active'));
    const mark = matches[next];
    mark.classList.add('content-hl-search-active');
    mark.scrollIntoView({ block: 'center' });
    contentDrawerState.searchIndex = next;
    const { search } = getContentDrawerEls();
    updateContentDrawerSearchCount(search ? search.value.trim() : '');
}

// 按检索词重绘当前正文并高亮命中，自动定位到第一个命中处
function applyContentDrawerSearch() {
    const { body, search } = getContentDrawerEls();
    const term = search ? search.value.trim() : '';
    contentDrawerState.searchMatches = [];
    contentDrawerState.searchIndex = -1;
    const data = contentDrawerState.currentData;
    if (data) {
        const content = String(data.content_markdown || '').trim();
        if (content) {
            renderContentDrawerBody(content, contentDrawerState.currentBonusKeywords, term);
            if (term) {
                contentDrawerState.searchMatches = Array.from(
                    body.querySelectorAll('mark.content-hl-search')
                );
            }
        }
    }
    if (contentDrawerState.searchMatches.length) {
        focusContentDrawerSearchMatch(0);
    } else {
        updateContentDrawerSearchCount(term);
    }
}

function stepContentDrawerSearch(direction) {
    if (!contentDrawerState.searchMatches.length) return;
    focusContentDrawerSearchMatch(contentDrawerState.searchIndex + direction);
}

function handleContentDrawerTrigger(triggerBtn) {
    const articleId = triggerBtn.dataset.articleId;
    if (!articleId) return;
    // 再次点击同一条的触发按钮 -> 关闭
    if (contentDrawerState.open && contentDrawerState.articleId === articleId) {
        closeContentDrawer();
        return;
    }
    const card = triggerBtn.closest('.article-card');
    contentDrawerState.anchorCard = card || null;
    contentDrawerState.articleId = articleId;
    const bonusKeywords = resolveContentDrawerBonusKeywords(triggerBtn);

    // 从检索抽屉或查重弹窗打开：抽屉盖在其上即可，外层页面的侧栏与列表布局保持不变
    if (triggerBtn.closest('#search-drawer') || triggerBtn.closest('#duplicate-review-modal')) {
        contentDrawerState.dismissOnOutsideClick = Boolean(
            triggerBtn.closest('#duplicate-review-modal')
        );
        if (!contentDrawerState.open) {
            document.body.classList.add('content-drawer-overlay');
            setContentDrawerOpen(true, { anchor: false });
        }
        loadContentDrawerArticle(articleId, bonusKeywords);
        return;
    }

    // 从页面列表打开：解除可能残留的叠加模式，恢复挤压布局
    document.body.classList.remove('content-drawer-overlay');
    contentDrawerState.dismissOnOutsideClick = false;

    // 打开抽屉时自动折叠侧栏（不写 localStorage，仅本次浏览生效）。
    // 折叠与抽屉挤压是两次连续宽度变化：基准位置取两者都未发生之前，
    // 布局全部切换完后统一做一次锚定补偿，避免列表跳动。
    const willCollapseSidebar = !isSidebarCollapsed();
    const willOpenDrawer = !contentDrawerState.open;
    if (willCollapseSidebar || willOpenDrawer) {
        const previousTop = card && card.isConnected
            ? card.getBoundingClientRect().top
            : null;
        if (willCollapseSidebar) {
            setSidebarCollapsed(true, { persist: false, anchor: false });
        }
        setContentDrawerOpen(true, { anchor: false });
        relayoutListsAfterWidthChange(card, previousTop);
    }
    loadContentDrawerArticle(articleId, bonusKeywords);
}

function setupContentDrawer() {
    const { drawer, closeBtn, search, searchPrev, searchNext } = getContentDrawerEls();
    if (!drawer) return;
    if (drawer.dataset.contentDrawerReady === 'true') return;
    drawer.dataset.contentDrawerReady = 'true';

    if (closeBtn) closeBtn.addEventListener('click', closeContentDrawer);
    if (searchPrev) searchPrev.addEventListener('click', () => stepContentDrawerSearch(-1));
    if (searchNext) searchNext.addEventListener('click', () => stepContentDrawerSearch(1));
    if (search) {
        let searchDebounce = null;
        search.addEventListener('input', () => {
            window.clearTimeout(searchDebounce);
            searchDebounce = window.setTimeout(applyContentDrawerSearch, 150);
        });
        search.addEventListener('keydown', (event) => {
            if (event.key === 'Enter') {
                event.preventDefault();
                stepContentDrawerSearch(event.shiftKey ? -1 : 1);
            }
        });
    }
    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape' || !contentDrawerState.open) return;
        // 焦点在检索框且已有输入时，Escape 先清空检索而不是关闭抽屉
        if (search && event.target === search && search.value) {
            search.value = '';
            applyContentDrawerSearch();
            return;
        }
        closeContentDrawer();
    });
    document.addEventListener('click', (event) => {
        const triggerBtn = event.target.closest('.content-drawer-trigger');
        if (triggerBtn) handleContentDrawerTrigger(triggerBtn);
    });
    // 点外收起仅对查重弹窗内打开的抽屉生效；点到触发按钮交给上面的委托处理
    // （同一条再次点击是关、换一条是切换），这里直接跳过
    document.addEventListener('click', (event) => {
        if (!contentDrawerState.open || !contentDrawerState.dismissOnOutsideClick) return;
        if (event.target.closest('.content-drawer')) return;
        if (event.target.closest('.content-drawer-trigger')) return;
        closeContentDrawer();
    });
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', setupContentDrawer, { once: true });
} else {
    setupContentDrawer();
}
