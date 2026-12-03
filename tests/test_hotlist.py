import httpx
import pytest

from weibo_hot_hub.hotlist import HotlistLoginError, fetch_hotlist, parse_hotlist, parse_public_hotlist


def test_parse_upstream_hotlist_shape() -> None:
    source = '''
    <table><tbody>
      <tr><td class="td-01 ranktop">1</td><td class="td-02">
        <a href="/weibo?q=%23%E6%B5%8B%E8%AF%95%E8%AF%9D%E9%A2%98%23&Refer=top">测试话题</a>
        <span>123456</span></td><td class="td-03"><i>新</i></td></tr>
      <tr><td class="td-01">2</td><td class="td-02">
        <a href="/weibo?q=%23%E7%AC%AC%E4%BA%8C%23">第二</a></td><td class="td-03"></td></tr>
    </tbody></table>
    '''
    topics = parse_hotlist(source)
    assert topics[0].rank == 1
    assert topics[0].query == "#测试话题#"
    assert topics[0].heat == 123456
    assert topics[0].label == "新"
    assert topics[1].heat is None


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        ("<script>$CONFIG['islogin'] = '0';</script>", "pc_hotlist_reports_logged_out"),
        ("<script>$CONFIG['islogin'] = '1';</script>", "pc_logged_in_hotlist_rows_missing"),
        ("<title>Unexpected page</title>", "pc_hotlist_no_rows_or_login_marker"),
    ],
)
def test_pc_hotlist_reports_distinct_safe_failure_reasons(page, reason):
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, text=page))
    with httpx.Client(transport=transport) as http, pytest.raises(HotlistLoginError, match=reason):
        fetch_hotlist(http)


def test_public_hotlist_keeps_pinned_and_ranked_topics_and_skips_ads():
    topics = parse_public_hotlist({
        "ok": 1,
        "data": {
            "hotgov": {"word": "#置顶#"},
            "realtime": [
                {"word": "第二", "word_scheme": "#第二#", "num": 0, "realpos": 2},
                {"word": "广告", "realpos": 0},
                {"word": "第一", "num": 210, "label_name": "热", "realpos": 1},
            ],
        },
    })
    assert [topic.title for topic in topics] == ["置顶", "第一", "第二"]
    assert topics[1].query == "#第一#"
    assert topics[1].label == "热"
    assert topics[2].rank == 2
    assert topics[2].heat == 0

