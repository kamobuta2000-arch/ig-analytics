#!/usr/bin/env python3
"""
Instagram 解析ツール

やること:
  1. instagram-cli 互換コネクタで実データだけを取得する
     - insights-account        : アカウント全体（過去30日）
     - insights-media-list     : 投稿一覧（過去90日、Reels、Views順）
     - insights-media          : 投稿ごとの詳細（視聴者の国・年代・性別、
                                  スキップ率、平均視聴時間、いいね/保存率 等）
  2. 題材タグ（topics.json）と実績を突き合わせる
  3. 「取れない項目」を捏造せず明記した上で、推奨リスト付きの
     Markdown レポート + JSON を出す

使い方:
  python3 ig_analytics.py --username <アカウント名> [--media-limit 10]
                          [--out-dir <dir>]
  対象アカウントは --username（複数指定可）か、環境変数
  IG_ANALYTICS_USERNAMES（カンマ区切り）で指定する。デフォルト値は無い。
  python3 ig_analytics.py --diff [--runs-dir <dir>]
      保存済みスナップショット（analytics-runs/*/analytics.json）の最新2回分を
      比較する差分レポートだけを出す。データ取得は一切しない。

注意:
  - フォロワーの国別構成（Follower demographics）はフォロワー数が少ない
    アカウントでは Instagram が "No data" を返す。その場合はレポートに
    「取れない」と明記し、代わりに投稿ごとの「視聴者の国別構成」
    （Views の country 内訳、上位5か国）を集計する。両者は別物なので混ぜない。
  - 投稿後48時間未満の投稿は途中経過として、題材ランキングから除外する
    （途中経過を確定値と混ぜないためのルール）。
  - Views の country 内訳は上位5か国しか返らない。合計は100%にならない。
    国別集計は「Views数 × share」の重み付き推定として扱い、その旨を明記する。
  - official_name が false の指標は使わない。
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# データ取得は instagram-cli 互換のコネクタCLIに委ねる（環境依存の層）。
# 実行ファイルの場所が異なる環境では、環境変数 INSTAGRAM_CLI で差し替える。
CLI = os.environ.get("INSTAGRAM_CLI", "instagram-cli")
HERE = Path(__file__).resolve().parent
# 曜日・時間帯集計に使うタイムゾーン。環境変数 IG_ANALYTICS_TZ で変更可。
JST = ZoneInfo(os.environ.get("IG_ANALYTICS_TZ", "Asia/Tokyo"))
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]


def run_cli(args):
    """instagram-cli を1回呼び、JSONを返す。失敗したら例外。"""
    proc = subprocess.run([CLI] + args, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"instagram-cli {' '.join(args[:1])} failed: {proc.stderr.strip()[:300]}")
    return json.loads(proc.stdout)


def pct(s):
    if s is None:
        return None
    try:
        return float(str(s).replace("%", ""))
    except ValueError:
        return None


def parse_duration(v):
    """'20m 7s' / '5s' -> 秒数。数値ならそのまま。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    total = 0.0
    txt = str(v)
    if "m" in txt:
        try:
            total += float(txt.split("m")[0].strip()) * 60
            txt = txt.split("m", 1)[1]
        except ValueError:
            pass
    txt = txt.replace("s", "").strip()
    if txt:
        try:
            total += float(txt)
        except ValueError:
            pass
    return total


def load_topics():
    with open(HERE / "topics.json", encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg["topics"], cfg["features"]


def tag_text(text, rules):
    tags = []
    for rule in rules:
        if any(k.lower() in text.lower() for k in rule["keywords"]):
            tags.append(rule["tag"])
    return tags


HASHTAG_RE = re.compile(r"[#＃]([^\s#＃]+)")
HASHTAG_TRAILING = "、。，．・:：;；!！?？)）]］}｝\"'“”‘’"


def extract_hashtags(text):
    """キャプションから #タグ を抽出する（全角＃も対象、末尾の句読点は落とす）。"""
    tags = []
    for m in HASHTAG_RE.finditer(text or ""):
        tag = m.group(1).rstrip(HASHTAG_TRAILING)
        if tag and tag not in tags:
            tags.append(tag)
    return tags


def post_hashtags(post):
    """保存済みの hashtags があればそれを使い、無い旧データはタイトルから抽出する。"""
    if post.get("hashtags") is not None:
        return post["hashtags"]
    return extract_hashtags(post.get("title") or "")


def median_or_none(vals):
    vals = [v for v in vals if v is not None]
    return round(statistics.median(vals), 2) if vals else None


def jst_of(post):
    return datetime.fromisoformat(post["published_at"]).astimezone(JST)


def group_stats(posts, keys_of):
    """keys_of(post) -> [グループ名...] でグループ化し、中央値を集計する。"""
    groups = {}
    for p in posts:
        for k in keys_of(p):
            groups.setdefault(k, []).append(p)
    return [{
        "group": k,
        "n": len(ps),
        "median_views": median_or_none([p["views"] for p in ps]),
        "median_like_rate_pct": median_or_none([p["like_rate_pct"] for p in ps]),
        "median_skip_rate_pct": median_or_none([p["skip_rate_pct"] for p in ps]),
    } for k, ps in groups.items()]


def account_summary(data):
    out = {"username": data.get("username"), "period": data.get("period"), "metrics": {}, "unavailable": []}
    for m in data.get("metrics", []):
        if not m.get("official_name"):
            continue
        name = m["display_name"]
        if "status" in m and "value" not in m:
            out["unavailable"].append({"metric": name, "id": m["id"], "status": m["status"]})
        elif "value" in m:
            # 同名指標（Followers 等）は id で区別して残す
            key = name if name not in out["metrics"] else f"{name} ({m['id']})"
            entry = {"value": m["value"], "id": m["id"]}
            if m.get("breakdowns", {}).get("follower_status"):
                entry["follower_status"] = m["breakdowns"]["follower_status"]
            out["metrics"][key] = entry
    return out


def media_detail(data):
    d = {"media": data.get("media", {}), "metrics": {}}
    views_bd = {}
    for m in data.get("metrics", []):
        if not m.get("official_name"):
            continue
        if "value" in m:
            d["metrics"][m["id"]] = m["value"]
        if m["id"] == "views":
            bd = m.get("breakdowns", {})
            views_bd = {
                "country_top5": bd.get("country"),
                "age": bd.get("age"),
                "gender": bd.get("gender"),
                "view_source": bd.get("view_source"),
            }
    d["audience"] = views_bd
    return d


def analyze_account(bundle):
    """1アカウント分の集計。判定対象は48時間以上経過した投稿のみ（従来ルール）。"""
    mature = [p for p in bundle["posts"] if not p["interim_lt_48h"]]
    country_weight = {}
    for p in mature:
        for c in (p["audience"].get("country_top5") or []):
            share = pct(c.get("share"))
            if share is not None and p["views"]:
                country_weight[c["label"]] = country_weight.get(c["label"], 0) + p["views"] * share / 100
    total_w = sum(country_weight.values()) or 1
    country_agg = sorted(
        ({"country": k, "weighted_views": round(v, 1),
          "share_of_top5_weighted": round(v / total_w * 100, 1)}
         for k, v in country_weight.items()),
        key=lambda x: -x["weighted_views"])
    # 曜日・時間帯別（published_at を JST に換算）
    wd = {g["group"]: g for g in group_stats(mature, lambda p: [WEEKDAYS_JA[jst_of(p).weekday()]])}
    by_weekday = [wd[d] for d in WEEKDAYS_JA if d in wd]
    hr = {g["group"]: g for g in group_stats(mature, lambda p: [jst_of(p).hour])}
    by_hour = [hr[h] for h in sorted(hr)]
    # ハッシュタグ別（大文字小文字は同一タグとして寄せる）
    tag_display = {}
    def hashtag_keys(p):
        keys = []
        for t in post_hashtags(p):
            k = t.casefold()
            tag_display.setdefault(k, t)
            keys.append(k)
        return keys
    by_hashtag = sorted(group_stats(mature, hashtag_keys),
                        key=lambda g: (-g["n"], g["group"]))
    for g in by_hashtag:
        g["group"] = tag_display.get(g["group"], g["group"])
    return {
        "mature_posts": len(mature),
        "interim_posts": len(bundle["posts"]) - len(mature),
        "country_weighted_top": country_agg[:8],
        "median_like_rate_pct": median_or_none([p["like_rate_pct"] for p in mature]),
        "median_skip_rate_pct": median_or_none([p["skip_rate_pct"] for p in mature]),
        "total_saves_mature": sum(p["saves"] or 0 for p in mature),
        "best_by_like_rate": max(mature, key=lambda p: p["like_rate_pct"] or -1)["title"] if mature else None,
        "best_by_views": max(mature, key=lambda p: p["views"] or -1)["title"] if mature else None,
        "by_weekday": by_weekday,
        "by_hour": by_hour,
        "by_hashtag": by_hashtag,
    }


def metric_value(account, metric_id=None, key=None):
    """アカウント指標を id 優先・表示名フォールバックで取り出す。"""
    if metric_id:
        for e in account.get("metrics", {}).values():
            if e.get("id") == metric_id:
                return e.get("value")
    if key:
        e = account.get("metrics", {}).get(key)
        if e:
            return e.get("value")
    return None


def snapshot_stats(bundle):
    """差分比較用に、保存済みJSONだけから1スナップショットの要約を作る。"""
    mature = [p for p in bundle["posts"] if not p["interim_lt_48h"]]
    acct = bundle["account"]
    return {
        "followers": metric_value(acct, metric_id="followers_total", key="Followers"),
        "account_views_30d": metric_value(acct, key="Views"),
        "account_saves_30d": metric_value(acct, key="Saves"),
        "mature_posts": len(mature),
        "mature_views_sum": sum(p["views"] or 0 for p in mature),
        "median_like_rate_pct": median_or_none([p["like_rate_pct"] for p in mature]),
        "median_skip_rate_pct": median_or_none([p["skip_rate_pct"] for p in mature]),
        "median_save_rate_pct": median_or_none([p["save_rate_pct"] for p in mature]),
        "total_saves_mature": sum(p["saves"] or 0 for p in mature),
        "posts_by_link": {p["permalink"]: p for p in bundle["posts"] if p.get("permalink")},
    }


def fmt_delta(old, new):
    if old is None or new is None:
        return "比較不可"
    d = new - old
    if isinstance(d, float):
        d = round(d, 2)
    return f"+{d}" if d > 0 else (f"{d}" if d < 0 else "±0")


def render_diff(old_data, new_data, old_name, new_name):
    lines = [f"# Instagram解析 差分レポート（{old_name} → {new_name}）", "",
             f"- 前回取得: {old_data['retrieved_at']}",
             f"- 今回取得: {new_data['retrieved_at']}", ""]
    usernames = list(new_data["accounts"]) + [u for u in old_data["accounts"] if u not in new_data["accounts"]]
    for username in usernames:
        lines += [f"## @{username}", ""]
        if username not in old_data["accounts"] or username not in new_data["accounts"]:
            lines += ["- 片方のスナップショットにしか無いアカウントのため差分なし", ""]
            continue
        o = snapshot_stats(old_data["accounts"][username])
        n = snapshot_stats(new_data["accounts"][username])
        lines += ["| 指標 | 前回 | 今回 | 増減 |", "|---|---:|---:|---:|"]
        rows = [
            ("フォロワー数", o["followers"], n["followers"]),
            ("アカウントViews（過去30日・ローリング指標）", o["account_views_30d"], n["account_views_30d"]),
            ("アカウントSaves（過去30日・ローリング指標）", o["account_saves_30d"], n["account_saves_30d"]),
            ("判定対象の投稿数（48時間以上）", o["mature_posts"], n["mature_posts"]),
            ("判定対象のViews合計", o["mature_views_sum"], n["mature_views_sum"]),
            ("いいね率 中央値（%）", o["median_like_rate_pct"], n["median_like_rate_pct"]),
            ("スキップ率 中央値（%）", o["median_skip_rate_pct"], n["median_skip_rate_pct"]),
            ("保存率 中央値（%）", o["median_save_rate_pct"], n["median_save_rate_pct"]),
            ("保存 合計（判定対象）", o["total_saves_mature"], n["total_saves_mature"]),
        ]
        for label, ov, nv in rows:
            lines.append(f"| {label} | {ov} | {nv} | {fmt_delta(ov, nv)} |")
        # 投稿ごとの増分（両方にある投稿を permalink で突き合わせ）
        common = [k for k in n["posts_by_link"] if k in o["posts_by_link"]]
        lines += ["", "### 投稿ごとの増分（前回・今回の両方に取得できた投稿）",
                  "| 投稿 | Views 前回→今回 | Views増分 | Likes増分 | Saves増分 |",
                  "|---|---:|---:|---:|---:|"]
        for k in sorted(common, key=lambda k: -((n["posts_by_link"][k]["views"] or 0) - (o["posts_by_link"][k]["views"] or 0))):
            op, np_ = o["posts_by_link"][k], n["posts_by_link"][k]
            lines.append(
                f"| {np_['title']} | {op['views']} → {np_['views']} | "
                f"{fmt_delta(op['views'], np_['views'])} | {fmt_delta(op['likes'], np_['likes'])} | "
                f"{fmt_delta(op['saves'], np_['saves'])} |")
        new_posts = [p for k, p in n["posts_by_link"].items() if k not in o["posts_by_link"]]
        if new_posts:
            lines += ["", "### 今回が初取得の投稿"]
            for p in new_posts:
                lines.append(f"- {p['title']}（Views {p['views']}）")
        missing = [p for k, p in o["posts_by_link"].items() if k not in n["posts_by_link"]]
        if missing:
            lines += ["", "### 今回は取得範囲に入らなかった投稿（未確認）",
                      "取得対象の上限や並び順で外れた可能性があるため、減少・削除とは断定しない。"]
            for p in missing:
                lines.append(f"- {p['title']}（前回 Views {p['views']}）")
        lines.append("")
    lines += ["## 読み方の注意",
              "- アカウントViews／Savesは「過去30日」のローリング指標なので、増減は期間のずれを含む。純粋な増分は投稿ごとの表で見る。",
              "- 1回だけ取得から外れた投稿は「未確認」とし、アンフォローや減少と断定しない（follow-lens の差分設計の教訓）。"]
    return "\n".join(lines) + "\n"


def run_diff(runs_dir):
    """保存済みスナップショットの最新2回分で差分レポートを出す（取得はしない）。"""
    runs_dir = Path(runs_dir)
    snaps = []
    if runs_dir.is_dir():
        for d in sorted(runs_dir.iterdir()):
            f = d / "analytics.json"
            if d.is_dir() and f.exists():
                snaps.append((d.name, json.loads(f.read_text(encoding="utf-8"))))
    if len(snaps) < 2:
        print(f"スナップショットは {len(snaps)} 件のみです。差分には2件以上が必要で、通常実行のたびに貯まります。")
        return
    (old_name, old), (new_name, new) = snaps[-2], snaps[-1]
    report = render_diff(old, new, old_name, new_name)
    out = runs_dir / f"diff_{old_name}_vs_{new_name}.md"
    out.write_text(report, encoding="utf-8")
    print(f"OK: {out}")
    print(report)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--username", action="append",
                    help="対象アカウント（複数可）。必須。環境変数 IG_ANALYTICS_USERNAMES（カンマ区切り）でも指定できる")
    ap.add_argument("--media-limit", type=int, default=10,
                    help="詳細インサイトを取る投稿数（Views順の上位N件）")
    ap.add_argument("--out-dir", default="analytics-runs",
                    help="スナップショットの出力先（実行ごとに日時サブフォルダを作る）")
    ap.add_argument("--diff", action="store_true",
                    help="保存済みスナップショットの最新2回分で差分レポートを出す（データ取得はしない）")
    ap.add_argument("--runs-dir", default=None,
                    help="--diff の対象ディレクトリ（省略時は --out-dir と同じ）")
    args = ap.parse_args()
    if args.diff:
        run_diff(args.runs_dir or args.out_dir)
        return
    targets = args.username or [
        u.strip() for u in os.environ.get("IG_ANALYTICS_USERNAMES", "").split(",") if u.strip()
    ]
    if not targets:
        ap.error("--username で対象アカウントを指定してください"
                 "（環境変数 IG_ANALYTICS_USERNAMES でも指定できます）")

    topics, features = load_topics()
    accounts = {a["username"]: a["user_fbid"] for a in run_cli(["accounts"])["accounts"]}
    now = datetime.now(timezone.utc)
    stamp = now.astimezone().strftime("%Y%m%d-%H%M")
    out_dir = Path(args.out_dir) / stamp
    out_dir.mkdir(parents=True, exist_ok=True)

    all_data = {"retrieved_at": now.isoformat(), "accounts": {}}

    for username in targets:
        if username not in accounts:
            print(f"[skip] {username}: 連携アカウントに無い", file=sys.stderr)
            continue
        fbid = accounts[username]
        acct = account_summary(run_cli(
            ["insights-account", "--account-id", fbid, "--time-range", "last_30_days"]))
        listing = run_cli(
            ["insights-media-list", "--account-id", fbid, "--content-type", "reels",
             "--sort-by", "views", "--time-range", "last_90_days"])
        rows = listing.get("rows", [])

        posts = []
        for row in rows[: args.media_limit]:
            detail = media_detail(run_cli(
                ["insights-media", "--account-id", fbid, "--media-id", row["media_id"]]))
            caption = (row.get("unified_media") or {}).get("caption") or row.get("caption") or ""
            title = caption.split("\n")[0][:60]
            published = datetime.fromisoformat(row["published_at"])
            age_h = (now - published).total_seconds() / 3600
            dm = detail["metrics"]
            posts.append({
                "title": title,
                "permalink": row.get("permalink"),
                "published_at": row["published_at"],
                "age_hours": round(age_h, 1),
                "interim_lt_48h": age_h < 48,
                "topics": tag_text(caption, topics),
                "features": tag_text(caption, features),
                "hashtags": extract_hashtags(caption),
                "duration": detail["media"].get("duration"),
                "views": row["metrics"].get("views"),
                "likes": row["metrics"].get("likes"),
                "comments": row["metrics"].get("comments"),
                "reposts": row["metrics"].get("reposts"),
                "saves": dm.get("saves"),
                "avg_watch_time_sec": parse_duration(dm.get("avg_watch_time")),
                "skip_rate_pct": pct(dm.get("skip_rate")),
                "like_rate_pct": pct(dm.get("like_rate")),
                "save_rate_pct": pct(dm.get("save_rate")),
                "follows": dm.get("follows"),
                "audience": detail["audience"],
            })
        all_data["accounts"][username] = {"account": acct, "posts": posts}

    # ---- 集計（48時間以上経った投稿のみを判定対象にする） ----
    analysis = {u: analyze_account(b) for u, b in all_data["accounts"].items()}
    all_data["analysis"] = analysis

    json_path = out_dir / "analytics.json"
    json_path.write_text(json.dumps(all_data, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path = out_dir / "report.md"
    md_path.write_text(render_report(all_data), encoding="utf-8")
    print(f"OK: {json_path}")
    print(f"OK: {md_path}")


def render_report(data):
    lines = [f"# Instagram解析レポート（{data['retrieved_at'][:10]} 取得・実データのみ）", ""]
    for username, bundle in data["accounts"].items():
        a = bundle["account"]
        an = data["analysis"][username]
        lines += [f"## @{username}", ""]
        lines.append("### アカウント全体（過去30日）")
        for name, e in a["metrics"].items():
            lines.append(f"- {name}: {e['value']}")
        lines += ["", "### 取れなかった項目（捏造せず明記）"]
        for u in a["unavailable"]:
            lines.append(f"- {u['metric']}: {u['status']}")
        lines += ["", "### 投稿別（Views順・詳細インサイト取得分）",
                  "| 投稿 | Views | Likes | Saves | 平均視聴 | スキップ率 | いいね率 | 視聴者 上位国 | 48h未満 |",
                  "|---|---:|---:|---:|---:|---:|---:|---|---|"]
        for p in bundle["posts"]:
            countries = "、".join(
                f"{c['label']} {c['share']}" for c in (p["audience"].get("country_top5") or [])) or "取得不可"
            lines.append(
                f"| {p['title']} | {p['views']} | {p['likes']} | {p['saves']} | "
                f"{p['avg_watch_time_sec']}s | {p['skip_rate_pct']}% | {p['like_rate_pct']}% | "
                f"{countries} | {'途中経過' if p['interim_lt_48h'] else ''} |")
        lines += ["", "### 集計（48時間以上経過した投稿のみ）",
                  f"- 判定対象: {an['mature_posts']}本（途中経過 {an['interim_posts']}本を除外）",
                  f"- いいね率の中央値: {an['median_like_rate_pct']}% / スキップ率の中央値: {an['median_skip_rate_pct']}%. ",
                  f"- 保存の合計: {an['total_saves_mature']}",
                  f"- Views最大: {an['best_by_views']} / いいね率最大: {an['best_by_like_rate']}",
                  "- 視聴者の国別（Views×上位5か国シェアの重み付き推定。100%にはならない）:"]
        for c in an["country_weighted_top"]:
            lines.append(f"  - {c['country']}: 推定{ c['weighted_views']} views相当（上位5か国内シェア {c['share_of_top5_weighted']}%）")
        lines += ["", "### 投稿の曜日・時間帯別（JST換算・48時間以上経過した投稿のみ）",
                  "| 区分 | 本数 | Views中央値 | いいね率中央値 | スキップ率中央値 |",
                  "|---|---:|---:|---:|---:|"]
        for g in an["by_weekday"]:
            lines.append(f"| {g['group']}曜 | {g['n']} | {g['median_views']} | {g['median_like_rate_pct']}% | {g['median_skip_rate_pct']}% |")
        for g in an["by_hour"]:
            lines.append(f"| {g['group']}時台 | {g['n']} | {g['median_views']} | {g['median_like_rate_pct']}% | {g['median_skip_rate_pct']}% |")
        lines.append("- 本数が少ない間は「傾向」として読み、断定しない。フォロワーのアクティブ時間帯とは別物（あくまで投稿実績の集計）。")
        lines += ["", "### ハッシュタグ別（48時間以上経過した投稿のみ）",
                  "| ハッシュタグ | 本数 | Views中央値 | いいね率中央値 | スキップ率中央値 |",
                  "|---|---:|---:|---:|"]
        if an["by_hashtag"]:
            for g in an["by_hashtag"]:
                lines.append(f"| #{g['group']} | {g['n']} | {g['median_views']} | {g['median_like_rate_pct']}% | {g['median_skip_rate_pct']}% |")
        else:
            lines.append("| （ハッシュタグ付きの判定対象投稿なし） | 0 | - | - | - |")
            lines.append("- 旧スナップショットはキャプション1行目（タイトル）しか保存していないため、抽出できない場合がある。通常実行で取得したキャプションからは自動で貯まる。")
        lines.append("")
    lines += ["## 読み方の注意",
              "- フォロワーの国別構成と、投稿の視聴者の国別構成は別物。本レポートの国別は後者。",
              "- 投稿ごとに視聴者の国は大きく変わる。アカウント全体の国構成として断定しない。",
              "- Viewsは投稿が古いほど積み上がる。題材の良し悪しはViews単独でなく、いいね率・スキップ率・平均視聴時間とセットで見る。",
              "- 平均視聴時間が尺を大きく超える投稿はループ再生の可能性があり、そのまま比較しない。"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
