"""Compare publicly visible storefront and Instagram data."""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import requests
from bs4 import BeautifulSoup

BASE = "https://i-bloom.shop"
IG_USER = "ibloom_squishy_official_japan"
IG = f"https://www.instagram.com/{IG_USER}/"
STATE = Path("state.json")
SHOP_LOCK = threading.Lock()
SHOP_NEXT_REQUEST = 0.0


def get(url):
    global SHOP_NEXT_REQUEST
    shop = urlsplit(url).hostname == "i-bloom.shop"
    for attempt in range(3):
        if shop:
            with SHOP_LOCK:
                time.sleep(max(0, SHOP_NEXT_REQUEST - time.monotonic()))
                SHOP_NEXT_REQUEST = time.monotonic() + 0.55
        try:
            response = requests.get(url, timeout=(8, 18))
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 2:
                raise
            time.sleep(attempt + 1)
            continue
        if response.status_code in {429, 502, 503, 504} and attempt < 2:
            retry = response.headers.get("Retry-After", "")
            delay = min(int(retry), 30) if retry.isdecimal() else 3 * (attempt + 1)
            if shop:
                with SHOP_LOCK:
                    SHOP_NEXT_REQUEST = max(SHOP_NEXT_REQUEST, time.monotonic() + delay)
            else:
                time.sleep(delay)
            continue
        response.raise_for_status()
        return response


        return items

    html = get(IG + "embed/").text
    matches = re.finditer(r'"contextJSON"\s*:\s*("(?:[^"\\]|\\.)*")', html)
    for match in matches:
        context = json.loads(json.loads(match[1])).get("context", {})
        if context.get("username") != IG_USER:
            continue
        items = {}
        for record in context.get("graphql_media", []):
            media = record["shortcode_media"]
            code = media["shortcode"]
            stamp = media["taken_at_timestamp"]
            if not re.fullmatch(r"[\w-]+", code) or type(stamp) is not int or stamp <= 0:
                raise ValueError("Instagram投稿の形式が不正です")
            edges = media.get("edge_media_to_caption", {}).get("edges", [])
            caption = clean(edges[0]["node"]["text"]) if edges else ""
            kind = "reel" if media.get("is_video") else "p"
            items[code] = stamp, caption, f"https://www.instagram.com/{kind}/{code}/"
        if items:
            return items
    raise ValueError("公式埋め込みから投稿を取得できません")


def product_changes(before, after):
    for key, product in after.items():
        title, url = product["title"][:155], product["url"]
        if key not in before:
            yield f"新商品｜{title}\n{url}"
            continue
        old = before[key]
        changes = []
        if any(old[field] != product[field] for field in ("title", "text")):
            changes.append("商品名・説明を更新")
        if old["images"] != product["images"]:
            changes.append("商品画像を更新")
        if changes:
            yield f"{title}｜{'、'.join(changes)}\n{url}"
        for variant_id, variant in product["variants"].items():
            previous = old["variants"].get(variant_id)
            name = variant["title"][:120]
            variant_url = f"{url}?variant={variant_id}"
            if previous is None:
                yield f"バリエーション追加｜{title} / {name}\n{variant_url}"
                continue
            if variant["available"] != previous["available"]:
                status = "再入荷" if variant["available"] else "売り切れ"
                yield f"{status}｜{title} / {name}\n{variant_url}"
            if variant["price"] != previous["price"]:
                yield f"価格変更｜{title} / {name}｜¥{previous['price']} → ¥{variant['price']}\n{variant_url}"
            elif variant["compare_at_price"] != previous["compare_at_price"]:
                yield (f"通常価格表示変更｜{title} / {name}｜"
                       f"{previous['compare_at_price'] or '表示なし'} → {variant['compare_at_price'] or '表示なし'}\n{variant_url}")


def checkpoint(state):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(STATE)
    if os.environ.get("PERSIST_STATE") == "true":
        subprocess.run(["git", "add", str(STATE)], check=True)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], check=False).returncode == 1:
            subprocess.run(["git", "commit", "-m", "Update monitoring state"], check=True)
            subprocess.run(["git", "push", "origin", "HEAD:main"], check=True)


def notify(message):
    hook = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not re.fullmatch(r"https://(?:discord\.com|discordapp\.com)/api/webhooks/\d+/[\w-]+", hook):
        raise RuntimeError("有効な DISCORD_WEBHOOK_URL の設定が必要です")
    try:
        for attempt in range(3):
            response = requests.post(hook, params={"wait": "true"},
                                     json={"content": message, "allowed_mentions": {"parse": []}},
                                     timeout=(8, 18), allow_redirects=False)
            if response.status_code == 429 and attempt < 2:
                time.sleep(min(float(response.json()["retry_after"]), 10))
                continue
            if response.status_code != 200 or not response.json().get("id"):
                raise RuntimeError(f"Discordの送信確認に失敗 (HTTP {response.status_code})")
            return
    except (requests.RequestException, ValueError, KeyError):
        raise RuntimeError("Discord通信エラー") from None


def deliver(state):
    while state["outbox"]:
        batch = []
        for message in state["outbox"]:
            if len("\n\n".join(batch + [message]).encode("utf-16-le")) // 2 > 1850:
                break
            batch.append(message)
        if not batch:
            raise RuntimeError("通知がDiscordの文字数上限を超えています")
        notify("🔔 iBLOOM 更新検知\n" + "\n\n".join(batch))
        del state["outbox"][:len(batch)]
        checkpoint(state)
        print(f"Discord送信済み: {len(batch)} 件")


def scan(state):
    errors = []
    messages = []
    try:
        expected, urls = sitemap()
    except (ValueError, requests.RequestException, ET.ParseError) as exc:
        print(f"::warning::サイトマップ取得失敗 ({type(exc).__name__})")
        errors.append("サイトマップ")
    else:
        try:
            products = catalog(expected)
            if "products" in state:
                messages.extend(product_changes(state["products"], products))
            state["products"] = products
            print(f"ショップ: {len(products)} 商品、{sum(len(p['variants']) for p in products.values())} バリエーション")
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"::warning::商品取得失敗 ({type(exc).__name__}): "
                  + (str(exc) if type(exc) is ValueError else "応答を確認できません"))
            errors.append("商品")

        known = state.setdefault("pages", {})
        initialized = bool(state.get("pages_initialized"))
        def read_page(url):
            try:
                return page_snapshot(url)
            except (requests.RequestException, ValueError):
                return None

        successful = 0
        with ThreadPoolExecutor(max_workers=5) as pool:
            ordered = sorted(urls)
            for url, current in zip(ordered, pool.map(read_page, ordered)):
                if current is None:
                    print(f"::warning::ページ取得失敗 {url}")
                    errors.append(url)
                    continue
                successful += 1
                previous = known.get(url)
                if previous is None and initialized and url not in state.get("initial_pages", []):
                    messages.append(f"新規掲載｜{current['title']}\n{url}")
                elif previous is not None and previous != current:
                    fields = [label for key, label in (("title", "タイトル"), ("text", "本文"), ("images", "画像"))
                              if previous[key] != current[key]]
                    messages.append(f"{'・'.join(fields)}を更新｜{current['title']}\n{url}")
                known[url] = current
        if not initialized:
            state["pages_initialized"] = True
            state["initial_pages"] = sorted(url for url in urls if url not in known)
        print(f"ショップ本文・画像: {successful}/{len(urls)} ページ")

    try:
        posts = instagram()
        previous = state.get("instagram")
        latest = max(post[0] for post in posts.values())
        seen = set(previous["seen"]) if previous else set()
        if previous:
            for code, (stamp, caption, url) in sorted(posts.items(), key=lambda item: item[1][0]):
                if stamp >= previous["latest"] and code not in seen:
                    messages.append(f"Instagram 新規投稿｜{caption[:220] or '投稿を見る'}\n{url}")
        state["instagram"] = {"latest": max(latest, previous["latest"] if previous else 0),
                              "seen": list(dict.fromkeys(list(posts) + (previous["seen"] if previous else [])))[:500]}
        print(f"Instagram: {len(posts)} 件（RSSまたは公式埋め込み）")
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"::warning::Instagram取得失敗 ({type(exc).__name__})")
        errors.append("Instagram")
    return messages, errors


def run():
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"outbox": []}
    dry_run = "--dry-run" in sys.argv
    if not dry_run and os.environ.get("TEST_NOTIFICATION") == "true":
        notify("✅ iBLOOM監視 Discord接続テスト")
        print("Discord接続テスト成功")
    messages, errors = scan(state)
    print(f"新規検知: {len(messages)} 件")
    if not dry_run:
        state["outbox"].extend(messages)
        checkpoint(state)
        if state["outbox"] and os.environ.get("DISCORD_WEBHOOK_URL"):
            deliver(state)
        elif not os.environ.get("DISCORD_WEBHOOK_URL"):
            print("::warning::Discord未接続。検知した変更は送信待ちとして保存します")
    return bool(errors)


if __name__ == "__main__":
    sys.exit(run())
