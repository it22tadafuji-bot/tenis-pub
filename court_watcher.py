#!/usr/bin/env python3
"""東綾瀬公園 テニス（人工芝）の空き監視 → ntfy通知（GitHub Actions用）

環境変数 MODE:
  test  : 通知テストのみ
  debug : 画面の構造と読み取り結果をログに出す（通知はしない）
  watch : 新しく空いた枠があれば通知（既定）
"""
import calendar
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ===== 設定（ここを編集）=====
BASE_URL = "https://kouen.sports.metro.tokyo.lg.jp/web/"
PARKS = [                                  # 監視する公園（種目・時間帯は共通）
    "東綾瀬公園", "汐入公園", "日比谷公園", "猿江恩賜公園",
    "亀戸中央公園", "東白鬚公園", "光が丘公園",
]
SPORT = "テニス（人工芝）"
WEEKS = 8                                  # 見る週数の上限（通常は予約できる最終日で止まる）
RELEASE_DAY = 22                           # 毎月この日の0時に、翌月分の枠が開放される
ATTEMPTS = 3                               # うまくいかないとき、ページを開き直してやり直す回数
FAIL_ALERT = 4                             # 連続でこの回数失敗したら、ntfyで知らせる
WAIT_SEC = 60                              # サイトが遅いので、各段階で最大これだけ待つ
HOURS_OFFDAY = {9, 11, 13, 15, 17, 19}     # 土日祝に通知する開始時刻
HOURS_WEEKDAY = {19}                       # 平日に通知する開始時刻
NTFY_SERVER = "https://ntfy.sh"
# ==============================

STATE = Path("state/seen.json")
MODE = os.environ.get("MODE", "watch")


def norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s)


def notify(title: str, message: str, click: str = BASE_URL) -> None:
    body = json.dumps(
        {"topic": os.environ["NTFY_TOPIC"], "title": title, "message": message,
         "click": click, "priority": 4, "tags": ["tennis"]}
    ).encode("utf-8")
    req = urllib.request.Request(
        NTFY_SERVER, data=body, headers={"Content-Type": "application/json"}
    )
    urllib.request.urlopen(req, timeout=15).read()


def load_state() -> tuple:
    """(通知済みの枠, 連続失敗回数) を返す。"""
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return set(), 0
    if isinstance(d, list):
        return set(d), 0
    return set(d.get("seen", [])), int(d.get("fails", 0))


def save_state(seen: set, fails: int) -> None:
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps({"seen": sorted(seen), "fails": fails},
                                ensure_ascii=False), encoding="utf-8")


def pick_option(page, text: str) -> None:
    sel = page.locator("select:visible", has=page.locator("option", has_text=text)).first
    label = sel.locator("option", has_text=text).first.inner_text().strip()
    sel.select_option(label=label)


def selects_info(page) -> list:
    return page.evaluate("""() => [...document.querySelectorAll('select')].map(e =>
      `id=${e.id}|表示=${e.getClientRects().length > 0}|選択肢=${e.options.length}|` +
      [...e.options].slice(0, 6).map(o => o.text.trim()).join(','))""")


def wait_for_option(page, text: str, timeout: float = WAIT_SEC) -> None:
    """種目を選ぶと公園の選択肢が読み込まれるので、出るまで待つ。"""
    end = time.monotonic() + timeout
    nudged = False
    while time.monotonic() < end:
        sel = page.locator("select:visible", has=page.locator("option", has_text=text))
        if sel.count() > 0:
            return
        if not nudged and time.monotonic() > end - timeout + 20:
            nudged = True               # 20秒たっても出なければ、種目の選択をもう一度通知する
            page.locator("select:visible", has=page.locator("option", has_text=SPORT)) \
                .first.dispatch_event("change")
        page.wait_for_timeout(500)
    raise RuntimeError(f"「{text}」が選択肢に出ませんでした")


def search(page, park: str) -> None:
    pick_option(page, SPORT)
    wait_for_option(page, park)
    pick_option(page, park)
    btn = page.locator("button:visible").filter(has_text=re.compile(r"^\s*検索\s*$"))
    if btn.count() == 0:                # ボタン以外の部品の場合に備える
        btn = page.locator("*:visible").filter(has_text=re.compile(r"^\s*検索\s*$"))
    btn.first.click()
    wait_for_week(page)


def open_and_search(page, park: str) -> None:
    """トップを開いて検索する。失敗したらページを開き直して、数回までやり直す。"""
    last = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            page.goto(BASE_URL)
            page.wait_for_load_state("networkidle")
            search(page, park)
            return
        except Exception as e:
            last = e
            print(f"検索に失敗（{park} {attempt}/{ATTEMPTS}回目）: {e}")
            page.wait_for_timeout(2000)
    raise last


def week_text(page) -> str:
    text = norm(page.inner_text("body"))
    k = text.find("週表示")
    return text[k:] if k >= 0 else text


def week_rows(page) -> list:
    """週表示の表（左上が「時間帯」）を、行ごとのセル文字列のリストで返す。"""
    rows = page.evaluate("""() => {
      for (const t of document.querySelectorAll('table')) {
        if (t.getClientRects().length === 0) continue;      // 非表示の表は除く
        const rows = [...t.querySelectorAll('tr')].map(r =>
          [...r.querySelectorAll('th,td')].map(c => c.innerText.trim()));
        if (rows.length && rows[0].length && rows[0][0].includes('時間帯')) return rows;
      }
      return null;
    }""")
    if not rows:
        raise RuntimeError("週表示の表（時間帯）が見つかりません")
    return rows


def wait_for_week(page, timeout: float = WAIT_SEC) -> None:
    """週表示の表が出るまで待つ（ページの切り替え中のエラーは無視して再確認）。"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            week_rows(page)
            return
        except Exception:
            page.wait_for_timeout(500)
    raise RuntimeError("週表示の表が出ませんでした（時間切れ）")


def parse_week(rows: list, text: str) -> list:
    """[(日付, 曜日ラベル, 開始時刻, 空き面数)] を返す。空欄や×は0面。"""
    ym = re.search(r"(\d{4})年\s*(\d{1,2})月", text)
    if not ym:
        raise RuntimeError("週表示の年月が見つかりません")
    y, m = int(ym[1]), int(ym[2])

    days = []
    for c in rows[0][1:]:
        mm = re.match(r"(\d{1,2})\s*(.*)", norm(c).strip(), re.S)
        if mm:
            days.append((int(mm[1]), re.sub(r"\s+", "", mm[2])))
    if not days:
        raise RuntimeError("週表示の日付が読み取れません")

    dates, prev = [], 0
    for d, label in days:
        if d < prev:                     # 月をまたいだ
            m += 1
            if m > 12:
                y, m = y + 1, 1
        prev = d
        dates.append((date(y, m, d), label))

    cells = []
    for r in rows[1:]:
        hm = re.match(r"\s*(\d{1,2})\s*時", norm(r[0])) if r else None
        if not hm:
            continue
        hour = int(hm[1])
        for i, (d, label) in enumerate(dates, start=1):
            nums = re.findall(r"\d+", norm(r[i])) if i < len(r) else []
            cells.append((d, label, hour, int(nums[0]) if nums else 0))
    if not cells:
        raise RuntimeError("週表示の時間帯の行が読み取れません")
    return cells


def wanted(label: str, hour: int) -> bool:
    off = label in ("土", "日") or label.startswith("祝")
    return hour in (HOURS_OFFDAY if off else HOURS_WEEKDAY)


JST = timezone(timedelta(hours=9))


def horizon_end(today: date) -> date:
    """予約できる最後の日。22日以降は翌月末、21日までは当月末。"""
    y, m = today.year, today.month
    if today.day >= RELEASE_DAY:
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return date(y, m, calendar.monthrange(y, m)[1])


def collect(page, weeks: int) -> list:
    out = {}
    end = horizon_end(datetime.now(JST).date())
    for w in range(weeks):
        week = parse_week(week_rows(page), week_text(page))
        for cell in week:
            out[(cell[0], cell[2])] = cell
        if max(c[0] for c in week) >= end:      # 予約できる最終日まで読めた
            print(f"{w + 1}週分を読み取りました（予約できる最終日: {end}）")
            break
        if w < weeks - 1:
            nxt = page.locator("a:visible, button:visible, span:visible",
                               has_text=re.compile(r"^\s*次週"))
            if nxt.count() == 0:
                break
            before = week_rows(page)[0]
            nxt.first.click()
            for _ in range(40):
                page.wait_for_timeout(500)
                try:
                    if week_rows(page)[0] != before:
                        break
                except Exception:
                    pass
    return sorted(out.values())


def fmt(cell) -> str:
    d, label, hour, n = cell
    return f"{d.month}/{d.day}({label[0]}) {hour}-{hour + 2}時 空き{n}面"


def read_park(page, park: str, weeks: int, debug: bool) -> list:
    open_and_search(page, park)
    if debug:
        print(f"\n===== {park}: 検索後の週表示（先頭の表）=====")
        print(week_text(page)[:300])
        print(json.dumps(week_rows(page), ensure_ascii=False))
    return collect(page, weeks)


def record_failure(failed: list, keys: set, seen: set) -> None:
    """失敗した公園があれば、連続失敗回数を増やし、続いたら知らせる。"""
    _, prev = load_state()
    fails = prev + 1 if failed else 0
    kept = {k for k in seen if any(k.startswith(f"{park} ") for park in failed)}
    save_state(keys | kept, fails)
    if failed:
        print(f"読み取りに失敗した公園: {', '.join(failed)}（連続{fails}回目）")
        if fails == FAIL_ALERT:
            notify("【要確認】監視がうまく動いていません",
                   f"{fails}回続けて、{'・'.join(failed)}の空き状況を読み取れませんでした。"
                   "サイトの不調か、画面の変更かもしれません。")


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)
    if MODE == "test":
        notify("テスト通知", "ntfyの設定は正常です")
        print("通知を送信しました。スマホを確認してください。")
        return 0

    from playwright.sync_api import sync_playwright

    debug = MODE == "debug"
    results, failed = {}, []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(locale="ja-JP", viewport={"width": 390, "height": 844})
        page.set_default_timeout(WAIT_SEC * 1000)
        for park in PARKS:
            try:
                results[park] = read_park(page, park, 3 if debug else WEEKS, debug)
            except Exception as e:
                failed.append(park)
                print(f"エラー（{park}）: {e}", file=sys.stderr)
                try:
                    print("選択欄:", json.dumps(selects_info(page), ensure_ascii=False, indent=1))
                    print(week_text(page)[:600])
                except Exception:
                    pass
        browser.close()

    seen, _ = load_state()
    if not results:                      # 全部の公園で失敗
        if debug:
            return 1
        record_failure(failed, set(), seen)
        return 0

    targets = []                         # [(公園, 枠)]
    samples = []
    for park, cells in results.items():
        open_cells = [c for c in cells if c[3] > 0]
        tgt = [c for c in open_cells if wanted(c[1], c[2])]
        print(f"{datetime.now():%H:%M} {park}: 読み取り{len(cells)}枠 / 空き{len(open_cells)}枠 / 通知対象{len(tgt)}枠")
        if debug:
            print("  読み取った期間:", cells[0][0], "〜", cells[-1][0])
            print("  空き（全部）:", [fmt(c) for c in open_cells])
            print("  通知対象:", [fmt(c) for c in tgt])
            samples += [f"{park} {fmt(c)}" for c in open_cells[:2]]
        targets += [(park, c) for c in tgt]

    if debug:
        body = "\n".join(samples) or "（いまは空きなし）"
        notify("【確認用】読み取りに成功しました",
               f"{SPORT}\n成功: {'・'.join(results)}"
               + (f"\n失敗: {'・'.join(failed)}" if failed else "")
               + f"\n{body}")
        print("確認用の通知を送信しました")
        return 0

    keys = {f"{park} {c[0]} {c[2]}": (park, c) for park, c in targets}
    new = [pc for k, pc in keys.items() if k not in seen]
    if new:
        notify(f"{SPORT}に空き",
               "\n".join(f"{park} {fmt(c)}" for park, c in new[:12]))
        print(f"通知しました（新規{len(new)}枠）")
    record_failure(failed, set(keys), seen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
