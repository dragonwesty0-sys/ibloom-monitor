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
from datetime import datetime, timezone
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


def clean(text):
    return " ".join(text.split())


def image_url(url):
    parts = urlsplit(urljoin(BASE, url))
    version = [(key, val) for key, val in parse_qsl(parts.query) if key == "v"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(version), ""))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def content(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select("script, style, noscript, template, svg, form"):
        tag.decompose()
    text = clean(soup.get_text(" ", strip=True))
    images = []
    for tag in soup.select("img[src], img[data-src], source[srcset]"):
        src = tag.get("data-src") or tag.get("src") or tag.get("srcset", "").split(" ")[0]
        if src.startswith(("/", "https://", "http://")):
            images.append(image_url(src))
    return {"text": text, "images": images}


def sitemap():
    index = ET.fromstring(get(f"{BASE}/sitemap.xml").content)
    maps = {}
    for entry in index.findall("{*}sitemap/{*}loc"):
        url = entry.text
        match = re.fullmatch(r"/sitemap_(products|pages|collections|blogs|articles)_\d+\.xml", urlsplit(url).path)
        if match and urlsplit(url).netloc == "i-bloom.shop":
            maps[url] = match[1]
    if set(maps.values()) != {"products", "pages", "collections", "blogs", "articles"}:
        raise ValueError("期待する日本語サイトマップが揃っていません")

    def locations(url):
        root = ET.fromstring(get(url).content)
        if root.tag.split("}")[-1] != "urlset":
            raise ValueError("不正なサイトマップ")
        return {entry.text for entry in root.findall("{*}url/{*}loc")
                if entry.text and urlsplit(entry.text).netloc == "i-bloom.shop"}

    with ThreadPoolExecutor(max_workers=5) as pool:
        pages = set()
        products = set()
        for url, entries in zip(maps, pool.map(locations, maps)):
            if maps[url] == "products":
                products.update(entry for entry in entries if urlsplit(entry).path.startswith("/products/"))
            else:
                pages.update(entries)
    return products, pages | {BASE + "/"}


def catalog(expected_urls):
    products = {}
    handles = set()
    for page in range(1, 101):
        entries = get(f"{BASE}/products.json?limit=250&page={page}").json()["products"]
        if not isinstance(entries, list) or len(entries) > 250:
            raise ValueError("商品一覧の応答形式が不正です")
        for product in entries:
            key = str(product["id"])
            url = f"{BASE}/products/{product['handle']}"
            if key in products or url in handles:
                raise ValueError("ページ間で商品が重複しました")
            variants = {}
            for variant in product["variants"]:
                variant_id = str(variant["id"])
                if type(variant["available"]) is not bool or variant_id in variants:
                    raise ValueError("バリエーションの在庫情報が不正です")
                variants[variant_id] = {field: variant[field] for field in
                                        ("title", "price", "compare_at_price", "available")}
            if not variants:
                raise ValueError("バリエーションが空です")
            body = content(product.get("body_html") or "")
            products[key] = {"title": product["title"], "url": url, "variants": variants,
                             "text": digest(body["text"]),
                             "images": digest(body["images"] + [image_url(i["src"]) for i in product["images"]])}
            handles.add(url)
        if len(entries) < 250:
            break
    else:
        raise ValueError("商品ページ上限に達しました")
    # Compare paths to allow percent-encoded Japanese handles in the sitemap.
    expected_paths = {unquote(urlsplit(url).path) for url in expected_urls}
    actual_paths = {unquote(urlsplit(url).path) for url in handles}
    missing = expected_paths - actual_paths
    if not products or not expected_paths or missing:
        raise ValueError(f"商品一覧が不完全です（サイトマップとの差 {len(missing)} 件）")
    return products


def page_snapshot(url):
    response = get(url)
    if response.url.rstrip("/") != url.rstrip("/"):
        raise ValueError("ページがリダイレクトされました")
    soup = BeautifulSoup(response.content.decode("utf-8-sig"), "html.parser")
    main = soup.select_one("main, #MainContent")
    if main is None:
        raise ValueError("ページ本文がありません")
    title = soup.select_one("h1") or soup.title
    body = content(str(main))
    if not body["text"] and not body["images"]:
        raise ValueError("ページ本文が空です")
    return {"title": clean(title.get_text(" ", strip=True))[:150] if title else url,
            "text": digest(body["text"]), "images": digest(body["images"])}


def instagram():
    rss = os.environ.get("INSTAGRAM_RSS_URL")
    if rss:
        feed = feedparser.parse(get(rss).content)
        items = {}
        for entry in feed.entries:
            parts = urlsplit(entry.get("link", ""))
            match = re.fullmatch(r"/(p|reel|tv)/([\w-]+)/?", parts.path)
            if parts.hostname not in {"www.instagram.com", "instagram.com"} or not match:
                continue
            date = entry.get("published_parsed")
            if date is None:
                continue
            from calendar import timegm
            items[match[2]] = (timegm(date), clean(BeautifulSoup(entry.title, "html.parser").get_text()),
                               f"https://www.instagram.com/{match[1]}/{match[2]}/")
        if not feed.version or not items:
            raise ValueError("RSSに公開日時つきのInstagram投稿がありません")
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
            state["catalog_checked_at"] = datetime.now(timezone.utc).isoformat()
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
            except requests.HTTPError as exc:
                return f"HTTP {exc.response.status_code}"
            except (requests.RequestException, ValueError) as exc:
                return type(exc).__name__

        successful = 0
        with ThreadPoolExecutor(max_workers=5) as pool:
            ordered = sorted(urls)
            for url, current in zip(ordered, pool.map(read_page, ordered)):
                if isinstance(current, str):
                    print(f"::warning::ページ取得失敗 {url} ({current})")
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
    if not dry_run and os.environ.get("REPORT_RESULT") == "true":
        summary = f"更新 {len(messages)} 件" if messages else "更新なし"
        if errors:
            fields = ["ショップページ" if item.startswith(BASE) else item for item in errors]
            summary = f"確認できた範囲の{summary}\n取得できなかった項目: {', '.join(dict.fromkeys(fields))}"
        notify("✅ iBLOOM 手動チェック完了\n" + summary)
    return bool(errors)


if __name__ == "__main__":
    try:
        sys.exit(run())
    except Exception:
        if os.environ.get("REPORT_RESULT") == "true":
            try:
                notify("⚠️ iBLOOM 手動チェックが失敗しました。GitHub Actionsの履歴を確認してください。")
            except Exception:
                print("::warning::失敗のDiscord通知を送信できませんでした", file=sys.stderr)
        raise
