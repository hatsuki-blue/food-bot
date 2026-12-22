"""food.py のうち、ネットワークや Discord に触らない部分のテスト"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import food  # noqa: E402

MENU = {
    "朝食": "ご飯\n味噌汁\n納豆",
    "昼食": "醤油ラーメン\n春巻",
    "夕食": {"A": "チキン南蛮", "B": "鯖の味噌煮", "共通": "ご飯\nサラダ", "イベント": None},
}
CURRY = {"夕食": {"A": "ポークカレー", "B": None, "共通": "福神漬", "イベント": None}}


def test_format_menu_compact():
    text = food.format_menu_compact(MENU)
    assert text.split("\n") == [
        "🌅 ご飯、味噌汁、納豆",
        "☀️ 醤油ラーメン、春巻",
        "🌙 **A** チキン南蛮 ／ **B** 鯖の味噌煮 ／ ご飯、サラダ",
    ]
    assert food.format_menu_compact(CURRY) == "🌙 ポークカレー ／ 福神漬"
    assert food.format_menu_compact({}) == ""


def test_format_week_embed_stays_within_limits():
    long_menu = {"朝食": "\n".join(["とても長い料理名のメニュー"] * 200)}
    days = [(date(2026, 11, 16 + i), long_menu if i % 2 else {}) for i in range(7)]
    embed = food.format_week_embed(days, "https://example.com/a.pdf", today=date(2026, 11, 16))
    assert len(embed.fields) == 7
    assert len(embed) <= 6000
    assert all(len(f.value) <= 1024 for f in embed.fields)
    assert embed.fields[0].name == "11/16（月）（今日）"
    assert embed.fields[0].value == "―（掲載なし）"


def test_find_favorite_hits():
    favorites = {"1": ["かれー", "ラーメン"], "2": ["唐揚げ"], "3": ["ｶﾚｰ"]}
    hits = food.find_favorite_hits(CURRY, favorites)
    assert hits == {
        "1": [("かれー", "夕食(A)", "ポークカレー")],
        "3": [("ｶﾚｰ", "夕食(A)", "ポークカレー")],
    }
    notice = food.format_favorite_notice(hits)
    assert "<@1>" in notice and "<@3>" in notice and "<@2>" not in notice
    assert len(notice) <= 2000


def test_favorites_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(food, "FAVORITES_FILE", str(tmp_path / "favorites.json"))
    assert food.load_favorites() == {}
    food.save_favorites({"1": ["カレー"]})
    assert food.load_favorites() == {"1": ["カレー"]}
    (tmp_path / "favorites.json").write_text("{broken", encoding="utf-8")
    assert food.load_favorites() == {}


def test_get_menus_for_range(monkeypatch):
    import requests

    def fake(d):
        if d.day == 17:
            raise requests.HTTPError("no pdf")
        return ({"朝食": "パン"} if d.day == 16 else {}), "https://example.com/a.pdf"

    monkeypatch.setattr(food, "get_menu_for_date", fake)
    days, url = food.get_menus_for_range(date(2026, 11, 16), 3)
    assert url == "https://example.com/a.pdf"
    assert [m for _, m in days] == [{"朝食": "パン"}, {}, {}]


def test_resolve_search_month():
    assert food.resolve_search_month(None, date(2026, 11, 16)) == (2026, 11)
    assert food.resolve_search_month(12, date(2026, 11, 16)) == (2026, 12)
    assert food.resolve_search_month(3, date(2026, 2, 1)) == (2026, 3)
    assert food.resolve_search_month(10, date(2026, 2, 1)) == (2025, 10)
    assert food.resolve_search_month(1, date(2026, 12, 20)) == (2027, 1)
    assert food.resolve_search_month(11, date(2026, 12, 20)) == (2026, 11)


def test_parse_date_input():
    today = date(2026, 12, 30)
    assert food.parse_date_input("明日", today) == date(2026, 12, 31)
    assert food.parse_date_input("1/5", today) == date(2027, 1, 5)
    assert food.parse_date_input("2026/04/01", today) == date(2026, 4, 1)
    assert food.parse_date_input("abc", today) is None


def _setup_month_cache(tmp_path, monkeypatch, page):
    """page["url"] を掲載ページのリンクとみなし、PDF を取得した URL の一覧を返す"""
    fetched = []

    def fake_fetch(url, year, month):
        fetched.append(url)
        return {date(year, month, 1): {"朝食": url}}

    monkeypatch.setattr(food, "MENU_CACHE_FILE", str(tmp_path / "menu_cache.json"))
    monkeypatch.setattr(food, "_month_cache", None)
    monkeypatch.setattr(food, "find_pdf_url_on_page", lambda y, m: page["url"])
    monkeypatch.setattr(food, "iter_pdf_url_candidates", lambda y, m: iter([page["url"] or "guess.pdf"]))
    monkeypatch.setattr(food, "_get_menus_from_url", fake_fetch)
    return fetched


def test_month_is_fetched_once_until_revised(tmp_path, monkeypatch):
    page = {"url": "a.pdf"}
    fetched = _setup_month_cache(tmp_path, monkeypatch, page)
    expected = ({date(2026, 12, 1): {"朝食": "a.pdf"}}, "a.pdf")
    assert food._resolve_month_pdf(2026, 12) == expected
    food._month_cache = None  # 再起動してもファイルから読む
    assert food._resolve_month_pdf(2026, 12) == expected
    assert food._resolve_month_pdf(2026, 12, refresh=True) == expected
    assert fetched == ["a.pdf"]
    # 掲載ページに繋がらないときは保存分を使い続ける
    page["url"] = None
    assert food._resolve_month_pdf(2026, 12, refresh=True) == expected
    # 改訂版は refresh のときだけ取りに行く
    page["url"] = "a-1.pdf"
    assert food._resolve_month_pdf(2026, 12) == expected
    assert food._resolve_month_pdf(2026, 12, refresh=True)[1] == "a-1.pdf"
    assert food._resolve_month_pdf(2026, 12)[1] == "a-1.pdf"
    assert fetched == ["a.pdf", "a-1.pdf"]


def test_month_cache_ignores_guesses_and_bad_files(tmp_path, monkeypatch):
    page = {"url": None}
    _setup_month_cache(tmp_path, monkeypatch, page)
    assert food._resolve_month_pdf(2026, 12)[1] == "guess.pdf"
    assert food._month_cache == {}  # 推測で見つけた PDF は確定扱いにしない
    for content in ("{broken", "[]", '{"version": "old", "months": {}}'):
        (tmp_path / "menu_cache.json").write_text(content, encoding="utf-8")
        assert food._load_month_cache() == {}
