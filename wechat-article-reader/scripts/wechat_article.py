#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公众号文章读取器（纯 URL → Markdown，不需要任何微信账号 / 登录态 / Cookie）

用法：
    python3 wechat_article.py <文章链接> [-o 输出目录]
    python3 wechat_article.py https://mp.weixin.qq.com/s/xxxx

设计要点：
1. 只用 Python 标准库（urllib + html.parser），不装第三方包。
2. 伪装桌面 Chrome 请求头；用移动端/微信 UA 反而容易被引导到「未知错误」页。
3. 命中验证页（"环境异常 / 完成验证"）时明确报错，不静默返回空内容。
4. 正文取 id="js_content" 节点，按块级标签还原段落，图片转 Markdown 图片语法。
"""

import argparse
import html
import os
import re
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

SKIP_TAGS = {"script", "style", "noscript", "svg"}
BLOCK_TAGS = {
    "p", "section", "div", "article", "blockquote", "li", "ul", "ol",
    "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "figure", "figcaption",
    "mp-style-type", "mp-common-profile", "mp-miniprogram",
}


class ArticleHTMLParser(HTMLParser):
    """提取 id=js_content 节点的纯文本 + 图片，并保留段落结构。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.capturing = False
        self.depth = 0
        self.skip_depth = 0
        self.buf = []          # 文本/图片 token 流
        self.images = []
        self.title = None
        self.nickname = None
        self.author = None
        self.ct = None
        self.description = None

    # ---- meta 提取 ----
    def _grab_meta(self, attrs):
        d = dict(attrs)
        prop = (d.get("property") or d.get("name") or "").lower()
        content = d.get("content") or ""
        if prop in ("og:title", "twitter:title") and not self.title:
            self.title = content.strip()
        elif prop in ("og:description", "description") and not self.description:
            self.description = content.strip()

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "meta":
            self._grab_meta(attrs)
            return

        if not self.capturing:
            if d.get("id") == "js_content":
                self.capturing = True
                self.depth = 1
                self.buf.append("\n\n")
            return

        self.depth += 1
        if tag in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return

        if tag == "br":
            self.buf.append("\n")
        elif tag == "img":
            src = d.get("data-src") or d.get("src") or ""
            if src.startswith("//"):
                src = "https:" + src
            if src and src not in self.images:
                self.images.append(src)
                self.buf.append(f"\n\n![]({src})\n\n")
        elif tag in BLOCK_TAGS:
            self.buf.append("\n\n")

    def handle_startendtag(self, tag, attrs):
        if not self.capturing:
            if tag == "meta":
                self._grab_meta(attrs)
            return
        if self.skip_depth:
            return
        if tag == "img":
            d = dict(attrs)
            src = d.get("data-src") or d.get("src") or ""
            if src.startswith("//"):
                src = "https:" + src
            if src and src not in self.images:
                self.images.append(src)
                self.buf.append(f"\n\n![]({src})\n\n")

    def handle_endtag(self, tag):
        if not self.capturing:
            return
        if tag in SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
        if not self.skip_depth and tag in BLOCK_TAGS:
            self.buf.append("\n\n")
        self.depth -= 1
        if self.depth <= 0:
            self.capturing = False

    def handle_data(self, data):
        if self.capturing and not self.skip_depth:
            self.buf.append(data)

    def text(self):
        raw = "".join(self.buf)
        raw = raw.replace("\u200b", "").replace("\xa0", " ")
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        lines = [ln.strip() for ln in raw.split("\n")]
        out, blank = [], 0
        for ln in lines:
            if not ln:
                blank += 1
                if blank <= 1:
                    out.append("")
                continue
            blank = 0
            out.append(ln)
        return "\n".join(out).strip()


def _from_js_var(source, names):
    for name in names:
        m = (
            re.search(r"var\s+%s\s*=\s*\"((?:\\.|[^\"\\])*)\"" % name, source)
            or re.search(r"var\s+%s\s*=\s*'((?:\\.|[^'\\])*)'" % name, source)
            or re.search(r"%s\s*:\s*'((?:\\.|[^'\\])*)'" % name, source)
            or re.search(r'%s\s*:\s*"((?:\\.|[^"\\])*)"' % name, source)
        )
        if m:
            val = m.group(1)
            if val.startswith("http") and "htmlDecode" in source:
                pass
            return html.unescape(val.replace("\\x26", "&").replace('\\"', '"'))
    return None


def fetch(url, timeout=25, retries=2):
    last = None
    for i in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": "https://mp.weixin.qq.com/",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "ignore"), r.status
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        if i < retries:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"抓取失败（{last}）")


def parse(url, source):
    if "环境异常" in source or "完成验证后即可继续访问" in source:
        raise RuntimeError("命中微信风控验证页（环境异常），需换出口 IP 或改用浏览器渲染")
    if 'id="js_content"' not in source and "js_content" not in source:
        raise RuntimeError("未找到正文节点，链接可能失效/非图文，或拿到的是错误页")

    p = ArticleHTMLParser()
    p.feed(source)

    if not p.title:
        p.title = _from_js_var(source, ["msg_title", "title"])
    if not p.nickname:
        m = re.search(r'id="js_name"[^>]*>\s*([^<]+?)\s*</', source)
        if m:
            p.nickname = html.unescape(m.group(1)).strip()
    if not p.nickname:
        p.nickname = _from_js_var(source, ["nick_name", "user_nickname", "profile_nickname"])
    if not p.author:
        p.author = _from_js_var(source, ["author"])
    ct = _from_js_var(source, ["ct", "createTime", "create_time"])
    if ct and ct.isdigit():
        p.ct = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ct)))
    if not p.ct:
        m = re.search(r'id="publish_time"[^>]*>\s*([^<]+)<', source)
        if m:
            p.ct = m.group(1).strip()

    body = p.text()
    if len(body) < 20:
        raise RuntimeError("正文过短（可能只有图片或解析失败）")

    md = []
    md.append(f"# {p.title or '（无标题）'}")
    meta = []
    if p.nickname:
        meta.append(f"公众号：{p.nickname}")
    if p.author:
        meta.append(f"作者：{p.author}")
    if p.ct:
        meta.append(f"发布时间：{p.ct}")
    meta.append(f"原文：{url}")
    md.append("> " + "｜".join(meta))
    if p.description:
        md.append(f"\n**摘要**：{p.description}")
    md.append("\n---\n")
    md.append(body)
    return "\n".join(md), p, body


def safe_name(s, limit=60):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]', "_", s or "article").strip()
    return (s[:limit] or "article")


def _img_ext(url, content_type):
    m = re.search(r"wx_fmt=([a-zA-Z0-9]+)", url)
    if m:
        ext = m.group(1).lower()
        if ext == "jpeg":
            ext = "jpg"
        if ext in ("jpg", "png", "gif", "webp", "bmp", "svg"):
            return ext
    ct = (content_type or "").split(";")[0].strip().lower()
    return {
        "image/jpeg": "jpg", "image/png": "png", "image/gif": "gif",
        "image/webp": "webp", "image/bmp": "bmp", "image/svg+xml": "svg",
    }.get(ct, "jpg")


def download_images(images, img_dir, prefix=""):
    """把正文图片下载到本地目录，返回 {远程URL: 本地相对路径}。失败的图保留远程链接。"""
    os.makedirs(img_dir, exist_ok=True)
    mapping = {}
    ok = fail = 0
    for i, url in enumerate(images, 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Referer": "https://mp.weixin.qq.com/",
                    "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
                ctype = r.headers.get("Content-Type", "")
            if len(data) < 64:
                raise RuntimeError("响应体过小")
            ext = _img_ext(url, ctype)
            name = f"{prefix}{i:02d}.{ext}"
            with open(os.path.join(img_dir, name), "wb") as f:
                f.write(data)
            mapping[url] = name
            ok += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            print(f"[图片 {i}] 下载失败，保留远程链接：{type(e).__name__}: {e}", file=sys.stderr)
    return mapping, ok, fail


def main():
    ap = argparse.ArgumentParser(description="公众号文章 → Markdown（无需登录）")
    ap.add_argument("url")
    ap.add_argument("-o", "--outdir", default=".")
    ap.add_argument("--html", action="store_true", help="同时保存原始 HTML")
    ap.add_argument(
        "--images", action="store_true",
        help="下载正文图片到本地（默认只保留远程链接）",
    )
    args = ap.parse_args()

    try:
        source, status = fetch(args.url)
    except Exception as e:  # noqa: BLE001
        print(f"[失败] {e}", file=sys.stderr)
        return 2

    try:
        md, p, body = parse(args.url, source)
    except Exception as e:  # noqa: BLE001
        print(f"[失败] {e}  (HTTP {status}, {len(source)} 字节)", file=sys.stderr)
        return 3

    os.makedirs(args.outdir, exist_ok=True)
    base = os.path.join(args.outdir, safe_name(p.title))

    img_note = ""
    if args.images and p.images:
        img_dir = base + "_images"
        mapping, ok, fail = download_images(p.images, img_dir)
        if mapping:
            for url, name in mapping.items():
                md = md.replace(f"]({url})", f"]({os.path.relpath(os.path.join(img_dir, name), args.outdir)})")
            img_note = f"   图片本地：{os.path.relpath(img_dir, args.outdir)}/（{ok} 张" + (f"，{fail} 张失败" if fail else "") + "）"

    md_path = base + ".md"
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)
    if args.html:
        with open(base + ".html", "w", encoding="utf-8") as f:
            f.write(source)

    print(f"OK 标题：{p.title}")
    print(f"   公众号：{p.nickname or '-'}   作者：{p.author or '-'}   时间：{p.ct or '-'}")
    print(f"   正文字数：{len(body)}   图片：{len(p.images)} 张   HTML：{len(source)} 字节")
    if img_note:
        print(img_note)
    print(f"   输出：{md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
