# -*- coding: utf-8 -*-
"""绿洲启元官方 API / Wiki 同步器（标准库实现，兼容 Python 3.7+）

[2026-12-04] 更新：官方 API 文档已迁移到新站 /oasisapiweb/，
旧站 developer.gp.qq.com/api 已停止更新，本脚本改为从新站接口同步：

  POST https://developer.gp.qq.com/user/docssvr/GetTree     文档树
  POST https://developer.gp.qq.com/user/docssvr/GetDocument 文档正文（Markdown）

Wiki 部分仍沿用旧站 wikieditor 接口。

用法：
  python sync_oasis_docs.py --out <输出目录> --workers 8
  python sync_oasis_docs.py --out <目录> --wiki
  python sync_oasis_docs.py --out <目录> --index-only
  python sync_oasis_docs.py --out <目录> --force      # 覆盖已存在文件
"""

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SITE_BASE = "https://developer.gp.qq.com"
TREE_URL = SITE_BASE + "/user/docssvr/GetTree"
DOC_URL = SITE_BASE + "/user/docssvr/GetDocument"
WIKI_BASE = SITE_BASE + "/wikieditor"
FAMILIES = ["class", "cppenum", "cppstruct", "globalfunc"]
# 新站分类 -> 本地目录；其余分类统一放到 和平全局接口/<分类>
CATEGORY_MAP = {"其它": "Others"}

_fail = []


def log(msg):
    sys.stdout.write(str(msg) + "\n")
    sys.stdout.flush()


def safe_name(text):
    bad = '\\/:*?"<>|\r\n\t'
    out = "".join("_" if ch in bad else ch for ch in str(text))
    return out.strip() or "untitled"


def fetch_json(url, retries=4, timeout=30):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.0 * (i + 1))
    raise last


def post_json(url, payload, retries=4, timeout=30):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(
                url, data=body, method="POST",
                headers={"User-Agent": UA, "Content-Type": "application/json;charset=UTF-8"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.0 * (i + 1))
    raise last


def write_text(path, text):
    parent = os.path.dirname(path)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except TypeError:  # Python < 3.2 不会走到这里，保留兼容
            if not os.path.isdir(parent):
                os.makedirs(parent)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def collect_files(nodes, parents, out):
    """递归收集文件：[(title, path_hash, 分类链)]"""
    for node in nodes:
        ntype = node.get("type")
        if ntype == "file":
            out.append((node.get("title") or node.get("name"),
                        node.get("path_hash"), list(parents)))
        elif node.get("children"):
            collect_files(node["children"], parents + [node.get("name")], out)


def target_path(out_dir, parents, title):
    """新站分类映射到本地目录结构。"""
    if not parents:
        return os.path.join(out_dir, "docs", "api", "manual", safe_name(title) + ".md")
    if len(parents) == 1 and parents[0] in CATEGORY_MAP:
        cats = [CATEGORY_MAP[parents[0]]]
    else:
        cats = ["和平全局接口"] + parents
    return os.path.join(out_dir, "docs", "api", "class", *cats, safe_name(title) + ".md")


def sync_api(out_dir, workers, force):
    log("[api] 拉取新站文档树 ...")
    tree = post_json(TREE_URL, {"category": "api"})
    items = tree.get("data", {}).get("items") or []
    files = []
    collect_files(items, [], files)
    log("[api] 文档条目 %d" % len(files))

    tasks = []
    for title, path_hash, parents in files:
        if not title or not path_hash:
            continue
        target = target_path(out_dir, parents, title)
        if (not force) and os.path.exists(target):
            continue
        tasks.append((title, path_hash, target))
    log("[api] 待下载 %d（已存在 %d）" % (len(tasks), len(files) - len(tasks)))

    ok = 0
    fail = 0

    def work(item):
        title, path_hash, target = item
        data = post_json(DOC_URL, {"category": "api", "path_hash": path_hash})
        md = (data.get("data") or {}).get("markdown")
        if not md:
            raise RuntimeError("接口未返回 markdown")
        write_text(target, md if md.endswith("\n") else md + "\n")
        return target

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, t): t for t in tasks}
        done = 0
        for fut in as_completed(futures):
            done += 1
            title, path_hash, target = futures[fut]
            try:
                fut.result()
                ok += 1
            except Exception as exc:  # noqa: BLE001
                fail += 1
                _fail.append(("api", title, str(exc)))
                log("[api] 失败 %s : %s" % (title, exc))
            if done % 100 == 0:
                log("[api] 进度 %d/%d" % (done, len(tasks)))

    log("[api] 完成 ok=%d fail=%d" % (ok, fail))
    return ok, fail


def sync_wiki(out_dir):
    log("[wiki] 拉取分类 ...")
    try:
        cat = fetch_json(urllib.parse.quote(WIKI_BASE + "/_api/look-Category", safe=":/?=&%"))
    except Exception as exc:  # noqa: BLE001
        log("[wiki] 分类失败：%s" % exc)
        return 0, 0

    ids = []

    def collect(node):
        if isinstance(node, dict):
            node_id = node.get("id") or node.get("Id")
            node_type = node.get("type") or node.get("Type")
            if node_id is not None and (node_type in (1, "1", None)):
                ids.append((str(node_id), node.get("label") or node.get("Title") or str(node_id)))
            for val in node.values():
                collect(val)
        elif isinstance(node, list):
            for item in node:
                collect(item)
        elif isinstance(node, str):
            try:
                parsed = json.loads(node)
            except Exception:  # noqa: BLE001
                return
            collect(parsed)

    collect(cat)

    seen = set()
    uniq = []
    for item_id, title in ids:
        if item_id in seen:
            continue
        seen.add(item_id)
        uniq.append((item_id, title))
    log("[wiki] 文章 %d" % len(uniq))

    wiki_dir = os.path.join(out_dir, "docs", "wiki")
    ok = 0
    fail = 0
    for item_id, title in uniq:
        target = os.path.join(wiki_dir, "%s_%s.md" % (item_id, safe_name(title)))
        if os.path.exists(target):
            ok += 1
            continue
        try:
            url = WIKI_BASE + "/_api/query-articles?Id=" + item_id
            data = fetch_json(urllib.parse.quote(url, safe=":/?=&%"))
            body = ""
            rows = data.get("data") or []
            for row in rows:
                body += (row.get("Body") or "") + "\n\n"
            write_text(target, "# %s\n\n> wiki id: %s\n\n%s" % (title, item_id, body.strip()))
            ok += 1
        except Exception as exc:  # noqa: BLE001
            fail += 1
            _fail.append(("wiki", item_id, str(exc)))
            log("[wiki] 失败 %s : %s" % (item_id, exc))
    log("[wiki] 完成 ok=%d fail=%d" % (ok, fail))
    return ok, fail


def build_index(out_dir):
    api_root = os.path.join(out_dir, "docs", "api")
    lines = ["# 绿洲启元官方 API 索引", "", "> 由 sync_oasis_docs.py 自动生成", ""]
    if os.path.isdir(api_root):
        for family in FAMILIES:
            fam_dir = os.path.join(api_root, family)
            if not os.path.isdir(fam_dir):
                continue
            files = []
            for root, _dirs, names in os.walk(fam_dir):
                for name in names:
                    if name.endswith(".md"):
                        full = os.path.join(root, name)
                        rel = os.path.relpath(full, out_dir).replace("\\", "/")
                        files.append((os.path.splitext(name)[0], rel))
            if not files:
                continue
            files.sort(key=lambda x: x[0].lower())
            lines.append("## %s（%d）" % (family, len(files)))
            lines.append("")
            lines.append("| 名称 | 文件 |")
            lines.append("| --- | --- |")
            for name, rel in files:
                lines.append("| `%s` | [%s](%s) |" % (name, rel, rel))
            lines.append("")

    wiki_dir = os.path.join(out_dir, "docs", "wiki")
    if os.path.isdir(wiki_dir):
        files = sorted(
            name for name in os.listdir(wiki_dir) if name.endswith(".md"))
        if files:
            lines.append("## wiki（%d）" % len(files))
            lines.append("")
            for name in files:
                rel = "docs/wiki/" + name
                lines.append("- [%s](%s)" % (os.path.splitext(name)[0], rel))
            lines.append("")

    write_text(os.path.join(out_dir, "INDEX.md"), "\n".join(lines))
    log("[index] 写入 INDEX.md")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--families", default="", help="已废弃：新站统一返回全部 API 文档")
    parser.add_argument("--wiki", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--index-only", action="store_true")
    args = parser.parse_args()

    out_dir = os.path.abspath(args.out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)

    if args.index_only:
        build_index(out_dir)
        return 0

    total_ok = 0
    total_fail = 0
    ok, fail = sync_api(out_dir, args.workers, args.force)
    total_ok += ok
    total_fail += fail

    if args.wiki:
        ok, fail = sync_wiki(out_dir)
        total_ok += ok
        total_fail += fail

    build_index(out_dir)

    log("")
    log("总计 ok=%d fail=%d" % (total_ok, total_fail))
    if _fail:
        log("失败明细（前 20）：")
        for item in _fail[:20]:
            log("  %s | %s | %s" % item)
    return 0 if total_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
