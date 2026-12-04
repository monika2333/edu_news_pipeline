from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from src.adapters import http_btime


LIST_PAYLOAD = {
    "code": 0,
    "message": "",
    "data": {
        "data": [
            {
                "gid": "43r9knd9fc388q9qfgtr1q0k5i0",
                "open_url": "http://item.btime.com/43r9knd9fc388q9qfgtr1q0k5i0",
                "url": "http://item.btime.com/fallback",
                "data": {
                    "title": "珍稀标本被当成玩具",
                    "pdate": 1788131274,
                    "source": "BRTV新闻 社会新闻",
                    "summary": "列表摘要不会写进入库行",
                },
            },
            {
                "gid": "43rkpoj3c4485dbba5skhqo87a8",
                "url": "https://item.btime.com/43rkpoj3c4485dbba5skhqo87a8",
                "data": {
                    "title": "应急安全提示",
                    "pdate": 1788102279,
                    "source": "BRTV新闻 社会新闻",
                },
            },
        ]
    },
}

DETAIL_HTML = """
<html>
  <head><title>珍稀标本被当成玩具_北京时间</title></head>
  <body>
    <nav>频道导航</nav>
    <div class="seo_aritcle_content">
      <div class="article_content">
        <h1>珍稀标本被当成玩具_北京时间</h1>
        <div class="aritcle content"><p>重复的 SEO 正文。</p></div>
        <article>
          <p><img src="https://example.com/cover.jpg" alt="封面"></p>
          <p>视频稿的一句说明。</p>
          <div class="share">分享到</div>
          <div class="recommend">推荐阅读</div>
          <div class="editor">责任编辑：测试</div>
        </article>
      </div>
    </div>
    <footer>站点页脚</footer>
  </body>
</html>
"""

VIDEO_DETAIL_HTML = """
<html>
  <head><title>中秋嘉年华_北京时间</title></head>
  <body>
    <div class="seo_aritcle_content">
      <div class="article_content">
        <h1>中秋嘉年华_北京时间</h1>
        <article>
          <p>中秋嘉年华</p>
          <p>中秋嘉年华</p>
        </article>
      </div>
    </div>
    <script>
      App.data = extend(App.data, {
        topic_data: {"moduleIds":["m1"],"modules":[{"modules":[[{"template":"article_video","data":{"gid":"40kud0l2r4r8b5q870cf6p21lvv","title":"中秋嘉年华","news_type":3,"content":[{"type":"txt","value":"第一段正文，含 & 符号。"},{"type":"img","value":"https://example.com/cover.jpg","title":"封面图说"},{"type":"txt","value":"第二段正文。"}]}}]]}],"resolution":null}
      });
    </script>
  </body>
</html>
"""


class FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeSession:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        return FakeResponse(LIST_PAYLOAD)


def test_m11_btime_parser_preserves_legacy_bare_and_url_results() -> None:
    bare = http_btime.parse_uid_input("2874221")
    url = http_btime.parse_uid_input("https://record.btime.com/show?uid=2874221")

    assert (bare.uid, bare.profile_url) == (
        "2874221",
        "https://record.btime.com/show?uid=2874221",
    )
    assert (url.uid, url.profile_url) == (bare.uid, url.raw_source)


def test_verified_list_params_keep_refresh_one_and_omit_jsonp_fields() -> None:
    params = http_btime._build_list_params("2874221")

    assert params["refresh"] == 1
    assert params["page"] == 1
    assert params["offset"] == 0
    assert "callback" not in params
    assert "_" not in params


def test_parse_feed_payload_maps_gid_url_time_and_normalizes_source() -> None:
    items = http_btime._parse_feed_payload(LIST_PAYLOAD)

    assert len(items) == 2
    assert items[0].gid == "43r9knd9fc388q9qfgtr1q0k5i0"
    assert items[0].url == "https://item.btime.com/43r9knd9fc388q9qfgtr1q0k5i0"
    assert items[0].publish_time_iso == "2026-08-31T07:07:54+08:00"
    assert items[0].section == "北京时间"
    assert http_btime.make_article_id(items[0].url) == "btime:43r9knd9fc388q9qfgtr1q0k5i0"


def test_list_items_uses_source_referer_and_ignores_unconfirmed_pages(
    monkeypatch: Any,
) -> None:
    session = FakeSession()
    monkeypatch.setattr(http_btime, "_session", lambda: session)

    items = http_btime.list_items(
        entries=[http_btime.parse_uid_input("2874221")],
        pages=99,
    )

    assert len(items) == 2
    assert len(session.calls) == 1
    assert session.calls[0]["params"]["refresh"] == 1
    assert session.calls[0]["headers"]["Referer"] == (
        "https://record.btime.com/show?uid=2874221"
    )


def test_detail_parser_uses_article_node_and_removes_page_noise() -> None:
    data = http_btime._parse_detail_html(
        DETAIL_HTML,
        "http://item.btime.com/43r9knd9fc388q9qfgtr1q0k5i0",
    )

    assert data["title"] == "珍稀标本被当成玩具"
    assert data["source"] == "北京时间"
    assert "视频稿的一句说明" in data["content_markdown"]
    assert "https://example.com/cover.jpg" not in data["content_markdown"]
    assert "重复的 SEO 正文" not in data["content_markdown"]
    assert "分享到" not in data["content_markdown"]
    assert "推荐阅读" not in data["content_markdown"]
    assert "责任编辑" not in data["content_markdown"]
    assert "频道导航" not in data["content_markdown"]
    assert "站点页脚" not in data["content_markdown"]


def test_video_detail_body_comes_from_embedded_topic_data() -> None:
    data = http_btime._parse_detail_html(
        VIDEO_DETAIL_HTML,
        "https://item.btime.com/40kud0l2r4r8b5q870cf6p21lvv",
    )

    assert data["title"] == "中秋嘉年华"
    # 可见 article 节点只有「标题复读」样板，正文必须来自内嵌 topic_data
    assert data["content_markdown"] == "第一段正文，含 & 符号。\n\n第二段正文。"
    assert "中秋嘉年华" not in data["content_markdown"]
    assert "封面图说" not in data["content_markdown"]
    assert "<p>第一段正文，含 &amp; 符号。</p>" in data["content"]
    assert "cover.jpg" not in data["content"]


def test_embedded_content_prefers_longest_txt_block() -> None:
    # 页面结构里可能混入其他带小 content 数组的节点（如推荐卡片），
    # 必须选中正文所在的那个，而不是遍历顺序里先遇到的那个
    html_text = DETAIL_HTML.replace(
        "</body>",
        '<script>var cfg = { topic_data: {"modules":['
        '{"data":{"title":"本篇正文","content":[{"type":"txt","value":"这是完整的正文段落，比推荐卡片长得多。"}]}},'
        '{"data":{"title":"推荐卡片","content":[{"type":"txt","value":"猜你喜欢"}]}}'
        ']} };</script></body>',
    )

    data = http_btime._parse_detail_html(
        html_text,
        "http://item.btime.com/43r9knd9fc388q9qfgtr1q0k5i0",
    )

    assert "这是完整的正文段落" in data["content_markdown"]
    assert "猜你喜欢" not in data["content_markdown"]


def test_empty_topic_data_content_falls_back_to_article_node() -> None:
    html_text = DETAIL_HTML.replace(
        "</body>",
        '<script>var cfg = { topic_data: {"moduleIds":[],"modules":[]} };</script></body>',
    )

    data = http_btime._parse_detail_html(
        html_text,
        "http://item.btime.com/43r9knd9fc388q9qfgtr1q0k5i0",
    )

    assert "视频稿的一句说明" in data["content_markdown"]


def test_broken_topic_data_json_falls_back_to_article_node() -> None:
    # 花括号能配平但不是合法 JSON（JS 对象字面量，键名无引号）
    html_text = DETAIL_HTML.replace(
        "</body>",
        '<script>var cfg = { topic_data: {modules: [1, 2]} };</script></body>',
    )

    data = http_btime._parse_detail_html(
        html_text,
        "http://item.btime.com/43r9knd9fc388q9qfgtr1q0k5i0",
    )

    assert "视频稿的一句说明" in data["content_markdown"]


def test_unterminated_topic_data_json_falls_back_to_article_node() -> None:
    # 花括号配不平：定位器必须放弃而不是吞掉后半页
    html_text = DETAIL_HTML.replace(
        "</body>",
        '<script>var cfg = { topic_data: {"modules": [oops </script></body>',
    )

    data = http_btime._parse_detail_html(
        html_text,
        "http://item.btime.com/43r9knd9fc388q9qfgtr1q0k5i0",
    )

    assert "视频稿的一句说明" in data["content_markdown"]


def test_empty_video_body_is_valid_and_feed_summary_stays_none() -> None:
    detail = http_btime._parse_detail_html("<html><h1>空视频稿</h1></html>", "https://item.btime.com/x")
    item = http_btime._parse_feed_payload(LIST_PAYLOAD)[0]
    fetched_at = datetime(2026, 8, 31, 0, 0, tzinfo=timezone.utc)
    row = http_btime.feed_item_to_row(
        item,
        http_btime.make_article_id(item.gid),
        fetched_at=fetched_at,
    )

    assert detail["content_markdown"] == ""
    assert row["summary"] is None
    assert row["profile_url"] is None
    assert row["source"] == "北京时间"


def test_row_builders_force_btime_as_source() -> None:
    item = http_btime.FeedItemLike(
        title="测试新闻",
        url="https://item.btime.com/testarticle",
        section="具体账号或栏目名称",
        publish_time_iso=None,
        raw={},
        gid="testarticle",
    )
    fetched_at = datetime(2026, 8, 31, 0, 0, tzinfo=timezone.utc)

    feed_row = http_btime.feed_item_to_row(
        item,
        "btime:testarticle",
        fetched_at=fetched_at,
    )
    detail_row = http_btime.build_detail_update(
        item,
        "btime:testarticle",
        {"source": "另一个具体栏目名称", "content": "<p>正文</p>"},
        detail_fetched_at=fetched_at,
    )

    assert feed_row["source"] == detail_row["source"] == "北京时间"


# --- BTV 电视栏目与视频转写 ---------------------------------------------------

COLUMN_HASH = "2ad96896209bfcf73065cdf1513ee8c0"
COLUMN_PAGE_HTML = (
    '<html><head><title>北京您早_北京时间</title></head><body><script>'
    'columnData: {"jcpd":"btv_' + COLUMN_HASH + '_wonderful","zx":"news_' + COLUMN_HASH + '"}'
    "</script></body></html>"
)


def _infoflow_row(gid: str, title: str, pdate: int) -> dict[str, Any]:
    return {
        "gid": gid,
        "type": 3,
        "url": f"http://item.btime.com/{gid}",
        "open_url": f"http://item.btime.com/{gid}",
        "data": {"title": title, "pdate": str(pdate), "source": "北京您早", "duration": "03:26"},
    }


class ColumnResponse:
    def __init__(self, *, text: str = "", payload: Any = None) -> None:
        self.text = text
        self._payload = payload
        self.encoding = "utf-8"
        self.content = text.encode("utf-8")

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._payload


class ColumnSession:
    def __init__(self, lists: dict[str, list[dict[str, Any]]]) -> None:
        self.lists = lists
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> ColumnResponse:
        self.calls.append({"url": url, **kwargs})
        if url == http_btime.INFOFLOW_API_URL:
            rows = self.lists.get(kwargs["params"]["list_id"], [])
            return ColumnResponse(payload={"errno": 0, "data": {"list": rows}})
        return ColumnResponse(text=COLUMN_PAGE_HTML)


def test_btv_column_urls_become_prefixed_identifiers() -> None:
    full = http_btime.parse_uid_input("https://www.btime.com/btv/btvxw_bjnz")
    bare = http_btime.parse_uid_input("www.btime.com/btv/btvxw_bjxm/")

    assert (full.uid, full.profile_url) == ("btv:btvxw_bjnz", "https://www.btime.com/btv/btvxw_bjnz")
    assert (bare.uid, bare.profile_url) == ("btv:btvxw_bjxm", "https://www.btime.com/btv/btvxw_bjxm")
    assert http_btime.is_btv_identifier(full.uid)
    assert not http_btime.is_btv_identifier(http_btime.parse_uid_input("2874221").uid)
    assert http_btime.parse_btv_column("https://item.btime.com/btv/btvxw_bjnz") is None


def test_btv_day_list_ids_use_beijing_date_for_today_and_yesterday() -> None:
    # 2026-12-02 17:30 UTC is already 2026-12-03 in Beijing.
    now = datetime(2026, 12, 2, 17, 30, tzinfo=timezone.utc)

    assert http_btime._btv_day_list_ids(COLUMN_HASH, now) == [
        f"btv_{COLUMN_HASH}_s0_2026_1203",
        f"btv_{COLUMN_HASH}_s0_2026_1202",
    ]


def test_list_items_reads_btv_column_day_lists_and_skips_existing(monkeypatch: Any) -> None:
    now = datetime.now(http_btime.CHINA_TZ)
    today, yesterday = http_btime._btv_day_list_ids(COLUMN_HASH, now)
    session = ColumnSession(
        {
            today: [_infoflow_row("g1", "片段一", 1796262751), _infoflow_row("g2", "片段二", 1796262700)],
            yesterday: [_infoflow_row("g3", "片段三", 1796176000), _infoflow_row("g1", "重复", 1)],
        }
    )
    monkeypatch.setattr(http_btime, "_session", lambda: session)
    monkeypatch.delenv("BTIME_BTV_MAX_ITEMS_PER_RUN", raising=False)

    items = http_btime.list_items(
        entries=[http_btime.parse_uid_input("https://www.btime.com/btv/btvxw_bjnz")],
        existing_ids={"btime:g2"},
    )

    assert [item.gid for item in items] == ["g1", "g3"]
    assert items[0].url == "https://item.btime.com/g1"
    assert items[0].section == "北京时间"
    assert session.calls[0]["url"] == "https://www.btime.com/btv/btvxw_bjnz"
    flow_calls = [call for call in session.calls if call["url"] == http_btime.INFOFLOW_API_URL]
    assert [call["params"]["list_id"] for call in flow_calls] == [today, yesterday]
    assert flow_calls[0]["params"]["count"] == http_btime.BTV_INFOFLOW_COUNT


def test_btv_column_caps_new_items_per_run(monkeypatch: Any) -> None:
    now = datetime.now(http_btime.CHINA_TZ)
    today, yesterday = http_btime._btv_day_list_ids(COLUMN_HASH, now)
    session = ColumnSession(
        {
            today: [_infoflow_row(f"t{i}", f"今天{i}", 1796262751 - i) for i in range(3)],
            yesterday: [_infoflow_row("y0", "昨天", 1796176000)],
        }
    )
    monkeypatch.setattr(http_btime, "_session", lambda: session)
    monkeypatch.setenv("BTIME_BTV_MAX_ITEMS_PER_RUN", "2")

    items = http_btime.list_items(entries=[http_btime.parse_uid_input("btv:btvxw_bjnz")])

    assert [item.gid for item in items] == ["t0", "t1"]
    assert all(call["params"]["list_id"] != yesterday for call in session.calls if call.get("params"))


def test_column_page_without_clip_list_raises() -> None:
    import pytest

    with pytest.raises(RuntimeError):
        http_btime._parse_column_hash("<html>no column data</html>")


CLIP_PAGE_HTML = """
<html><head><title>北京六成多特殊学生在普通学校随班就读_北京时间</title></head><body>
<div class="seo_aritcle_content"><div class="article_content">
<h1>北京六成多特殊学生在普通学校随班就读</h1>
<article><p>北京六成多特殊学生在普通学校随班就读</p></article></div></div>
<script>
App.data = extend(App.data, {
  page_data: {"type":"video","streams":[],"gid":"25bkpmi2psm7nt7b2f5utfh8449","title":"北京六成多特殊学生在普通学校随班就读","content":[],"news_type":3,"video_length":206},
  topic_data: {"modules":[{"modules":[[{"data":{"gid":"25bkpmi2psm7nt7b2f5utfh8449","news_type":3,"content":[]}}]]}]}
});
</script></body></html>
"""


class DetailSession:
    def __init__(self, html_text: str) -> None:
        self.html_text = html_text
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> ColumnResponse:
        self.calls.append({"url": url, **kwargs})
        if url == http_btime.VIDEO_PLAY_API_URL:
            return ColumnResponse(
                payload={
                    "errno": 0,
                    "data": {
                        "video_stream": [
                            {"stream_url": "http://mp4.v.btime.com/vod/clip.mp4?time=1&sign=x"}
                        ]
                    },
                }
            )
        return ColumnResponse(text=self.html_text)


class FakeTranscriber:
    def __init__(self, text: str = "第一句话。第二句话。", *, max_seconds: int = 900, error: Any = None) -> None:
        self.text = text
        self.max_seconds = max_seconds
        self.error = error
        self.urls: list[str] = []

    def transcribe_url(self, url: str, *, session: Any = None) -> str:
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        return self.text


def test_video_detail_body_is_the_transcript(monkeypatch: Any) -> None:
    session = DetailSession(CLIP_PAGE_HTML)
    transcriber = FakeTranscriber()
    monkeypatch.setattr(http_btime, "_session", lambda: session)
    monkeypatch.setattr(http_btime.asr_sensevoice, "get_transcriber", lambda: transcriber)

    data = http_btime.fetch_detail("https://item.btime.com/25bkpmi2psm7nt7b2f5utfh8449")

    assert data["content_markdown"] == "【视频转写】\n\n第一句话。第二句话。"
    assert transcriber.urls == ["https://mp4.v.btime.com/vod/clip.mp4?time=1&sign=x"]
    play_call = session.calls[1]
    assert play_call["params"] == {"os_type": "h5", "id": "25bkpmi2psm7nt7b2f5utfh8449"}


def test_video_transcript_follows_embedded_text(monkeypatch: Any) -> None:
    html_text = VIDEO_DETAIL_HTML.replace(
        "topic_data:",
        'page_data: {"gid":"40kud0l2r4r8b5q870cf6p21lvv","news_type":3,"video_length":120},\n        topic_data:',
    )
    monkeypatch.setattr(http_btime, "_session", lambda: DetailSession(html_text))
    monkeypatch.setattr(http_btime.asr_sensevoice, "get_transcriber", lambda: FakeTranscriber("转写内容。"))

    data = http_btime.fetch_detail("https://item.btime.com/40kud0l2r4r8b5q870cf6p21lvv")

    assert data["content_markdown"].split("\n\n") == [
        "第一段正文，含 & 符号。",
        "第二段正文。",
        "【视频转写】",
        "转写内容。",
    ]


def test_transcript_marker_appears_once_before_all_paragraphs(monkeypatch: Any) -> None:
    long_transcript = "这是一句十个字的话。" * 40
    monkeypatch.setattr(http_btime, "_session", lambda: DetailSession(CLIP_PAGE_HTML))
    monkeypatch.setattr(
        http_btime.asr_sensevoice,
        "get_transcriber",
        lambda: FakeTranscriber(long_transcript),
    )

    data = http_btime.fetch_detail("https://item.btime.com/25bkpmi2psm7nt7b2f5utfh8449")

    paragraphs = data["content_markdown"].split("\n\n")
    assert paragraphs[0] == "【视频转写】"
    assert len(paragraphs) > 2
    assert data["content_markdown"].count("【视频转写】") == 1


def test_video_detail_without_transcriber_keeps_page_text(monkeypatch: Any) -> None:
    session = DetailSession(CLIP_PAGE_HTML)
    monkeypatch.setattr(http_btime, "_session", lambda: session)
    monkeypatch.setattr(http_btime.asr_sensevoice, "get_transcriber", lambda: None)

    data = http_btime.fetch_detail("https://item.btime.com/25bkpmi2psm7nt7b2f5utfh8449")

    assert data["content_markdown"] == http_btime._parse_detail_html(CLIP_PAGE_HTML, "x")["content_markdown"]
    assert "【视频转写】" not in data["content_markdown"]
    assert len(session.calls) == 1


def test_video_transcription_failure_keeps_page_text(monkeypatch: Any) -> None:
    monkeypatch.setattr(http_btime, "_session", lambda: DetailSession(CLIP_PAGE_HTML))
    monkeypatch.setattr(
        http_btime.asr_sensevoice,
        "get_transcriber",
        lambda: FakeTranscriber(error=RuntimeError("download failed")),
    )

    data = http_btime.fetch_detail("https://item.btime.com/25bkpmi2psm7nt7b2f5utfh8449")

    assert data["title"] == "北京六成多特殊学生在普通学校随班就读"
    assert "第一句话" not in data["content_markdown"]
    assert "【视频转写】" not in data["content_markdown"]


def test_overlong_video_is_not_transcribed(monkeypatch: Any) -> None:
    session = DetailSession(CLIP_PAGE_HTML)
    transcriber = FakeTranscriber(max_seconds=120)
    monkeypatch.setattr(http_btime, "_session", lambda: session)
    monkeypatch.setattr(http_btime.asr_sensevoice, "get_transcriber", lambda: transcriber)

    http_btime.fetch_detail("https://item.btime.com/25bkpmi2psm7nt7b2f5utfh8449")

    assert transcriber.urls == []
    assert len(session.calls) == 1


def test_text_article_never_touches_transcription(monkeypatch: Any) -> None:
    session = DetailSession(DETAIL_HTML)
    monkeypatch.setattr(http_btime, "_session", lambda: session)

    def boom() -> Any:
        raise AssertionError("text articles must not load the ASR model")

    monkeypatch.setattr(http_btime.asr_sensevoice, "get_transcriber", boom)

    data = http_btime.fetch_detail("http://item.btime.com/43r9knd9fc388q9qfgtr1q0k5i0")

    assert "视频稿的一句说明" in data["content_markdown"]
