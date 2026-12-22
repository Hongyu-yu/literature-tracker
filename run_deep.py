"""编排：标题/摘要分析 → 海报 → 分类 → 写 arxiv_core/aps 富化。失败时降级。

幂等：已有完整分析的论文直接复用，不重复调用 Kimi。全程不获取论文全文。
"""
import os, json, glob, re, datetime, hashlib
from concurrent.futures import ThreadPoolExecutor

from aps_client import ApsClient
from ai_summarizer import build_provider
from deep_reader import abstract_read
from poster_generator import generate_poster
from auto_classifier import classify
from image_provider import generate_and_save
from link_utils import normalize_link
from focus_core import report_sort_key, research_focus_group


def _deep_complete(text):
    """完整深读须含创新评估，并达到精简五段式摘要的基本篇幅。"""
    return bool(text) and ("创新" in text) and len(text) >= 1200


def _deep_complete_abstract(text):
    """摘要级解析完整性：abstract 解析是精炼的(远短于全文)，含创新性判断且达基本篇幅即视为完成。
    用 5000 字门槛会让短摘要解析永远判为未完成→每轮无限重处理耗尽预算；120 字足以区分真解析与空/截断。"""
    return bool(text) and ("创新" in text) and len(text) >= 120


def _tier2_complete(rec):
    """完整摘要分析直接复用；持续失败的记录最多重试三次。"""
    if not rec:
        return False
    if _deep_complete_abstract(rec.get("deep_analysis")):
        return True
    try:
        attempts = int(rec.get("ft_attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0
    return attempts >= 3


def _aps_complete(rec):
    """APS 摘要分析完成或重试封顶后直接复用缓存。"""
    if not rec:
        return False
    if _deep_complete_abstract(rec.get("deep_analysis")):
        return True
    try:
        attempts = int(rec.get("deep_attempts") or 0)
    except (TypeError, ValueError):  # 缓存被手改坏也不该炸掉整轮 APS
        attempts = 0
    return attempts >= 3


def _core_key(rec):
    """arxiv_core 行的主键：link 归一化(与 backfill_top_posters/generate_daily_pages 的 join 口径一致)，
    无 link 才退回标题。缓存命中与合并写盘共用同一口径，避免同一篇论文写成两行。"""
    link = str((rec or {}).get("link") or "").strip()
    if link:
        return normalize_link(link)
    return "title:" + str((rec or {}).get("title") or "").strip()


def _enrich_one(meta, client, provider, out_dir, cached=None):
    if _aps_complete(cached):
        return cached
    rec = dict(meta)
    rec["source"] = "APS"
    rec["category"] = (cached or {}).get("category") or classify(meta, provider=provider)
    abstract = meta.get("abstract") or meta.get("summary") or ""
    new_analysis = abstract_read(meta, abstract, provider=provider) if abstract else ""
    if not new_analysis and (cached or {}).get("deep_analysis"):
        print(f"⚠️ 摘要分析失败，保留缓存: {meta.get('doc_id')}")
    rec["deep_analysis"] = new_analysis or (cached or {}).get("deep_analysis") or ""
    rec["analysis_mode"] = "abstract"
    try:
        rec["deep_attempts"] = int((cached or {}).get("deep_attempts") or 0) + 1
    except (TypeError, ValueError):
        rec["deep_attempts"] = 1
    poster_src = rec["deep_analysis"] or abstract or meta.get("title") or ""
    rec["poster"] = (cached or {}).get("poster") or (
        generate_poster(meta, poster_src, provider=provider, out_dir=out_dir) if poster_src else None)
    if rec.get("poster") and rec["poster"].get("title_zh"):
        rec["title_zh"] = rec["poster"]["title_zh"]
    return rec


def process_date(date, client, provider, out_dir="docs/images/posters", max_workers=5,
                 cache=None, max_new=None):
    """按标题和摘要处理某天的论文；max_new 限制本轮新增 AI 分析数。"""
    metas = client.fetch_metadata(date)
    candidates = [m for m in metas if research_focus_group(m) <= 2]
    candidates.sort(key=report_sort_key)
    if not candidates:
        return [], 0
    cache = cache or {}
    cached, fresh = [], []
    for m in candidates:
        c = cache.get(m.get("doc_id") or m.get("paper_id"))
        (cached if _aps_complete(c) else fresh).append((m, c))
    if max_new is not None:
        fresh = fresh[:max(0, max_new)]
    results = [c for (_m, c) in cached]  # 复用缓存，零成本
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(_enrich_one, m, client, provider, out_dir, c) for (m, c) in fresh]
        for f in futs:
            try: results.append(f.result())
            except Exception as e: print(f"⚠️ enrich failed: {e}")
    return results, len(fresh)


def _enrich_arxiv_tier2_one(cand, provider, out_dir, cached=None):
    if cached and _tier2_complete(cached):
        return cached
    import hashlib
    rec = dict(cand)
    rec["source"] = "arxiv"
    rec["category"] = cand.get("category") or classify(cand, provider=provider)
    doc_id = "ax" + hashlib.sha1((cand.get("link") or cand.get("title", "")).encode("utf-8")).hexdigest()[:14]
    meta = {"title": cand.get("title", ""), "authors": cand.get("authors"),
            "year": cand.get("year"), "doc_id": doc_id}
    prev = cached or {}
    prev_deep = prev.get("deep_analysis") or ""
    prev_mode = prev.get("analysis_mode") or "abstract"
    try:
        prev_attempts = int(prev.get("ft_attempts") or 0)
    except (TypeError, ValueError):
        prev_attempts = 0
    abstract = cand.get("abstract") or cand.get("summary") or ""
    new_analysis = abstract_read(cand, abstract, provider=provider) if abstract else ""
    if not new_analysis and prev_deep:
        print(f"⚠️ 摘要分析失败，保留缓存: {cand.get('link') or cand.get('title')}")
    rec["deep_analysis"] = new_analysis or prev_deep
    rec["analysis_mode"] = "abstract" if new_analysis else prev_mode
    rec["ft_attempts"] = prev_attempts + 1
    poster_src = rec["deep_analysis"] or abstract or cand.get("title") or ""
    poster = prev.get("poster") or (
        generate_poster(meta, poster_src, provider=provider, out_dir=out_dir) if poster_src else None)
    rec["poster"] = poster or prev.get("poster")
    # 海报生成失败(poster=None)同样不许把已有的图/要素抹成 None
    rec["image"] = (poster or {}).get("image") or prev.get("image")
    rec["poster_elements"] = (poster or {}).get("elements") or prev.get("poster_elements")
    if poster and poster.get("title_zh") and not rec.get("title_zh"):
        rec["title_zh"] = poster["title_zh"]
    return rec


def process_arxiv_tier2(date, candidates, provider, out_dir="docs/images/posters",
                        max_workers=5, cache=None, max_new=None):
    cache = cache or {}
    cands = candidates or []
    cached, fresh = [], []
    for c in cands:
        prev = cache.get(_core_key(c))
        (cached if (prev and _tier2_complete(prev)) else fresh).append((c, prev))
    overflow = []
    if max_new is not None and len(fresh) > max_new:
        overflow = fresh[max_new:]
        fresh = fresh[:max(0, max_new)]
    results = [p for (_c, p) in cached]
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(_enrich_arxiv_tier2_one, c, provider, out_dir, prev) for (c, prev) in fresh]
        for f in futs:
            try: results.append(f.result())
            except Exception as e: print(f"⚠️ tier2 enrich failed: {e}")
    # over-budget candidates: keep them in the feed as plain text cards (no deep/image yet);
    # they get enriched in a later run thanks to the idempotent cache.
    for (c, prev) in overflow:
        results.append(prev if prev else {**c, "source": "arxiv"})
    return results, len(fresh)


def _referenced_image_names(json_globs=None, html_glob="docs/**/*.html"):
    """收集所有仍被引用的图片文件名（只比对 basename，路径前缀各处不一致）。

    两个来源缺一不可：
      * JSON 富化文件（arxiv_core / aps / daily_summary）—— 这些图**尚未**渲染进页面，
        但下一次重渲染就会用到；
      * 已生成的 HTML —— 历史页面里的图，JSON 可能已随窗口滚出。
    实测：只看 HTML 会把 1145 张里的 202 张判成孤儿，而其中 127 张 JSON 仍在引用，
    删掉就等于把还要用的配图丢了。加上 JSON 后真正的孤儿是 75 张。
    """
    names = set()

    def walk(obj):
        if isinstance(obj, dict):
            for value in obj.values():
                if isinstance(value, str) and "images/" in value:
                    names.add(os.path.basename(value))
                else:
                    walk(value)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    for pattern in (json_globs or ["data/arxiv_core_*.json", "data/aps_*.json",
                                   "data/daily_summary_*.json"]):
        for path in glob.glob(pattern):
            try:
                with open(path, encoding="utf-8") as f:
                    walk(json.load(f))
            except Exception:
                continue        # 单个坏文件不能让整轮清理误判成「无人引用」

    ref_re = re.compile(r"images/[A-Za-z0-9_.\-/]+\.webp")
    for path in glob.glob(html_glob, recursive=True):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                html = f.read()
        except Exception:
            continue
        for hit in ref_re.findall(html):
            names.add(os.path.basename(hit))
    return names


def prune_images(dirs=("docs/images/posters",), max_delete_ratio=0.30, dry_run=False):
    """按**引用关系**清理孤儿海报，而不是按 mtime。

    旧实现用 os.path.getmtime 与 60 天窗口比较，是个永久空转的空操作：git 不记录 mtime，
    actions/checkout 每次都重写全部文件，所以所有海报的 mtime 都等于本次运行开始时间，
    永远不早于 cutoff。实测本地 1145 张 .webp 的 mtime 完全一致（clone 那天），
    于是 docs/images/posters 一路涨到 122MB、.git 802MB，从没删掉过一个字节。

    安全阀 max_delete_ratio：一旦「孤儿」超过总数的这个比例，几乎一定是引用集收集出了
    问题（某个 glob 没匹配上、JSON 全解析失败），而不是真有那么多垃圾 —— 此时拒绝删除。
    删除不可逆，宁可留着不删。

    注意 docs/images/cards 从来不存在（其唯一写入方 enrich_arxiv_core 已是死代码），
    已从默认目录里去掉。
    """
    files = []
    for d in dirs:
        files.extend(glob.glob(os.path.join(d, "*.webp")))
    if not files:
        return 0

    referenced = _referenced_image_names()
    if not referenced:
        print("⚠️ 图片引用集为空，疑似收集逻辑异常，跳过本次清理（不删任何文件）")
        return 0

    orphans = [p for p in files if os.path.basename(p) not in referenced]
    ratio = len(orphans) / len(files)
    if ratio > max_delete_ratio:
        print(f"⚠️ 判定为孤儿的比例过高（{len(orphans)}/{len(files)} = {ratio:.0%} > "
              f"{max_delete_ratio:.0%}），疑似引用集收集不全，拒绝删除")
        return 0

    freed = 0
    removed = 0
    for path in orphans:
        try:
            size = os.path.getsize(path)
            if not dry_run:
                os.remove(path)
            freed += size
            removed += 1
        except OSError as e:
            print(f"⚠️ 删除失败 {path}: {e}")
    if removed:
        verb = "可清理" if dry_run else "已清理"
        print(f"🧹 {verb}无人引用的海报 {removed} 张，释放 {freed / 1024 / 1024:.1f} MB"
              f"（磁盘共 {len(files)} 张，引用集 {len(referenced)} 个）")
    return removed


def _enrich_arxiv_one(a, provider, out_dir):
    rec = dict(a)
    rec["source"] = "arxiv"
    rec["category"] = classify(a, provider=provider)
    # 幂等：已有 image 的不重复生成
    if a.get("image"):
        return rec
    h = hashlib.sha1((a.get("link") or a.get("title", "")).encode("utf-8")).hexdigest()[:16]
    prompt = ("Flat vector minimalist scientific illustration, single clear concept, "
              "clean lines, off-white background, deep blue + teal accents, no text. "
              f"Concept: {a.get('title','')[:120]}")
    saved = generate_and_save(prompt, os.path.join(out_dir, f"{h}.webp"), max_edge=768)
    rec["image"] = (saved or "").replace("docs/", "") or None
    return rec


def enrich_arxiv_core(items, provider=None, out_dir="docs/images/cards", max_workers=5):
    items = items or []
    out = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = [ex.submit(_enrich_arxiv_one, a, provider, out_dir) for a in items]
        for f in futs:
            try: out.append(f.result())
            except Exception as e: print(f"⚠️ arxiv enrich failed: {e}")
    return out


def _load_core_cache(date):
    """读 data/arxiv_core_<date>.json（tier-2 幂等缓存的唯一读入口）。
    注：曾有一个逐字节相同的 _load_arxiv_core 副本，无任何调用方，已删——两份实现只会各自漂移。"""
    path = f"data/arxiv_core_{date}.json"
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def _merge_core_records(existing, results):
    """把本轮 tier-2 结果**逐字段合并**进既有 arxiv_core 行，而不是整表替换。
    - 候选之外的行(backfill_top_posters 写的 source=top_poster、历史行)原样保留；
    - 空值(None/""/{}/[])不覆盖已有好数据：某轮海报或摘要分析失败不会抹掉已有成果；
    - 保持既有行序，新行追加 → 每轮 diff 最小、无无谓 commit。"""
    merged = [r for r in (existing or []) if isinstance(r, dict)]
    index = {}
    for i, r in enumerate(merged):
        index.setdefault(_core_key(r), i)
    for rec in (results or []):
        if not isinstance(rec, dict):
            continue
        key = _core_key(rec)
        i = index.get(key)
        if i is None:
            index[key] = len(merged)
            merged.append(dict(rec))
        else:
            merged[i].update({f: v for f, v in rec.items() if v not in (None, "", {}, [])})
    return merged


def _save_core_merged(date, results, path=None):
    """♻️ 合并写 data/arxiv_core_<date>.json（不是整表覆盖）。返回是否真的落盘。"""
    path = path or f"data/arxiv_core_{date}.json"
    existing = []
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                existing = json.load(f)
        except (ValueError, UnicodeDecodeError) as e:
            print(f"⚠️ arxiv_core {date} 解析失败({e})，按空表重建")  # 坏文件本就读不出内容，重建无损失
            existing = []
        except OSError as e:  # 读盘故障：宁可不写，也不要用残缺结果覆盖既有数据
            print(f"⚠️ arxiv_core {date} 读取失败({e})，跳过写盘")
            return False
    if not isinstance(existing, list):
        existing = existing.get("items", []) if isinstance(existing, dict) else []
    before = json.dumps(existing, ensure_ascii=False, sort_keys=True)
    merged = _merge_core_records(existing, results)
    if json.dumps(merged, ensure_ascii=False, sort_keys=True) == before:
        return False  # 无变化不落盘（回填老日期时常见），避免每轮空提交
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False)
    return True


def _load_aps_cache(date):
    """已生成的 aps_<date>.json → {doc_id: rec} 供幂等复用。"""
    path = f"data/aps_{date}.json"
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            recs = json.load(f)
    except Exception:
        return {}
    return {(r.get("doc_id") or r.get("paper_id")): r for r in recs if isinstance(r, dict)}


def _save_aps_index(date, aps):
    os.makedirs("data", exist_ok=True)
    with open(f"data/aps_{date}.json", "w", encoding="utf-8") as f:
        json.dump(aps, f, ensure_ascii=False)


def main():
    provider = build_provider(os.environ.get("AI_PROVIDER", "aigw"),
                              os.environ.get("AI_API_KEY", ""),
                              os.environ.get("AI_MODEL", "gpt-5.5"))
    client = ApsClient()
    # APS data lags ~1-2 days, so window must cover it (default 4 days).
    window = int(os.environ.get("DEEP_WINDOW_DAYS", "4"))
    workers = int(os.environ.get("DEEP_WORKERS", "5"))
    # 每轮限制新增摘要分析数；缓存让后续运行复用已有结果。
    budget = int(os.environ.get("DEEP_MAX_NEW_PER_RUN", "4"))
    # ---- APS 标题/摘要分析 (T1) ----
    dates = client.list_dates(window_days=window)
    print(f"📚 APS dates to process (window={window}, new-budget={budget}): {dates}")
    for d in sorted(dates, reverse=True):  # newest first → freshest within budget
        cache = _load_aps_cache(d)
        aps, used = process_date(d, client, provider, max_workers=workers,
                                 cache=cache, max_new=budget)
        budget -= used
        enriched = sum(1 for a in aps if a.get("deep_analysis"))
        print(f"  APS {d}: {len(aps)} papers ({enriched} with deep_analysis), {used} new this run")
        if aps:
            _save_aps_index(d, aps)

    # ---- arXiv tier-2 标题/摘要分析 + 信息图 (T2) ----
    # DECOUPLED from APS dates: iterate the arxiv_tier2_<date>.json files the daily generator
    # wrote (arXiv has data even when APS is unavailable/empty). Shared budget, newest-first.
    # run_deep is the SOLE writer of arxiv_core_<date>.json (with deep_analysis/image/poster_elements).
    t2dates = sorted({os.path.basename(p)[len("arxiv_tier2_"):-len(".json")]
                      for p in glob.glob("data/arxiv_tier2_*.json")}, reverse=True)
    print(f"📰 arXiv tier-2 dates: {t2dates} (remaining budget {budget})")
    for d in t2dates:
        if budget <= 0:
            break
        try:
            with open(f"data/arxiv_tier2_{d}.json", encoding="utf-8") as f:
                cands = json.load(f)
            # 缓存键必须与 process_arxiv_tier2 的查找口径(_core_key)一致，
            # 否则每轮都会重复生成摘要分析。
            t2cache = {_core_key(x): x for x in _load_core_cache(d)}
            t2, t2used = process_arxiv_tier2(d, cands, provider, max_workers=workers,
                                             cache=t2cache, max_new=budget)
            budget -= t2used
            ndeep = sum(1 for x in t2 if x.get("deep_analysis"))
            print(f"  tier2 {d}: {len(t2)} items ({ndeep} with deep_analysis), {t2used} new this run")
            if t2:
                # 合并写：本轮只处理 tier2 候选，整表覆盖会删掉 backfill_top_posters 写的
                # source=top_poster 行以及本轮预算外的历史行。
                if _save_core_merged(d, t2):
                    print(f"  ♻️ arxiv_core {d} 已合并更新")
        except Exception as e:
            print(f"⚠️ tier2 processing failed for {d}: {e}")

    prune_images()
    print("✅ run_deep done (feed.json no longer written; enrichment lives in arxiv_core/aps)")


if __name__ == "__main__":
    main()
