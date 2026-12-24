import os
import re
import io
import html
import hashlib
import json
import asyncio
import calendar
import logging
import statistics
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import discord
from discord import app_commands
from discord.ext import tasks
import pdfplumber
import requests
from datetime import datetime, timedelta, timezone, date, time as dtime
from dotenv import load_dotenv

# ===== 設定 =====
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))

# 翌日の献立を通知する時刻（JST）。.env で変更できる
NOTIFY_HOUR = int(os.getenv("NOTIFY_HOUR", "22"))
NOTIFY_MINUTE = int(os.getenv("NOTIFY_MINUTE", "0"))

# 好物（/favorite）の保存先
FAVORITES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "favorites.json")
MAX_FAVORITES_PER_USER = 20
MAX_FAVORITE_LENGTH = 30

# 通知の停止状態（/stop, /resume）の保存先
PAUSE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pause.json")

# 取得済みの月の献立の保存先（同じ月を何度も取得・解析しないため）
MENU_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "menu_cache.json")
MAX_CACHED_MONTHS = 12

# 日本標準時 (UTC+9)
JST = timezone(timedelta(hours=9))

# 献立 PDF の掲載ページ（学生寮の記事）と WordPress REST API
MENU_PAGE_URL = "https://www.kushiro-ct.ac.jp/2015/11/10/3512/"
MENU_POST_ID = 3512
WP_API_BASE = "https://www.kushiro-ct.ac.jp/wp-json/wp/v2"
UPLOAD_BASE_URL = "https://www.kushiro-ct.ac.jp/wordpress/wp-content/uploads/2015/11/"

HTTP_HEADERS = {"User-Agent": "food-bot/2.0 (Discord dormitory menu bot)"}

# ログ設定
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("food_bot")


# Discord Bot 設定
class FoodClient(discord.Client):
    async def setup_hook(self):
        # 再接続のたびに同期しないよう、起動時に 1 回だけ行う
        await tree.sync()
        logger.info("スラッシュコマンドを同期しました")


# スラッシュコマンドとチャンネル送信しか使わないので、ギルド情報以外のイベントは受け取らない
intents = discord.Intents(guilds=True)
client = FoodClient(intents=intents, max_messages=None)
tree = app_commands.CommandTree(client)


# ============================
#  PDF URL 構築 / ダウンロード
# ============================

def get_reiwa_year_and_month(target_date):
    """対象日から令和の年と月を返す。"""
    reiwa_year = target_date.year - 2018
    return reiwa_year, target_date.month


def build_pdf_url(target_date):
    """対象日の献立 PDF URL（優先候補）を生成"""
    return build_pdf_url_candidates(target_date)[0]


def build_pdf_url_candidates(target_date):
    """対象日の献立 PDF URL 候補を優先順で返す（ファイル名の推測。最後の手段）"""
    reiwa_year, month = get_reiwa_year_and_month(target_date)
    # 「R8年度」は年度表記なので 1〜3 月は前年の令和年になる
    fiscal_reiwa_year = reiwa_year - 1 if month <= 3 else reiwa_year

    # これまでに実際に使われたファイル名のパターン
    base_names = [
        f"R{reiwa_year}.{month}_ryokondate",
        f"R{reiwa_year}.{month}_ryoukondate",
        f"R{reiwa_year}.{month}_ryoukonndate",
        f"R{reiwa_year}.{month}_konndate",
        f"kondate{month}gatu",
        f"konndate{month}gatu",
        f"kondate_{target_date.year}{month:02d}",
        f"寮務提出用R{fiscal_reiwa_year}年度{month}月__献立表-",
        f"寮務提出用R{reiwa_year}年{month}月度__献立表-",
        f"寮務提出用R{reiwa_year}年{month}月度_献立表-",
        f"令和{fiscal_reiwa_year}年度{month}月__献立表",
    ]
    # 改訂版サフィックス（新しい改訂版を優先: -3, -2, -1, なし）
    suffixes = ["-3", "-2", "-1", ""]

    filenames = []
    for suffix in suffixes:
        for name in base_names:
            filenames.append(f"{name}{suffix}.pdf")

    urls = []
    for name in filenames:
        if re.search(r"[^\x00-\x7F]", name):
            urls.append(UPLOAD_BASE_URL + quote(name))
        else:
            urls.append(UPLOAD_BASE_URL + name)
    return urls


def parse_menu_page_links(page_html):
    """掲載ページの HTML から {(year, month): pdf_url} を返す。
    「令和N年度」の見出しの後に「M月のメニュー」のリンクが並ぶ構造を前提にする。
    同じ月が複数ある場合はページ上で先に出てくる（新しい）方を採用する。"""
    # 献立セクションより前にある「令和N年度」（寮のしおり等）を拾わないよう切り出す
    start = page_html.find("学生寮食堂の献立")
    if start >= 0:
        page_html = page_html[start:]

    token = re.compile(
        r"令和\s*(\d+|元)\s*年度"
        r"|<a\s[^>]*href=\"([^\"]+?\.pdf)\"[^>]*>(.*?)</a>",
        re.IGNORECASE | re.DOTALL,
    )
    links = {}
    fiscal_year = None  # 令和の年度
    for m in token.finditer(page_html):
        if m.group(1):
            fiscal_year = 1 if m.group(1) == "元" else int(m.group(1))
            continue
        if fiscal_year is None:
            continue
        # リンク文言は「11月のメニュー」「３月のメニュー」など（\d は全角数字にもマッチ）
        text = re.sub(r"<[^>]+>", "", m.group(3))
        mm = re.search(r"(\d{1,2})\s*月", text)
        if not mm or "メニュー" not in text:
            continue
        month = int(mm.group(1))
        if not 1 <= month <= 12:
            continue
        year = 2018 + fiscal_year + (1 if month <= 3 else 0)
        url = requests.utils.requote_uri(html.unescape(m.group(2)))
        links.setdefault((year, month), url)
    return links


# 掲載ページ / REST API の取得結果キャッシュ {キー: (取得時刻, 値)}
_remote_cache: dict[str, tuple[datetime, object]] = {}
_REMOTE_CACHE_TTL = timedelta(minutes=10)


def _cached_fetch(key, fetch):
    """fetch() の結果を一定時間キャッシュする。失敗時は古いキャッシュがあればそれを返す。"""
    cached = _remote_cache.get(key)
    now = datetime.now(JST)
    if cached and now - cached[0] < _REMOTE_CACHE_TTL:
        return cached[1]
    try:
        value = fetch()
    except (requests.RequestException, ValueError) as e:
        logger.warning("%s の取得に失敗しました: %s", key, e)
        return cached[1] if cached else None
    _remote_cache[key] = (now, value)
    return value


def _fetch_menu_page_links():
    resp = requests.get(MENU_PAGE_URL, headers=HTTP_HEADERS, timeout=10)
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return parse_menu_page_links(resp.text)


def find_pdf_url_on_page(year, month):
    """掲載ページのリンクから指定月の PDF URL を返す（無ければ None）"""
    links = _cached_fetch("掲載ページ", _fetch_menu_page_links) or {}
    return links.get((year, month))


def _fetch_post_pdf_attachments():
    """REST API で掲載記事に添付された PDF を [(アップロード日, url), ...] で返す"""
    resp = requests.get(
        f"{WP_API_BASE}/media",
        params={
            "parent": MENU_POST_ID,
            "mime_type": "application/pdf",
            "per_page": 30,
            "orderby": "date",
            "order": "desc",
            "_fields": "date,source_url",
        },
        headers=HTTP_HEADERS,
        timeout=10,
    )
    resp.raise_for_status()
    return [
        (datetime.fromisoformat(item["date"]).date(), requests.utils.requote_uri(item["source_url"]))
        for item in resp.json()
    ]


def find_pdf_urls_in_attachments(year, month):
    """掲載記事の添付 PDF のうち、指定月の献立の可能性があるものを新しい順に返す。
    ファイル名から月は判別できないため、アップロード日で絞り込み、中身の確認は呼び出し側に任せる。"""
    attachments = _cached_fetch("添付 PDF 一覧", _fetch_post_pdf_attachments) or []
    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    # 献立は前月末〜当月初旬に上がることが多い。改訂版は月中にも上がる
    window_start = first_day - timedelta(days=40)
    return [
        url for uploaded, url in attachments
        if window_start <= uploaded <= last_day
        and not re.search(r"だより|dayori|しおり|shiori|survey", url)
    ]


# 存在確認済み URL のキャッシュ {(year, month): (確認時刻, [url, ...])}
# 見つからなかった結果も記録し、毎回数十件の HEAD を送らないようにする
_existing_url_cache: dict[tuple[int, int], tuple[datetime, list[str]]] = {}
_EXISTING_URL_TTL = timedelta(minutes=10)


def _url_exists(url):
    """HEAD リクエストで URL が存在するか確認"""
    try:
        resp = requests.head(url, headers=HTTP_HEADERS, timeout=5, allow_redirects=True)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def _find_existing_pdf_urls(target_date):
    """全候補に並列で HEAD を送り、存在する PDF URL を優先順で返す。"""
    cache_key = (target_date.year, target_date.month)
    cached = _existing_url_cache.get(cache_key)
    if cached and datetime.now(JST) - cached[0] < _EXISTING_URL_TTL:
        return cached[1]

    candidates = build_pdf_url_candidates(target_date)
    with ThreadPoolExecutor(max_workers=16) as executor:
        exists = list(executor.map(_url_exists, candidates))
    urls = [url for url, ok in zip(candidates, exists) if ok]
    _existing_url_cache[cache_key] = (datetime.now(JST), urls)
    return urls


def iter_pdf_url_candidates(year, month):
    """指定月の献立 PDF URL の候補を信頼度の高い順に重複なしで返す。
    1. 掲載ページのリンク  2. 掲載記事の添付 PDF  3. ファイル名の推測
    ジェネレータなので、前の候補で見つかれば後ろの取得処理は走らない。"""

    def sources():
        url = find_pdf_url_on_page(year, month)
        if url:
            yield url
        yield from find_pdf_urls_in_attachments(year, month)
        yield from _find_existing_pdf_urls(date(year, month, 1))

    seen = set()
    for url in sources():
        if url not in seen:
            seen.add(url)
            yield url


def download_pdf(url):
    """PDF をダウンロードして BytesIO で返す"""
    resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
    resp.raise_for_status()
    return io.BytesIO(resp.content)


# ============================
#  PDF パース
# ============================
#
# 献立表は「列 = 日付、行 = 食事」の表。行は上から
#   日付ヘッダー / 朝食 / 栄養価 / 昼食 / 栄養価 / 夕食 (A 行・B 行・AB共通 行) / 栄養価
# の順に並ぶ。年度によってラベルの位置や行の分かれ方が変わるため、
# 「栄養価の行」を区切りとしてブロックに分け、ブロック内のラベル文字 (朝/昼/夕) で食事を判定する。
#
# セル内の改行には Excel の自動折り返しと手入力の改行が混ざっている。
# 自動折り返しの行はセルの右端までほぼ埋まるので、行の右側の余白（文字数換算）で区別する。

# 夕食の A/B 欄（折り返し設定のセル）: 余白がこの文字数以下なら次の行に続いている。
# 禁則処理で 1〜3 文字分の余白が残ることがあるため 4 文字分まで許容する。
_WRAP_GAP_MAIN = 4.0
# 朝食・昼食・共通欄（縮小表示のセル）: 行がセル幅いっぱいでも独立した料理のことが多いので、
# 余白がほぼ無く、かつ続きと分かる手がかりがある場合だけ連結する。
_WRAP_GAP_LIST = 1.5
_LIST_CONTINUATION_TAIL = "との＆・"
_KATAKANA_RE = re.compile(r"^[ァ-ヶー]")
_LIST_STANDALONE_SHORT = {"ご飯", "牛乳", "納豆", "白桃", "黄桃", "春巻", "餃子", "焼売", "豚汁", "麦飯", "麺", "桃", "梨", "柿"}

_DATE_RE = re.compile(r"(\d{1,2})\s*(?:月|/)\s*(\d{1,2})\s*日?")
_AB_LABEL_RE = re.compile(r"^([AB])(?:\s+|$|(?=【))")  # "A" / "A 料理名" / "A【大雪】"
_COMMON_LABEL = "AB共通メニュー"
_EVENT_RE = re.compile(r"誕生日|お祝い|クリスマス|パーティ|イベント|祭")
_NUTRITION_LABEL_RE = re.compile(r"^(栄養価|[AB]?ご飯[小中大])")
_NUTRITION_TEXT_RE = re.compile(r"Ｅ\s*Ｐ\s*Ｆ\s*Ｃ|kcal")
_NUMERIC_RE = re.compile(r"^[\d,.\s]+$")


def _extract_cell(page, bbox):
    """セルの行を [(テキスト, 右側余白の文字数), ...] で返す"""
    if bbox is None:
        return []
    x0, top, x1, bottom = bbox
    if x1 - x0 < 1 or bottom - top < 1:
        return []
    try:
        lines = page.crop(bbox).extract_text_lines(return_chars=True)
    except ValueError:
        return []
    cell = []
    for line in lines:
        text = line["text"].strip()
        if not text:
            continue
        chars = [c for c in line["chars"] if c["text"].strip()]
        char_w = statistics.median(c["width"] for c in chars) if chars else 0
        gap = ((x1 - x0) - (line["x1"] - line["x0"])) / char_w if char_w > 0 else float("inf")
        cell.append((text, gap))
    return cell


def _crop_or_self(page, bbox):
    """bbox で切り出す。範囲外などで切り出せない場合は元のページを返す"""
    try:
        return page.crop(bbox)
    except ValueError:
        return page


def extract_tables(page):
    """ページ内の表を [table][row][col] = セル行リスト の形で返す"""
    tables = []
    found = page.find_tables()
    if not found:
        return tables
    # crop は毎回ページ内の全オブジェクトを走査するので、文字だけに絞り、さらに行単位で切り出しておく
    chars_page = page.filter(lambda obj: obj.get("object_type") == "char")
    for table in found:
        table_page = _crop_or_self(chars_page, table.bbox)
        grid = []
        for row in table.rows:
            boxes = [bbox for bbox in row.cells if bbox]
            row_page = table_page
            if boxes:
                row_page = _crop_or_self(table_page, (
                    min(b[0] for b in boxes), min(b[1] for b in boxes),
                    max(b[2] for b in boxes), max(b[3] for b in boxes),
                ))
            grid.append([_extract_cell(row_page, bbox) for bbox in row.cells])
        if grid:
            tables.append(grid)
    return tables


def _cell_text(cell):
    return "\n".join(text for text, _ in cell)


def _cell_lines(cell, wrap_gap):
    """セルの行一覧を返す。右側余白が wrap_gap 文字以下の行は次の行と連結する。
    縦書き（1 文字ずつの行）は 1 行にまとめる。"""
    lines = []
    pending = False
    for text, gap in cell:
        if pending and lines:
            lines[-1] += text
        else:
            lines.append(text)
        pending = gap <= wrap_gap
    if len(lines) >= 2 and all(len(line) == 1 for line in lines):
        lines = ["".join(lines)]
    return lines


def _is_list_fragment(prev, prev_gap, text):
    """リスト欄で text が前の行 prev の折り返しの続きと見なせるか。
    prev がセル幅いっぱいで、text が単独の料理名とは思えない短い断片の場合だけ True"""
    if prev_gap > _WRAP_GAP_LIST:
        return False
    if len(text) <= 2 and text not in _LIST_STANDALONE_SHORT:
        return True
    # 「…トマトソー」+「スパスタ」のようにカタカナ語が途中で切れた場合
    return prev.endswith("ー") and len(text) <= 4 and bool(_KATAKANA_RE.match(text))


def _list_lines(cell):
    """朝食・昼食・共通欄の行一覧。折り返しと分かる行だけ連結し、ラベル行を除く"""
    lines = []
    pending = False
    prev_gap = float("inf")
    for text, gap in cell:
        if lines and (pending or _is_list_fragment(lines[-1], prev_gap, text)):
            lines[-1] += text
            pending = False
            continue
        lines.append(text)
        prev_gap = gap
        pending = gap <= _WRAP_GAP_LIST and text[-1] in _LIST_CONTINUATION_TAIL
    if len(lines) >= 2 and all(len(line) == 1 for line in lines):
        lines = ["".join(lines)]
    return [line for line in map(_strip_label, lines) if line]


def _strip_label(line):
    """行頭の "A" / "B" / "AB共通メニュー" ラベルを取り除く"""
    if line.startswith(_COMMON_LABEL):
        return line[len(_COMMON_LABEL):].strip()
    m = _AB_LABEL_RE.match(line)
    if m:
        return line[m.end():].strip()
    return line.strip()


def _join_dish(lines):
    """A/B 欄の複数行を 1 つの料理名にまとめる（手入力の改行は空白区切り）"""
    result = ""
    for line in lines:
        if not result:
            result = line
        elif result.endswith(("】", "）", ")")) or line.startswith("【"):
            result += line
        else:
            result += " " + line
    return result


def _row_label(row):
    return _cell_text(row[0]).replace("\n", "") if row and row[0] else ""


def _is_header_row(row):
    """日付ヘッダーの行か（データセルの半分以上が日付）"""
    cells = [c for c in row[1:] if c]
    if not cells:
        return False
    dated = sum(1 for c in cells if _DATE_RE.search(c[0][0]))
    return dated >= max(1, (len(cells) + 1) // 2)


def _is_nutrition_row(row):
    """栄養価（E/P/F/C や数値のみ）の行か"""
    label = _row_label(row)
    if re.search(r"[朝昼夕]", label):
        return False
    if _NUTRITION_LABEL_RE.match(label):
        return True
    texts = [_cell_text(c) for c in row[1:] if c]
    if not texts:
        return False
    nutrition = sum(1 for t in texts if _NUTRITION_TEXT_RE.search(t) or _NUMERIC_RE.match(t))
    return nutrition >= max(1, (len(texts) + 1) // 2)


def _date_columns(table):
    """ヘッダー行から {列番号: (月, 日)} を返す"""
    for row in table:
        if _is_header_row(row):
            columns = {}
            for j, cell in enumerate(row):
                if j == 0 or not cell:
                    continue
                m = _DATE_RE.search(cell[0][0])
                if m:
                    columns[j] = (int(m.group(1)), int(m.group(2)))
            return columns
    return {}


def _meal_blocks(table):
    """表を栄養価行・ヘッダー行で区切り、[(食事名, [行番号, ...]), ...] を返す"""
    blocks = []
    current = []

    def flush():
        if current:
            labels = "".join(_row_label(table[i]) for i in current)
            for ch, meal in (("朝", "朝食"), ("昼", "昼食"), ("夕", "夕食")):
                if ch in labels:
                    blocks.append((meal, list(current)))
                    break
        current.clear()

    for i, row in enumerate(table):
        if _is_header_row(row) or _is_nutrition_row(row):
            flush()
        else:
            current.append(i)
    flush()
    return blocks


def _dinner_row_roles(table, rows):
    """夕食ブロックの各行が A 行 / B 行 / 共通 行のどれかを判定する"""
    roles = []
    for i in rows:
        firsts = [c[0][0] for c in table[i][1:] if c]
        role = None
        if any(c.startswith(_COMMON_LABEL) for c in firsts):
            role = "共通"
        elif any(_AB_LABEL_RE.match(c) and c[0] == "B" for c in firsts):
            role = "B"
        elif any(_AB_LABEL_RE.match(c) and c[0] == "A" for c in firsts):
            role = "A"
        roles.append(role)
    # ラベルの無い行は直前の行の続き（先頭なら A 行）
    previous = "A"
    for k, role in enumerate(roles):
        if role is None:
            roles[k] = previous
        else:
            previous = role
    return roles


def _parse_dinner(role_cells):
    """夕食の各セルを (A食, B食, 共通, イベント名) に分類して返す
    戻り値: dict{"A": str|None, "B": str|None, "共通": str|None, "イベント": str|None}
    """
    a_lines, b_lines, common, event = [], [], [], None
    for role, cell in role_cells:
        if not cell:
            continue
        first = cell[0][0]
        label = None
        if first.startswith(_COMMON_LABEL):
            label = "共通"
        else:
            m = _AB_LABEL_RE.match(first)
            if m:
                label = m.group(1)

        if label == "共通" or (label is None and role == "共通"):
            common.extend(_list_lines(cell))
            continue

        lines = _cell_lines(cell, _WRAP_GAP_MAIN)
        lines[0] = _strip_label(lines[0])
        lines = [line for line in lines if line]
        if not lines:
            continue
        target = label or role
        if label is None and role == "A" and _EVENT_RE.search(lines[0]) and event is None:
            # 誕生日会などの特別メニュー: 1 行目がタイトル、残りは料理
            event = lines[0]
            common.extend(lines[1:])
        elif event is not None:
            # イベントの日は A/B の選択が無く、B 行の料理も全員共通
            common.extend(lines)
        elif target == "B":
            b_lines.extend(lines)
        else:
            a_lines.extend(lines)

    if event and not (a_lines or b_lines or common):
        # 「お祝いプレート」のように 1 行だけの場合はそれ自体が料理名
        a_lines, event = [event], None

    return {
        "A": _join_dish(a_lines) if a_lines else None,
        "B": _join_dish(b_lines) if b_lines else None,
        "共通": "\n".join(common) if common else None,
        "イベント": event,
    }


def _resolve_date(year_hint, month_hint, month, day):
    """ヘッダーの (月, 日) に、対象年月に最も近い年を補って date を返す"""
    anchor = date(year_hint, month_hint, 1)
    best = None
    for year in (year_hint - 1, year_hint, year_hint + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((d - anchor).days) < abs((best - anchor).days):
            best = d
    return best


def _parse_table(table, year_hint, month_hint):
    """表 1 つから {date: menu_dict} を返す"""
    columns = _date_columns(table)
    if not columns:
        return {}
    blocks = _meal_blocks(table)
    menus = {}
    for j, (month, day) in columns.items():
        d = _resolve_date(year_hint, month_hint, month, day)
        if d is None:
            continue
        menu = {}
        for meal, rows in blocks:
            if meal == "夕食":
                roles = _dinner_row_roles(table, rows)
                dinner = _parse_dinner([(role, table[i][j] if j < len(table[i]) else None) for role, i in zip(roles, rows)])
                if any(dinner[k] for k in ("A", "B", "共通")):
                    menu[meal] = dinner
            else:
                lines = []
                for i in rows:
                    if j < len(table[i]) and table[i][j]:
                        lines.extend(_list_lines(table[i][j]))
                if lines:
                    menu[meal] = "\n".join(lines)
        if menu:
            menus[d] = menu
    return menus


def extract_menus(pdf_bytes, year_hint, month_hint):
    """PDF に載っている全日分のメニューを {date: menu_dict} で返す。
    year_hint/month_hint は PDF がどの月のものかの目安（年の補完に使う）。"""
    menus = {}
    with pdfplumber.open(pdf_bytes) as pdf:
        for page in pdf.pages:
            # 日付の並んだページだけ表を解析する（給食だより等の無関係な PDF を早めに除外）
            text = page.extract_text() or ""
            if len(_DATE_RE.findall(text)) < 2:
                continue
            for table in extract_tables(page):
                menus.update(_parse_table(table, year_hint, month_hint))
    return menus


# ============================
#  メニュー取得 & フォーマット
# ============================

# 解析済み PDF のキャッシュ {url: {date: menu_dict}}
# 改訂版は別 URL (-2, -3, ...) で公開されるため、URL が同じなら中身も同じとみなす
_pdf_cache: dict[str, dict[date, dict]] = {}


# 取得済みの月の献立 {(year, month): (url, {date: menu_dict})}。ファイルにも保存し、再起動後も使う
_month_cache: dict[tuple[int, int], tuple[str, dict[date, dict]]] | None = None
# コマンドと先読みが別スレッドで同時に取得・保存しないようにする
_month_cache_lock = threading.Lock()


def _parser_version():
    """food.py の内容から決まる値。解析コードを更新したら保存済みの献立を使わず取得し直すために使う"""
    with open(os.path.abspath(__file__), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# 起動時のコードの値を使う（稼働中に food.py を書き換えても、古いコードの結果に新しい値を付けない）
_PARSER_VERSION = _parser_version()


def _load_month_cache():
    """保存済みの月ごとの献立を読み込む（使えない場合は空の dict）"""
    try:
        with open(MENU_CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if data["version"] != _PARSER_VERSION:
            return {}
        months = {}
        for key, entry in data["months"].items():
            year, month = map(int, key.split("-"))
            menus = {date.fromisoformat(d): menu for d, menu in entry["menus"].items()}
            months[(year, month)] = (entry["url"], menus)
        return months
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        logger.warning("献立キャッシュを読み込めないため取得し直します: %s", e)
        return {}


def _save_month_cache(months):
    data = {
        "version": _PARSER_VERSION,
        "months": {
            f"{year}-{month}": {"url": url, "menus": {d.isoformat(): menu for d, menu in menus.items()}}
            for (year, month), (url, menus) in months.items()
        },
    }
    tmp = MENU_CACHE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, MENU_CACHE_FILE)
    except OSError as e:
        logger.warning("献立キャッシュの保存に失敗しました: %s", e)


def _get_menus_from_url(url, year, month):
    """URL の PDF に載っている全メニューを返す（キャッシュ付き）"""
    if url not in _pdf_cache:
        pdf_bytes = download_pdf(url)
        _pdf_cache[url] = extract_menus(pdf_bytes, year, month)
        logger.info("PDF を解析しました: %s (%d 日分)", url, len(_pdf_cache[url]))
    return _pdf_cache[url]


def _resolve_month_pdf(year, month, refresh=False):
    """指定月の (PDF 全体のメニュー, url) を返す。取得済みの月は通信せず保存した内容を返す。
    refresh=True なら掲載ページを確認し、改訂版（別 URL）に差し替わっていれば取得し直す。"""
    global _month_cache
    key = (year, month)
    if not refresh and _month_cache and key in _month_cache:
        url, menus = _month_cache[key]
        return menus, url

    with _month_cache_lock:
        if _month_cache is None:
            _month_cache = _load_month_cache()
        cached = _month_cache.get(key)
        if cached and (not refresh or find_pdf_url_on_page(year, month) in (None, cached[0])):
            return cached[1], cached[0]
        try:
            menus, url = _fetch_month_pdf(year, month)
        except requests.HTTPError:
            if cached:
                return cached[1], cached[0]
            raise
        # 掲載ページで確認できたものだけ確定扱いにする（推測で見つけた PDF は別の月のものの可能性がある）
        if url == find_pdf_url_on_page(year, month):
            months = {k: v for k, v in _month_cache.items() if k != key}
            months[key] = (url, menus)
            _month_cache = dict(list(months.items())[-MAX_CACHED_MONTHS:])
            _save_month_cache(_month_cache)
        elif cached:
            return cached[1], cached[0]
        return menus, url


def _fetch_month_pdf(year, month):
    """指定月の献立が載っている PDF を探し、(PDF 全体のメニュー, url) を返す"""
    for url in iter_pdf_url_candidates(year, month):
        try:
            all_menus = _get_menus_from_url(url, year, month)
        except requests.HTTPError:
            continue
        except Exception as e:
            # 添付 PDF には献立以外（給食だより等）も混ざるため、壊れた PDF は飛ばす
            logger.warning("PDF の解析に失敗したためスキップ: %s (%s)", url, e)
            continue
        if any((d.year, d.month) == (year, month) for d in all_menus):
            return all_menus, url
    raise requests.HTTPError(f"{year}年{month}月の献立 PDF が見つかりません。")


def get_menus_for_month(year, month):
    """指定月の全メニューを ({date: menu_dict}, url) で返す"""
    all_menus, url = _resolve_month_pdf(year, month)
    menus = {d: m for d, m in all_menus.items() if (d.year, d.month) == (year, month)}
    return menus, url


def get_menu_for_date(target_date):
    """指定日のメニューを (menu_dict, url) で返す。
    PDF に載っていない日は空の dict を返す。月初・月末は隣の月の PDF にも載っていることがあるので、そちらも確認する。"""
    found_url = None
    try:
        all_menus, found_url = _resolve_month_pdf(target_date.year, target_date.month)
        if target_date in all_menus:
            return all_menus[target_date], found_url
    except requests.HTTPError:
        pass

    neighbors = []
    if target_date.day >= 24:
        neighbors.append((target_date.replace(day=1) + timedelta(days=32)).replace(day=1))
    if target_date.day <= 7:
        neighbors.append(target_date.replace(day=1) - timedelta(days=1))
    for neighbor in neighbors:
        try:
            all_menus, url = _resolve_month_pdf(neighbor.year, neighbor.month)
        except requests.HTTPError:
            continue
        if target_date in all_menus:
            return all_menus[target_date], url

    if found_url is None:
        raise requests.HTTPError(f"{target_date.year}年{target_date.month}月の献立 PDF が見つかりません。")
    return {}, found_url


def _normalize_for_search(text):
    """検索用に表記ゆれを吸収する（全角半角・大小文字・ひらがな→カタカナ）"""
    text = unicodedata.normalize("NFKC", text).lower()
    return "".join(
        chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c
        for c in text
    )


def _iter_menu_lines(menu):
    """メニュー dict から (食事ラベル, 料理名) を順に返す"""
    for meal in ["朝食", "昼食", "夕食"]:
        value = menu.get(meal)
        if not value:
            continue
        if isinstance(value, dict):
            # 夕食の A食/B食/共通
            for key in ["A", "B", "共通"]:
                if value.get(key):
                    label = f"{meal}({key})" if key != "共通" else meal
                    for line in value[key].split("\n"):
                        yield label, line
        else:
            for line in value.split("\n"):
                yield meal, line


def search_menus(menus, keyword):
    """キーワードを含む料理を [(date, 食事ラベル, 料理名), ...] で返す"""
    needle = _normalize_for_search(keyword)
    hits = []
    for d in sorted(menus):
        for label, line in _iter_menu_lines(menus[d]):
            if needle in _normalize_for_search(line):
                hits.append((d, label, line))
    return hits


WEEKDAY_NAMES = ["月", "火", "水", "木", "金", "土", "日"]
MEAL_EMOJI = {"朝食": "🌅", "昼食": "☀️", "夕食": "🌙"}
EMBED_COLOR = 0x00BFFF


def format_search_embeds(keyword, year, month, hits, url):
    """検索結果を Discord Embed のリストに整形。
    Embed の上限 (フィールド 25 個・合計 6000 文字) を超える分は次の Embed に送る。"""
    title = f"🔍 「{keyword}」の検索結果（{year}年{month}月）"

    if not hits:
        embed = discord.Embed(title=title, color=EMBED_COLOR, url=url)
        embed.description = "該当するメニューはありませんでした。"
        return [embed]

    # 日付ごとにまとめる
    by_date = {}
    for d, label, line in hits:
        by_date.setdefault(d, []).append(f"{MEAL_EMOJI.get(label[:2], '🍴')} {label}: {line}")

    # (フィールド名, 値) の一覧を作る。値が 1024 文字を超える日は複数フィールドに分割
    today = datetime.now(JST).date()
    fields = []
    for d in sorted(by_date):
        wd = WEEKDAY_NAMES[d.weekday()]
        mark = "（今日）" if d == today else ""
        name = f"{d.month}/{d.day}（{wd}）{mark}"
        chunk = []
        for line in by_date[d]:
            if chunk and len("\n".join(chunk + [line])) > 1024:
                fields.append((name, "\n".join(chunk)))
                name = f"{d.month}/{d.day}（続き）"
                chunk = []
            chunk.append(line[:1024])
        fields.append((name, "\n".join(chunk)))

    embed = discord.Embed(
        title=title, color=EMBED_COLOR, url=url,
        description=f"{len(by_date)} 日分ヒットしました。",
    )
    embeds = [embed]
    for name, value in fields:
        if len(embed.fields) >= 25 or len(embed) + len(name) + len(value) > 5800:
            embed = discord.Embed(title=f"{title}（続き）", color=EMBED_COLOR, url=url)
            embeds.append(embed)
        embed.add_field(name=name, value=value, inline=False)
    return embeds


def format_dinner(dinner):
    """夕食 dict を表示用テキストにする"""
    parts = []
    a_text = dinner.get("A")
    b_text = dinner.get("B")
    common_text = dinner.get("共通")
    event = dinner.get("イベント")
    if event:
        parts.append(f"🎉 **{event}**")
    if a_text and b_text:
        parts.append(f"**【A食】**\n{a_text}")
        parts.append(f"**【B食】**\n{b_text}")
    elif a_text or b_text:
        # A/B の選択が無い日（カレー・セットメニュー等）
        parts.append(f"**【メイン】**\n{a_text or b_text}")
    if common_text:
        if a_text or b_text:
            parts.append(f"**【共通】**\n{common_text}")
        else:
            parts.append(common_text)
    return "\n".join(parts)


def format_menu_embed(target_date, menu, url):
    """メニュー情報を Discord Embed に整形"""
    wd = WEEKDAY_NAMES[target_date.weekday()]
    title = f"🍽️ {target_date.year}年{target_date.month}月{target_date.day}日（{wd}）の献立"

    embed = discord.Embed(title=title, color=EMBED_COLOR, url=url)

    if not menu:
        embed.description = "⚠️ この日の献立は PDF に載っていません（閉寮日・未掲載の可能性があります）。"
        return embed

    for meal in ["朝食", "昼食", "夕食"]:
        if meal not in menu:
            continue
        value = menu[meal]
        if isinstance(value, dict):
            value = format_dinner(value)
        embed.add_field(
            name=f"{MEAL_EMOJI.get(meal, '🍴')} {meal}",
            value=(value or "情報なし")[:1024],
            inline=False,
        )

    return embed


def _flatten(text):
    """改行区切りの料理一覧を 1 行にまとめる"""
    return "、".join(line for line in text.split("\n") if line)


def format_menu_compact(menu):
    """1 日分の献立を 1 食 1 行の短い形式にする（/week 用）"""
    rows = []
    for meal in ["朝食", "昼食", "夕食"]:
        value = menu.get(meal)
        if not value:
            continue
        if isinstance(value, dict):
            parts = []
            if value.get("イベント"):
                parts.append(f"🎉{value['イベント']}")
            a_text, b_text = value.get("A"), value.get("B")
            if a_text and b_text:
                parts.append(f"**A** {_flatten(a_text)}")
                parts.append(f"**B** {_flatten(b_text)}")
            elif a_text or b_text:
                parts.append(_flatten(a_text or b_text))
            if value.get("共通"):
                parts.append(_flatten(value["共通"]))
            text = " ／ ".join(parts)
        else:
            text = _flatten(value)
        if text:
            rows.append(f"{MEAL_EMOJI.get(meal, '🍴')} {text}")
    return "\n".join(rows)


def get_menus_for_range(start, days):
    """start から days 日分の献立を ([(date, menu_dict), ...], url) で返す。
    PDF が見つからない日は空の dict。1 日も PDF が見つからなければ HTTPError。"""
    results = []
    first_url = None
    for offset in range(days):
        d = start + timedelta(days=offset)
        try:
            menu, url = get_menu_for_date(d)
        except requests.HTTPError:
            menu, url = {}, None
        first_url = first_url or url
        results.append((d, menu))
    if first_url is None:
        raise requests.HTTPError(f"{start.year}年{start.month}月の献立 PDF が見つかりません。")
    return results, first_url


def format_week_embed(day_menus, url, today=None):
    """複数日分の献立を 1 つの Embed にまとめる"""
    if today is None:
        today = datetime.now(JST).date()
    first, last = day_menus[0][0], day_menus[-1][0]
    embed = discord.Embed(
        title=f"🗓️ {first.month}/{first.day}〜{last.month}/{last.day} の献立",
        color=EMBED_COLOR,
        url=url,
    )
    # Embed 全体は 6000 文字までなので、1 日あたりの長さを抑える
    limit = min(1024, 5400 // max(len(day_menus), 1))
    for d, menu in day_menus:
        mark = "（今日）" if d == today else ""
        value = format_menu_compact(menu) if menu else "―（掲載なし）"
        if len(value) > limit:
            value = value[: limit - 1] + "…"
        embed.add_field(
            name=f"{d.month}/{d.day}（{WEEKDAY_NAMES[d.weekday()]}）{mark}",
            value=value,
            inline=False,
        )
    embed.set_footer(text="1 日分を詳しく見るには /menu 日付")
    return embed


# ============================
#  好物（/favorite）
# ============================

def load_favorites():
    """好物の登録内容を {ユーザー ID(str): [キーワード, ...]} で返す"""
    try:
        with open(FAVORITES_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.warning("好物データの読み込みに失敗しました: %s", e)
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(uid): [str(k) for k in kws] for uid, kws in data.items() if isinstance(kws, list)}


def save_favorites(favorites):
    """好物の登録内容を保存する（書き込み途中で落ちても壊れないよう、一時ファイル経由で置き換える）"""
    tmp = FAVORITES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(favorites, f, ensure_ascii=False, indent=2)
    os.replace(tmp, FAVORITES_FILE)


def find_favorite_hits(menu, favorites):
    """献立に含まれる好物を {ユーザー ID: [(キーワード, 食事ラベル, 料理名), ...]} で返す。
    同じキーワードは最初にヒットした料理だけを載せる。"""
    lines = [(label, line, _normalize_for_search(line)) for label, line in _iter_menu_lines(menu)]
    hits = {}
    for uid, keywords in favorites.items():
        for keyword in keywords:
            needle = _normalize_for_search(keyword)
            if not needle:
                continue
            for label, line, normalized in lines:
                if needle in normalized:
                    hits.setdefault(uid, []).append((keyword, label, line))
                    break
    return hits


def format_favorite_notice(hits):
    """好物のヒットをメンション付きのメッセージにする（2000 文字以内）"""
    rows = ["🔔 **明日は好物が出ます！**"]
    for uid, items in hits.items():
        detail = "、".join(f"{keyword}（{label}: {line}）" for keyword, label, line in items)
        rows.append(f"<@{uid}> {detail}")
    text = "\n".join(rows)
    return text if len(text) <= 2000 else text[:1999] + "…"


# ============================
#  通知の停止 / 再開（/stop, /resume）
# ============================

def load_pause(today):
    """通知の停止状態を (停止中か, 再開日 or None) で返す。再開日を迎えていれば停止中とみなさない"""
    try:
        with open(PAUSE_FILE, encoding="utf-8") as f:
            resume_on = json.load(f)["resume_on"]
        if resume_on is not None:
            resume_on = date.fromisoformat(resume_on)
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError, KeyError, TypeError) as e:
        logger.warning("停止状態を読み込めないため、停止していないものとして扱います: %s", e)
        return False, None
    if resume_on is not None and resume_on <= today:
        return False, None
    return True, resume_on


def save_pause(resume_on):
    """通知を停止中にする（resume_on=None なら /resume するまで無期限）"""
    tmp = PAUSE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"resume_on": resume_on.isoformat() if resume_on else None}, f)
    os.replace(tmp, PAUSE_FILE)


def clear_pause():
    """通知の停止を解除する"""
    try:
        os.remove(PAUSE_FILE)
    except FileNotFoundError:
        pass


def _format_day(d):
    return f"{d.month}/{d.day}（{WEEKDAY_NAMES[d.weekday()]}）"


def format_next_notify(now, resume_on=None):
    """次に通知する日時と、そのとき届く献立の日付を文章にする"""
    day = now.date()
    if now.time() >= dtime(NOTIFY_HOUR, NOTIFY_MINUTE):
        day += timedelta(days=1)
    if resume_on:
        day = max(day, resume_on)
    menu_day = day + timedelta(days=1)
    return f"{_format_day(day)} {NOTIFY_HOUR}:{NOTIFY_MINUTE:02d}（{_format_day(menu_day)}の献立）"


def suggest_resume_dates(current, today):
    """再開日の候補を最大 25 件（Discord の上限）返す。未入力なら明日から順に、入力中ならそれで始まる日付を返す"""
    typed = unicodedata.normalize("NFKC", current).strip()
    exact = parse_date_input(typed, today) if typed else None
    days = [exact] if exact and exact > today else []
    prefix = typed.replace("月", "/").replace("-", "/").rstrip("日")
    for offset in range(1, 366):
        d = today + timedelta(days=offset)
        if d not in days and f"{d.month}/{d.day}".startswith(prefix):
            days.append(d)
    return days[:25]


# ============================
#  Bot イベント / タスク
# ============================

@client.event
async def on_ready():
    logger.info("%s としてログインしました", client.user)
    if not daily_menu_notify.is_running():
        daily_menu_notify.start()
        asyncio.create_task(warm_menu_cache())


async def warm_menu_cache():
    """今月・来月の献立を先読みしてキャッシュしておく（初回コマンドの高速化）"""
    today = datetime.now(JST).date()
    next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    for d in (today, next_month):
        try:
            await asyncio.to_thread(_resolve_month_pdf, d.year, d.month, refresh=True)
        except Exception as e:
            logger.info("%d年%d月の献立の先読みをスキップ: %s", d.year, d.month, e)


@tasks.loop(time=dtime(hour=NOTIFY_HOUR, minute=NOTIFY_MINUTE, tzinfo=JST))
async def daily_menu_notify():
    """毎日決まった時刻（既定は JST 22:00）に翌日の献立を通知"""
    channel = client.get_channel(CHANNEL_ID)
    if not channel:
        logger.error("チャンネル ID %s が見つかりません", CHANNEL_ID)
        return

    tomorrow = datetime.now(JST).date() + timedelta(days=1)
    try:
        # 改訂版が出ていないか、1 日 1 回ここで確認する
        await asyncio.to_thread(_resolve_month_pdf, tomorrow.year, tomorrow.month, refresh=True)
    except Exception as e:
        logger.warning("献立の更新確認に失敗しました: %s", e)
    # 停止中もコマンドは使えるので、上の更新確認は続けて送信だけを止める
    paused, resume_on = load_pause(datetime.now(JST).date())
    if paused:
        logger.info("通知は停止中のため送信しません（再開日: %s）", resume_on or "未定")
        return
    try:
        menu, url = await asyncio.to_thread(get_menu_for_date, tomorrow)
        embed = format_menu_embed(tomorrow, menu, url)
        await channel.send(embed=embed)
        logger.info("翌日 (%s) の献立を送信しました", tomorrow)
        # 好物が出る人にメンションで知らせる
        hits = find_favorite_hits(menu, load_favorites()) if menu else {}
        if hits:
            await channel.send(format_favorite_notice(hits))
    except requests.HTTPError as e:
        logger.warning("翌日 (%s) の献立 PDF が見つかりません: %s", tomorrow, e)
        await channel.send(f"⚠️ 献立 PDF の取得に失敗しました（{e}）\n掲載ページ: {MENU_PAGE_URL}")
    except Exception:
        logger.exception("献立通知でエラーが発生しました")
        await channel.send("⚠️ 献立の取得中にエラーが発生しました。")


@daily_menu_notify.before_loop
async def before_daily_menu_notify():
    await client.wait_until_ready()


# ============================
#  日付パース
# ============================

def _closest_year_date(month, day, today):
    """月日だけの指定に、今日に最も近い年を補う（12 月に「1/5」と言えば来年 1 月）"""
    best = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((d - today).days) < abs((best - today).days):
            best = d
    return best


def parse_date_input(date_str, today=None):
    """日付文字列をパースする。
    対応形式: 今日/明日/明後日/昨日, DD, MM/DD, MM-DD, MM月DD日, YYYY/MM/DD, YYYY-MM-DD
    月日だけの場合は今日に最も近い年を補完する。
    戻り値: date or None
    """
    if today is None:
        today = datetime.now(JST).date()
    s = unicodedata.normalize("NFKC", date_str).strip()

    relative = {"今日": 0, "きょう": 0, "明日": 1, "あした": 1, "明後日": 2, "あさって": 2, "昨日": -1, "きのう": -1}
    if s in relative:
        return today + timedelta(days=relative[s])

    # DD or DD日（今月）
    m = re.fullmatch(r"(\d{1,2})日?", s)
    if m:
        try:
            return date(today.year, today.month, int(m.group(1)))
        except ValueError:
            return None

    # MM/DD, MM-DD, MM月DD日
    m = re.fullmatch(r"(\d{1,2})\s*[/\-月]\s*(\d{1,2})\s*日?", s)
    if m:
        return _closest_year_date(int(m.group(1)), int(m.group(2)), today)

    # YYYY/MM/DD, YYYY-MM-DD, YYYY年MM月DD日
    m = re.fullmatch(r"(\d{4})\s*[/\-年]\s*(\d{1,2})\s*[/\-月]\s*(\d{1,2})\s*日?", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def resolve_search_month(month, today=None):
    """検索対象の (年, 月) を決める。来月より先の月を指定したら去年の分とみなす（12 月の「1 月」は来年）"""
    if today is None:
        today = datetime.now(JST).date()
    if month is None:
        return today.year, today.month
    year = today.year
    if today.month == 12 and month == 1:
        # 12 月に「1 月」と言えば来年の 1 月（来月）
        year += 1
    elif month > today.month + 1:
        year -= 1
    return year, month


# ============================
#  スラッシュコマンド
# ============================

async def _send_menu(interaction, target):
    """指定日の献立を取得して返信する（/menu, /tomorrow 共通）"""
    await interaction.response.defer()
    try:
        menu, url = await asyncio.to_thread(get_menu_for_date, target)
        embed = format_menu_embed(target, menu, url)
        await interaction.followup.send(embed=embed)
    except requests.HTTPError:
        await interaction.followup.send(
            f"⚠️ {target.year}年{target.month}月の献立 PDF が見つかりません。\n掲載ページ: {MENU_PAGE_URL}"
        )
    except Exception as e:
        logger.exception("献立コマンドでエラー")
        await interaction.followup.send(f"⚠️ エラーが発生しました: {e}")


@tree.command(name="menu", description="指定日の献立を表示（省略で今日）")
@app_commands.describe(date_str="日付 (例: 4/1, 4-1, 4月1日, 明日, 2026/04/01)。省略すると今日。")
async def cmd_menu(interaction: discord.Interaction, date_str: str = None):
    if date_str:
        target = parse_date_input(date_str)
        if target is None:
            await interaction.response.send_message(
                "⚠️ 日付形式が不正です。`4/1` `4-1` `4月1日` `明日` `2026/04/01` のように指定してください。",
                ephemeral=True,
            )
            return
    else:
        target = datetime.now(JST).date()
    await _send_menu(interaction, target)


@tree.command(name="tomorrow", description="明日の献立を表示")
async def cmd_tomorrow(interaction: discord.Interaction):
    await _send_menu(interaction, datetime.now(JST).date() + timedelta(days=1))


@tree.command(name="search", description="キーワードで献立を検索（例: カレー）")
@app_commands.describe(
    keyword="検索する料理名の一部 (例: カレー, 唐揚げ)",
    month="検索する月 (1〜12)。省略すると今月。",
)
async def cmd_search(
    interaction: discord.Interaction,
    keyword: str,
    month: app_commands.Range[int, 1, 12] = None,
):
    year, month = resolve_search_month(month)

    await interaction.response.defer()
    try:
        # 月全体の PDF 解析は時間がかかるため別スレッドで実行
        menus, url = await asyncio.to_thread(get_menus_for_month, year, month)
        hits = search_menus(menus, keyword)
        # ヒットが 1 日分だけならその日の献立全体を表示する
        hit_dates = {d for d, _, _ in hits}
        if len(hit_dates) == 1:
            d = hit_dates.pop()
            embed = format_menu_embed(d, menus[d], url)
            embed.set_footer(text=f"🔍 「{keyword}」の検索結果: この日のみヒット")
            await interaction.followup.send(embed=embed)
            return
        # 1 メッセージの Embed 合計は 6000 文字までなので 1 件ずつ送る
        for embed in format_search_embeds(keyword, year, month, hits, url):
            await interaction.followup.send(embed=embed)
    except requests.HTTPError:
        await interaction.followup.send(f"⚠️ {year}年{month}月の献立 PDF が見つかりません。")
    except Exception as e:
        logger.exception("/search コマンドでエラー")
        await interaction.followup.send(f"⚠️ エラーが発生しました: {e}")


@tree.command(name="week", description="1 週間分の献立をまとめて表示（省略で今日から）")
@app_commands.describe(date_str="開始日 (例: 4/1, 明日, 2026/04/01)。省略すると今日から 7 日分。")
async def cmd_week(interaction: discord.Interaction, date_str: str = None):
    if date_str:
        start = parse_date_input(date_str)
        if start is None:
            await interaction.response.send_message(
                "⚠️ 日付形式が不正です。`4/1` `4-1` `4月1日` `明日` `2026/04/01` のように指定してください。",
                ephemeral=True,
            )
            return
    else:
        start = datetime.now(JST).date()

    await interaction.response.defer()
    try:
        day_menus, url = await asyncio.to_thread(get_menus_for_range, start, 7)
        await interaction.followup.send(embed=format_week_embed(day_menus, url))
    except requests.HTTPError:
        await interaction.followup.send(
            f"⚠️ {start.year}年{start.month}月の献立 PDF が見つかりません。\n掲載ページ: {MENU_PAGE_URL}"
        )
    except Exception as e:
        logger.exception("/week コマンドでエラー")
        await interaction.followup.send(f"⚠️ エラーが発生しました: {e}")


favorite_group = app_commands.Group(name="favorite", description="好物を登録すると、前日の通知でメンションします")


@favorite_group.command(name="add", description="好物を登録する（例: カレー）")
@app_commands.describe(keyword="料理名の一部 (例: カレー, 唐揚げ)")
async def cmd_favorite_add(interaction: discord.Interaction, keyword: app_commands.Range[str, 1, MAX_FAVORITE_LENGTH]):
    keyword = keyword.strip()
    if not _normalize_for_search(keyword):
        await interaction.response.send_message("⚠️ キーワードを入力してください。", ephemeral=True)
        return
    favorites = load_favorites()
    mine = favorites.setdefault(str(interaction.user.id), [])
    if any(_normalize_for_search(k) == _normalize_for_search(keyword) for k in mine):
        await interaction.response.send_message(f"⚠️ 「{keyword}」は既に登録されています。", ephemeral=True)
        return
    if len(mine) >= MAX_FAVORITES_PER_USER:
        await interaction.response.send_message(
            f"⚠️ 登録できるのは {MAX_FAVORITES_PER_USER} 個までです。`/favorite remove` で減らしてください。",
            ephemeral=True,
        )
        return
    mine.append(keyword)
    try:
        save_favorites(favorites)
    except OSError as e:
        logger.exception("好物データの保存に失敗")
        await interaction.response.send_message(f"⚠️ 保存に失敗しました: {e}", ephemeral=True)
        return
    await interaction.response.send_message(
        f"✅ 「{keyword}」を好物に登録しました。翌日の献立に出るときにメンションでお知らせします。",
        ephemeral=True,
    )


@favorite_group.command(name="remove", description="好物の登録を解除する")
@app_commands.describe(keyword="解除するキーワード")
async def cmd_favorite_remove(interaction: discord.Interaction, keyword: str):
    favorites = load_favorites()
    uid = str(interaction.user.id)
    mine = favorites.get(uid, [])
    target = _normalize_for_search(keyword.strip())
    remaining = [k for k in mine if _normalize_for_search(k) != target]
    if len(remaining) == len(mine):
        await interaction.response.send_message(f"⚠️ 「{keyword}」は登録されていません。", ephemeral=True)
        return
    if remaining:
        favorites[uid] = remaining
    else:
        favorites.pop(uid, None)
    try:
        save_favorites(favorites)
    except OSError as e:
        logger.exception("好物データの保存に失敗")
        await interaction.response.send_message(f"⚠️ 保存に失敗しました: {e}", ephemeral=True)
        return
    await interaction.response.send_message(f"🗑️ 「{keyword}」の登録を解除しました。", ephemeral=True)


@cmd_favorite_remove.autocomplete("keyword")
async def favorite_remove_autocomplete(interaction: discord.Interaction, current: str):
    mine = load_favorites().get(str(interaction.user.id), [])
    needle = _normalize_for_search(current)
    return [
        app_commands.Choice(name=k, value=k)
        for k in mine if needle in _normalize_for_search(k)
    ][:25]


@favorite_group.command(name="list", description="登録している好物を表示する")
async def cmd_favorite_list(interaction: discord.Interaction):
    mine = load_favorites().get(str(interaction.user.id), [])
    if not mine:
        await interaction.response.send_message(
            "📭 好物は登録されていません。`/favorite add カレー` のように登録してください。", ephemeral=True
        )
        return
    await interaction.response.send_message(
        "⭐ 登録している好物\n" + "\n".join(f"・{k}" for k in mine), ephemeral=True
    )


tree.add_command(favorite_group)


@tree.command(name="stop", description="毎日の献立通知を停止する（再開日を選べます）")
@app_commands.describe(resume_date="通知を再開する日 (例: 1/8, 2027/01/08)。省略すると /resume するまで停止。")
@app_commands.guild_only()
async def cmd_stop(interaction: discord.Interaction, resume_date: str = None):
    now = datetime.now(JST)
    resume_on = None
    if resume_date:
        resume_on = parse_date_input(resume_date, now.date())
        if resume_on is None:
            await interaction.response.send_message(
                "⚠️ 日付形式が不正です。候補から選ぶか、`1/8` `1月8日` `2027/01/08` のように指定してください。",
                ephemeral=True,
            )
            return
        if resume_on <= now.date():
            await interaction.response.send_message(
                f"⚠️ 再開日（{resume_on:%Y/%m/%d}）は明日以降の日付を指定してください。すぐに再開するには `/resume` を使ってください。",
                ephemeral=True,
            )
            return
    try:
        save_pause(resume_on)
    except OSError as e:
        logger.exception("停止状態の保存に失敗")
        await interaction.response.send_message(f"⚠️ 保存に失敗しました: {e}", ephemeral=True)
        return
    logger.info("通知を停止しました（再開日: %s）", resume_on or "未定")
    if resume_on:
        text = (
            f"⏸️ 毎日の献立通知を停止しました。\n再開日: **{resume_on.year}/{_format_day(resume_on)}**\n"
            f"再開後の最初の通知: {format_next_notify(now, resume_on)}\n"
            "すぐに再開するには `/resume`、再開日を変えるにはもう一度 `/stop` を使ってください。"
        )
    else:
        text = "⏸️ 毎日の献立通知を停止しました。\n再開日: **未定**（`/resume` で再開するまで停止します）"
    await interaction.response.send_message(text)


@cmd_stop.autocomplete("resume_date")
async def stop_resume_date_autocomplete(interaction: discord.Interaction, current: str):
    today = datetime.now(JST).date()
    return [
        app_commands.Choice(name=f"{_format_day(d)} {(d - today).days}日後", value=f"{d:%Y/%m/%d}")
        for d in suggest_resume_dates(current, today)
    ]


@tree.command(name="resume", description="停止中の献立通知を今すぐ再開する")
@app_commands.guild_only()
async def cmd_resume(interaction: discord.Interaction):
    now = datetime.now(JST)
    paused, _ = load_pause(now.date())
    if not paused:
        await interaction.response.send_message(
            f"ℹ️ 通知は停止していません。次の通知: {format_next_notify(now)}", ephemeral=True
        )
        return
    try:
        clear_pause()
    except OSError as e:
        logger.exception("停止状態の解除に失敗")
        await interaction.response.send_message(f"⚠️ 再開に失敗しました: {e}", ephemeral=True)
        return
    logger.info("通知を再開しました")
    await interaction.response.send_message(f"▶️ 毎日の献立通知を再開しました。\n次の通知: {format_next_notify(now)}")


def _debug_report(target):
    """指定日を含む PDF の解析状況をテキストで返す（/debug 用、別スレッドで実行）"""
    try:
        _, url = _resolve_month_pdf(target.year, target.month)
    except requests.HTTPError:
        # 解析できる PDF が無い場合も生データを見られるよう、最有力候補を表示する
        url = find_pdf_url_on_page(target.year, target.month) or build_pdf_url(target)

    lines = [f"📄 PDF URL: {url}"]
    try:
        pdf_bytes = download_pdf(url)
    except requests.HTTPError as e:
        lines.append(f"⚠️ PDF の取得に失敗: {e}")
        return "\n".join(lines)

    with pdfplumber.open(pdf_bytes) as pdf:
        for page_num, page in enumerate(pdf.pages, 1):
            tables = extract_tables(page)
            lines.append(f"**ページ {page_num}**: テーブル {len(tables)} 個")
            for t_idx, table in enumerate(tables):
                columns = _date_columns(table)
                col = next((j for j, (m, d) in columns.items() if (m, d) == (target.month, target.day)), None)
                blocks = _meal_blocks(table)
                summary = ", ".join(f"{meal}={rows}" for meal, rows in blocks)
                lines.append(f"テーブル {t_idx + 1}: {len(table)} 行, 日付列={list(columns.values())}, ブロック: {summary}")
                if col is None:
                    continue
                body = []
                for i, row in enumerate(table):
                    cell = row[col] if col < len(row) else None
                    text = " | ".join(f"{t}({gap:.1f})" for t, gap in cell) if cell else ""
                    body.append(f"r{i:02d} [{_row_label(row)[:6]:6}] {text}")
                lines.append("```\n" + "\n".join(body) + "\n```")
    return "\n".join(lines)


@tree.command(name="debug", description="PDF の解析状況を表示（デバッグ用）")
@app_commands.describe(date_str="日付 (例: 4/6, 4-1, 2026/04/01)。省略すると今日。")
async def cmd_debug(interaction: discord.Interaction, date_str: str = None):
    if date_str:
        target = parse_date_input(date_str)
        if target is None:
            await interaction.response.send_message("⚠️ 日付形式が不正です。", ephemeral=True)
            return
    else:
        target = datetime.now(JST).date()

    await interaction.response.defer()
    try:
        report = await asyncio.to_thread(_debug_report, target)
    except Exception as e:
        logger.exception("/debug コマンドでエラー")
        await interaction.followup.send(f"⚠️ エラーが発生しました: {e}")
        return

    # 2000 文字制限に合わせて分割して送る（コードブロックの途中で切れないよう行単位）
    chunk = ""
    for line in report.split("\n"):
        if len(chunk) + len(line) + 1 > 1900:
            await interaction.followup.send(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await interaction.followup.send(chunk)


# ============================
#  起動
# ============================

if __name__ == "__main__":
    if not TOKEN:
        logger.error("DISCORD_TOKEN が設定されていません。.env を確認してください。")
    else:
        # discord.py 側のログハンドラを無効にし、上の basicConfig に一本化する（二重出力防止）
        client.run(TOKEN, log_handler=None)
