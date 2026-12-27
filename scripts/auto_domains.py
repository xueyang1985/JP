#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
干饭 / 金牌 域名自动探活 + 自动改写 wpgz.json
=================================================
用法（在放 wpgz.json 的目录里执行）：

    python auto_domains.py                # 探活并直接改写 wpgz.json（会先备份）
    python auto_domains.py --dry-run      # 只看结果，不写文件
    python auto_domains.py --json tv.json # 指定要改的 json

流程：
 1. 从几个还在维护的社区多仓接口里抓 csp_JinPai 的 ext 域名；
 2. 补上 www./m./api./vip. 主机名变体；
 3. 逐个探活（金牌用真实签名接口探），记录响应耗时；
 4. 按耗时排序，把 3 条金牌线路改写成顺序错开的域名池，备份原文件后覆盖；
 5. 干饭的域名由上游 cos 下发（ext.site 那个 txt），这里只探活并在心跳里记录当前域名，
    不写死进 json —— 客户端每次启动都会自己读一遍，比写死更能扛换域名；
 6. 顺手按本地 jar 文件重算 md5，避免「换了 jar 忘改 md5」导致壳拒绝加载；
 7. 实测采集站（type:1，api 是 http 地址的那批）：拉一页列表 + 取首个 m3u8 首字节，
    报告详情/首字节耗时；取不到列表的标「失败」，由人工决定删站还是换域名；
 8. 巡检 ext 里写死域名的 App 站（只报告不删）；
 9. 打印报告。干饭或金牌全部探不到时退出码 1（方便监控报警）。

只依赖标准库，Windows / Linux / 群晖 / 云主机都能跑。
"""

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import ssl
import sys
import time
import urllib.parse
import urllib.request

UA_PC = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")
UA_OK = "okhttp/3.12.0"

# 社区多仓：金牌域名都是从这些地方的 ext 里流出来的，多写几个更保险
SOURCES = [
    "https://gh-proxy.com/https://raw.githubusercontent.com/qist/tvbox/master/jsm.json",
    "https://jijietvbox.lol/jieTVbox/jieluntan.json",
    "https://qist.wyfc.qzz.io/xiaosa/api.json",
    "https://9280.kstore.vip/newwex.json",
    "https://9763.kstore.vip/aowu.json",
    "https://api.hgyx.vip/hgyx.json",
    "http://xhztv.top/xhz",
]

# 已确认可用的兜底域名（探活失败时保留，免得一次网络抖动把线路清空）
# 2026-12-26 实测：jiabaide 系（m./www./裸域）API 全部不通，已从池子里剔除
SEED = {
    "jinpai": [
        "https://www.sunnafh.com", "https://www.x8kb9k8.com", "https://www.jpyy.com",
        "https://x8kb9k8.com", "https://m.sunnafh.com", "https://jpyy.com",
        "https://m.x8kb9k8.com", "https://m.jpyy.com",
    ],
}

# 干饭：域名由上游 cos 下发，ext.site 指向这个 txt
GF_SITE = "https://xpgandroid03-1372779881.cos.ap-beijing.myqcloud.com/app_xpg_android.txt"
GF_FALLBACK_DOMAIN = "http://122.228.193.199:30399"

# 行动（华谊）：同一个 gf_spider.jar 的第二个 App，域名由 123clouddisk 直链下发。
# 注意它和干饭不是同一台机器 —— 这才是真正独立的第二条命；电影天堂（再来）与干饭同机，没有冗余价值。
XD_SITE = "https://1851089669.cdn.123clouddisk.com/1851089669/44107727"
XD_FALLBACK_DOMAIN = "http://43.241.18.119:18004"

JP_KEY = "cb808529bae6b6be45ecfab29a4889bc"
JP_DEVICE = "63ffad23-a598-4f96-85d7-7bf5f3e4a0a2"

# 橘汁（第三条命）：同一个 gf_spider.jar 的第三个 App，后端 https://vip1.hzhcbkj.cn
JZ_SITE = "https://1848463092.cdn.123clouddisk.com/1848463092/cct/az.txt"
JZ_FALLBACK_DOMAIN = "https://vip1.hzhcbkj.cn"

# 公开合集 jar：跟着看有没有出含 AppDrama2 的新版（干饭/行动/橘汁共用那份 jar）
JAR_WATCH = [
    ("xyspd", "https://gh-proxy.com/raw.githubusercontent.com/lubin776/xyspd/refs/heads/master/spider.jar"),
    ("xiayede", "https://gitee.com/xiayede/tvbox/raw/master/spider.jar"),
]
GF_JAR_LOCAL = "gf_spider.jar"

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

HOST_RE = re.compile(r'https?://[a-zA-Z0-9][a-zA-Z0-9.-]+\.[a-zA-Z]{2,10}')
VARIANT_PREFIX = ["www.", "m.", "api.", "vip."]


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA_PC})
    return urllib.request.urlopen(req, timeout=timeout, context=CTX).read().decode("utf-8", "ignore")


def harvest():
    """从社区多仓里挖 csp_JinPai 的 ext 域名。"""
    found = set()
    alias = ("csp_JinPai", "csp_Jpys", "金牌")
    for u in SOURCES:
        try:
            text = fetch(u)
        except Exception as e:
            print("  [源失败] %s (%s)" % (u, type(e).__name__))
            continue
        hits = 0
        for api in alias:
            for m in re.finditer(re.escape(api), text):
                seg = text[m.start():m.start() + 700]
                for h in HOST_RE.findall(seg):
                    h = h.rstrip("/")
                    if "github" in h or "raw." in h:
                        continue
                    found.add(h)
                    hits += 1
        print("  [源OK] %s 命中 %d" % (u, hits))
    return found


def variants(domains):
    out = set()
    for d in domains:
        out.add(d)
        try:
            parts = urllib.parse.urlsplit(d)
        except ValueError:
            continue
        host = parts.netloc
        if not host:
            continue
        core = ".".join(host.split(".")[1:]) if host.count(".") >= 2 else host
        for p in VARIANT_PREFIX:
            out.add("%s://%s%s" % (parts.scheme, p, core))
    return sorted(out)


def jp_sign(qs):
    md5 = hashlib.md5(qs.encode("utf-8")).hexdigest()
    return hashlib.sha1(md5.encode("utf-8")).hexdigest()


def probe_jinpai(base, timeout=10):
    """金牌：真实业务接口探活（banner），code=200 且 data 为数组才算活。"""
    t0 = time.time()
    try:
        t = str(int(time.time() * 1000))
        qs = "clientType=3&key=%s&t=%s" % (JP_KEY, t)
        headers = {
            "User-Agent": UA_PC,
            "Accept": "application/json, text/plain, */*",
            "deviceId": JP_DEVICE,
            "Referer": base + "/",
            "Origin": base,
            "t": t,
            "sign": jp_sign(qs),
        }
        req = urllib.request.Request(base + "/api/mw-movie/anonymous/home/banner?clientType=3", headers=headers)
        data = json.loads(urllib.request.urlopen(req, timeout=timeout, context=CTX).read().decode("utf-8", "ignore"))
    except Exception:
        return None
    cost = time.time() - t0
    if data.get("code") == 200 and isinstance(data.get("data"), list):
        return cost
    return None


def ganfan_domain(timeout=12):
    """读上游 cos 下发的当前域名，失败则回退到上次实测可用的地址。"""
    try:
        cfg = json.loads(fetch(GF_SITE, timeout))
        dom = (cfg.get("domain") or "").strip().rstrip("/")
        if dom and cfg.get("enabled", True):
            return dom, "cos下发"
    except Exception as e:
        print("  [干饭] cos 下发读取失败 (%s)" % type(e).__name__)
    return GF_FALLBACK_DOMAIN, "本地兜底"


def probe_ganfan(timeout=10):
    """干饭：探「域名下发 + 后端根路径」。根路径返回 code=200 才算活。"""
    dom, src = ganfan_domain(timeout)
    t0 = time.time()
    try:
        req = urllib.request.Request(dom + "/", headers={"User-Agent": UA_OK})
        body = urllib.request.urlopen(req, timeout=timeout, context=CTX).read()[:400].decode("utf-8", "ignore")
        data = json.loads(body)
    except Exception:
        print("  [干饭] 后端不通：%s (%s)" % (dom, src))
        return None
    cost = time.time() - t0
    if data.get("code") == 200:
        print("  [干饭] %s 在线 %.2fs（%s）" % (dom, cost, src))
        return (cost, dom)
    print("  [干饭] 后端返回异常 code=%s" % data.get("code"))
    return None


def site_domain(site, fallback, label="", timeout=12):
    """读「App 下发 txt」里的当前域名，失败则回退到上次实测可用的地址。"""
    try:
        cfg = json.loads(fetch(site, timeout))
        dom = (cfg.get("domain") or "").strip().rstrip("/")
        if dom and cfg.get("enabled", True):
            return dom, "下发"
    except Exception as e:
        print("  [%s] 下发读取失败 (%s)" % (label, type(e).__name__))
    return fallback, "本地兜底"


def probe_app_backend(site, fallback, label, timeout=10):
    """App 类源：探「域名下发 + 后端根路径」。根路径返回 code=200 才算活。"""
    dom, src = site_domain(site, fallback, label, timeout)
    t0 = time.time()
    try:
        req = urllib.request.Request(dom + "/", headers={"User-Agent": UA_OK})
        body = urllib.request.urlopen(req, timeout=timeout, context=CTX).read()[:400].decode("utf-8", "ignore")
        data = json.loads(body)
    except Exception:
        print("  [%s] 后端不通：%s (%s)" % (label, dom, src))
        return None
    cost = time.time() - t0
    if data.get("code") == 200:
        print("  [%s] %s 在线 %.2fs（%s）" % (label, dom, cost, src))
        return (cost, dom)
    print("  [%s] 后端返回异常 code=%s" % (label, data.get("code")))
    return None


def probe_xingdong(timeout=10):
    """行动（华谊）：gf_spider.jar 的第二个 App，独立后端，用来兜干饭挂了的情况。"""
    return probe_app_backend(XD_SITE, XD_FALLBACK_DOMAIN, "行动", timeout)


def probe_biz_route(dom, timeout=8):
    """业务路由探针：/api/<id> 是这类 App 后端的固定路由。

    只看「路由还在不在」和「响应结构指纹」，不解析内容——用来发现上游改版，
    而不是判断能不能拉到片单（那需要签名密钥，静态逆不出来）。
    """
    try:
        req = urllib.request.Request(dom + "/api/1", headers={"User-Agent": UA_OK})
        body = urllib.request.urlopen(req, timeout=timeout, context=CTX).read()[:120]
    except Exception:
        return None
    fp = hashlib.sha1(body).hexdigest()[:10]
    shape = body.decode("utf-8", "ignore")
    return fp, shape


def _json_shape(body):
    """把 JSON 响应压成「结构骨架」，忽略 _t/total/fromCache 这类每次都变的字段。"""
    try:
        obj = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        return "raw:" + hashlib.sha1(body).hexdigest()[:8]

    def walk(o):
        if isinstance(o, dict):
            return "{" + ",".join("%s=%s" % (k, walk(o[k])) for k in sorted(o)) + "}"
        if isinstance(o, list):
            return "[" + (walk(o[0]) if o else "") + "]"
        if o is None:
            return "null"
        return type(o).__name__

    return "json:" + hashlib.sha1(walk(obj).encode()).hexdigest()[:8]


def probe_app_fingerprints(state, timeout=8):
    """三个 App 后端的「结构指纹」+ 域名轮换检测。

    指纹只看结构不看内容：_t/total/缓存标记这类每次都会变的字段不参与，
    避免每轮都误报「结构变化」；真改框架 / 改路由才会变。

    域名从指纹里摘出来单独记（state["dom"]）：上游按惯例轮换入口域名时，
    结构一致就不告警，只在心跳里留一行「域名轮换」，免得虚警；
    域名变了但结构也变了，仍然按「结构变化」告警。
    """
    targets = []

    def add(label, site, fallback):
        dom, src = site_domain(site, fallback, label, timeout)
        targets.append((label, dom, src))

    add("ganfan", GF_SITE, GF_FALLBACK_DOMAIN)
    add("xingdong", XD_SITE, XD_FALLBACK_DOMAIN)
    add("juzhi", JZ_SITE, JZ_FALLBACK_DOMAIN)

    fps = dict(state.get("fp") or {})
    doms = dict(state.get("dom") or {})
    new_fps, new_doms, changes, rotations = {}, {}, [], []
    for label, dom, src in targets:
        host = urllib.parse.urlsplit(dom).netloc.lower()
        root = b""
        try:
            req = urllib.request.Request(dom + "/", headers={"User-Agent": UA_OK})
            root = urllib.request.urlopen(req, timeout=timeout, context=CTX).read()[:2000]
        except Exception:
            root = b""
        rt = probe_biz_route(dom, timeout)
        live = bool(rt) and len(root) > 2
        sig = "v3|%s|%s" % (_json_shape(root), rt[0] if rt else "no-route")
        # 前缀带探活标记：ok / 探测失败。只有两边都探活成功才比结构，
        # 免得一次网络抖动把「取不到响应」误判成「上游改结构」。
        fp = ("v3o-" if live else "v3x-") + hashlib.sha1(sig.encode()).hexdigest()[:10]
        new_fps[label] = fp
        new_doms[label] = host
        old = fps.get(label)
        old_host = (doms.get(label) or "").lower()
        if old and str(old).startswith("v3o-") and live and old != fp:
            changes.append(label)
            print("  [结构变化] %s 指纹 %s → %s（域名 %s）" % (label, old, fp, dom))
        elif old_host and old_host != host:
            rotations.append("%s:%s→%s" % (label, old_host, host))
            print("  [域名轮换] %s %s → %s（不告警，结构见心跳）" % (label, old_host, host))
        else:
            print("  [指纹] %-9s %s dom=%s route=%s" % (label, fp, dom, "ok" if rt else "无"))
    return new_fps, changes, new_doms, rotations


def watch_public_jars(timeout=60):
    """看公开合集 jar 有没有出新版（尤其是否开始包含 AppDrama2）。"""
    rows = []
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "zy", GF_JAR_LOCAL)
    if not os.path.isfile(local):
        local = GF_JAR_LOCAL
    local_md5 = None
    if os.path.isfile(local):
        local_md5 = hashlib.md5(open(local, "rb").read()).hexdigest()
    for name, url in JAR_WATCH:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA_PC})
            blob = urllib.request.urlopen(req, timeout=timeout, context=CTX).read()
            md5 = hashlib.md5(blob).hexdigest()
            has2 = b"AppDrama2" in blob
            rows.append((name, md5, has2, len(blob)))
            print("  [jar监测] %-9s md5=%s 含AppDrama2=%s %.1fKB"
                  % (name, md5[:8], "是" if has2 else "否", len(blob) / 1024))
        except Exception as e:
            rows.append((name, "-", None, 0))
            print("  [jar监测] %s 抓取失败 %s" % (name, type(e).__name__))
    return local_md5, rows


def alive(list_, fn, label, retries=1):
    results = {}
    pending = list(list_)
    for attempt in range(max(1, retries)):
        if not pending:
            break
        if attempt > 0:
            print("  %s 第 %d 轮重试（%d 个）" % (label, attempt + 1, len(pending)))
            time.sleep(2)
        failed = []
        with cf.ThreadPoolExecutor(max_workers=16) as ex:
            futs = {ex.submit(fn, d): d for d in pending}
            for f in cf.as_completed(futs):
                c = f.result()
                if c is None:
                    failed.append(futs[f])
                else:
                    results[futs[f]] = c
        pending = failed
    results = sorted(((v, k) for k, v in results.items()))
    print("  %s 探活：%d/%d 在线" % (label, len(results), len(list_)))
    for c, d in results:
        print("    %.2fs  %s" % (c, d))
    return [d for _, d in results]


def rotate(lst, off):
    if not lst:
        return lst
    off %= len(lst)
    return lst[off:] + lst[:off]


LOCAL_JAR_RE = re.compile(r'^\./([A-Za-z0-9_.-]+\.jar)')
LOCAL_MD5 = {}          # 本次运行用到的本地 jar md5 表，供心跳/汇总显示


def sync_jar_md5(conf, json_dir, changed):
    """按本地 jar 文件重算 md5，避免换 jar 后 json 里的校验值还是旧的。

    配置里现在有 5 个自托管 jar（spider-guard / spider-gx / gf_spider /
    spider-pandaq / wp_gz_spider），一律按 "json 同目录下的同名文件" 覆盖校验值。
    缺文件时只告警、不改动，防止把能用的配置写坏。
    """
    LOCAL_MD5.clear()
    missing = set()

    def md5_of(name):
        if name in LOCAL_MD5:
            return LOCAL_MD5[name]
        p = os.path.join(json_dir, name)
        if not os.path.isfile(p):
            missing.add(name)
            return None
        LOCAL_MD5[name] = hashlib.md5(open(p, "rb").read()).hexdigest()
        return LOCAL_MD5[name]

    def fix(value):
        m = LOCAL_JAR_RE.match(value or "")
        if not m:
            return value
        name = m.group(1)
        digest = md5_of(name)
        if not digest:
            return value
        want = "./%s;md5;%s" % (name, digest)
        if value != want:
            changed.append(("md5", value, want))
        return want

    conf["spider"] = fix(conf.get("spider", ""))
    for site in conf.get("sites", []):
        if site.get("jar"):
            site["jar"] = fix(site["jar"])
    if missing:
        print("  [警告] 以下 jar 在 %s 里找不到，对应站点会加载失败：%s"
              % (json_dir, ", ".join(sorted(missing))))
    if LOCAL_MD5:
        print("  jar 校验：" + "，".join("%s=%s…" % (k, v[:8]) for k, v in sorted(LOCAL_MD5.items())))
    return conf


def rewrite(path, jinpai, dry=False, conf=None):
    if conf is None:
        with open(path, encoding="utf-8") as f:
            conf = json.load(f)
    changed = []
    j_cycles = [rotate(jinpai, 0), rotate(jinpai, 2), rotate(jinpai, 4)]
    ji = 0
    for site in conf.get("sites", []):
        if site.get("api") != "csp_JinPai":
            continue
        new = j_cycles[ji % 3]
        ji += 1
        old = (site.get("ext") or {}).get("site") or []
        if old != new:
            changed.append((site.get("key"), len(old), len(new)))
            site["ext"] = {"site": new}
    conf = sync_jar_md5(conf, os.path.dirname(os.path.abspath(path)) or ".", changed)
    if dry:
        print("  [dry-run] 将更新 %d 处" % len(changed))
        return conf, changed
    bak = path + ".bak"
    shutil.copyfile(path, bak)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(conf, f, ensure_ascii=False, indent=2)
    print("  已备份 %s，已写入 %s（%d 处更新）" % (bak, path, len(changed)))
    return conf, changed


def http_alive(url, timeout=8):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA_PC})
        urllib.request.urlopen(req, timeout=timeout, context=CTX).read(256)
        return True
    except Exception:
        return False


def probe_ext_sites(conf, timeout=8):
    """巡检「域名写在 ext 里」的站点（木偶/泡沫/流映/盘搜），只报告不改写。

    这些站的域名不是统一 API 能探的，脚本不做自动删除——真死了会在汇总里标出来，
    由人工决定是换域名还是删站点。
    """
    rows = []
    targets = []
    for site in conf.get("sites", []):
        api = site.get("api") or ""
        if api in ("csp_JinPai", "csp_AppDrama2"):
            continue          # 这两个上面已单独探过，不重复巡
        if api.startswith("http"):
            continue          # 采集站由 probe_type1_sites 实测，这里不重复
        ext = site.get("ext") or {}
        urls = []
        if isinstance(ext, dict) and isinstance(ext.get("site"), list):
            urls = ext["site"]
        elif isinstance(ext, dict) and isinstance(ext.get("site"), str) and ext["site"].startswith("http"):
            urls = [ext["site"]]
        elif api.startswith("http"):
            urls = [re.split(r'\|', api)[0]]
        if urls:
            targets.append((site.get("name") or site.get("key"), urls))
    if not targets:
        return rows
    for name, urls in targets:
        hits = [u for u in urls if http_alive(u, timeout)]
        rows.append((name, len(hits), len(urls), hits[0] if hits else ""))
        print("  [巡检] %-14s %d/%d 在线 %s" % (name, len(hits), len(urls), hits[0] if hits else "（全不通）"))
    return rows


def probe_collect(api, timeout=8):
    """采集站（type:1，api 直接是 http 地址）：拉一页列表 + 取首个 m3u8 首字节。

    返回 (列表耗时, 首字节耗时, 片名)；首字节取不到时耗时记 -1，但列表能拿到仍算在线。
    列表都拿不到（DNS 挂、404、非 JSON、空 list）返回 None。
    """
    base = (api or "").split("|")[0].strip()
    if not base.startswith("http"):
        return None
    url = base if "?" in base else base + "?ac=videolist&pg=1"
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA_OK})
        body = urllib.request.urlopen(req, timeout=timeout, context=CTX).read()
        data = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        return None
    cost = time.time() - t0
    lst = data.get("list") or []
    if not lst:
        return None
    play = str(lst[0].get("vod_play_url") or "")
    seg = play.split("#")[0].split("$")[-1] if play else ""
    m3 = -1.0
    if seg.startswith("http"):
        t1 = time.time()
        try:
            req = urllib.request.Request(seg, headers={"User-Agent": UA_OK})
            urllib.request.urlopen(req, timeout=timeout, context=CTX).read(256)
            m3 = time.time() - t1
        except Exception:
            m3 = -1.0
    return cost, m3, str(lst[0].get("vod_name") or "")[:16]


def probe_type1_sites(conf, timeout=8):
    """实测所有 api 为 http 的采集站。

    返回 (行列表, {站key: 是否在线})；行列表用于汇总/心跳，在线表用于自动排位。
    """
    rows = []
    alive_map = {}
    for site in conf.get("sites", []):
        api = site.get("api") or ""
        if not api.startswith("http"):
            continue
        name = site.get("name") or site.get("key")
        key = site.get("key") or name
        r = None
        for _ in range(2):          # 采集站偶发限流/抖动，失败隔 1 秒再来一次
            r = probe_collect(api, timeout)
            if r:
                break
            time.sleep(1)
        if r:
            cost, m3, title = r
            detail = "详情 %.1fs / 首字节 %s · %s" % (cost, ("%.1fs" % m3) if m3 >= 0 else "失败", title)
            rows.append((name, 1, 1, detail))
            alive_map[key] = True
            print("  [采集] %-14s OK  %s" % (name, detail))
        else:
            rows.append((name, 0, 1, "取不到列表（非 JSON/空列表/超时），建议手删或换域名"))
            alive_map[key] = False
            print("  [采集] %-14s 失败（取不到列表）" % name)
    return rows, alive_map


FIXED_HEAD = 5          # 前 N 位固定不动，永不后置
DEMOTE_AFTER = 2        # 采集站连续失败达到该次数即后置，恢复后自动回原位


def state_path_for(json_path, override=""):
    if override:
        return override
    d = os.path.dirname(os.path.abspath(json_path)) or "."
    return os.path.join(d, "probe_state.json")


def load_state(path):
    st = {}
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict):
            st = {}
    except Exception:
        st = {}
    st.setdefault("home", [])
    st.setdefault("fails", {})
    st.setdefault("seen_alive", [])
    st.setdefault("fp", {})
    st.setdefault("dom", {})
    st.setdefault("jars", {})
    st.setdefault("alert_until", 0)
    st.setdefault("alert_reason", "")
    return st


def save_state(path, state):
    data = {
        "note": "自动排位状态：home 原始位次 / fails 连续失败次数 / seen_alive 曾成功过的站 / "
                "fp 后端结构指纹（只看结构，不含域名）/ dom 上次的下发域名 / jars 公开jar的md5 / "
                "alert_until 站名告警到期时间，勿手改",
        "updated": now_cst(),
        "home": state["home"],
        "fails": state["fails"],
        "seen_alive": sorted(state["seen_alive"]),
        "demoted": state.get("demoted") or [],
        "fp": state.get("fp") or {},
        "dom": state.get("dom") or {},
        "jars": state.get("jars") or {},
        "alert_until": state.get("alert_until", 0),
        "alert_reason": state.get("alert_reason", ""),
    }
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def merge_home(home, cur):
    """把当前配置顺序并进 home：老站保留原有相对位次，新加的站按它现在的位置插入。"""
    cur_set = set(cur)
    new_home = [k for k in home if k in cur_set]
    for i, k in enumerate(cur):
        if k in new_home:
            continue
        pos = len(new_home)
        for k2 in cur[i + 1:]:
            if k2 in new_home:
                pos = new_home.index(k2)
                break
        new_home.insert(pos, k)
    return new_home


def apply_order(conf, home, fails, alive_map, seen_alive):
    """连续失败 DEMOTE_AFTER 次的采集站挪到末尾，恢复后按 home 位次回到原位。

    前 FIXED_HEAD 位（干饭/行动/金牌/花生/比特）永不后置；非采集站（蜘蛛类）不参与判定。
    只有「曾经在同一个探测出口探活成功过」的站才会被判后置 —— 探测机整段访问不了
    （比如 GitHub Actions 机房 IP 被站点拦掉）的站只记失败次数，永不后置，避免误伤。
    """
    sites = conf.get("sites", [])
    keys = [(s.get("key") or s.get("name")) for s in sites]
    home = merge_home(home, keys)
    fixed = set(home[:FIXED_HEAD])

    for k in list(fails):
        if k not in keys:
            fails.pop(k)                 # 站点已删除，清掉历史计数
    seen_alive = set(seen_alive or ())
    for k, ok in alive_map.items():
        if k not in keys:
            continue
        if ok:
            if int(fails.get(k, 0)):
                print("  [恢复] %s 已回到原位" % k)
            fails[k] = 0
            seen_alive.add(k)
        else:
            fails[k] = int(fails.get(k, 0)) + 1
            if int(fails[k]) >= DEMOTE_AFTER and k not in seen_alive:
                print("  [忽略] %s 连续失败但从未探活成功过，判定为探测机不可达，不后置" % k)

    demoted = [k for k in home
               if k not in fixed and k in seen_alive and int(fails.get(k, 0)) >= DEMOTE_AFTER]
    dem = set(demoted)
    order = [k for k in home if k not in dem] + [k for k in home if k in dem]

    by_key = {}
    for s in sites:
        by_key[s.get("key") or s.get("name")] = s
    new_sites = [by_key[k] for k in order if k in by_key]
    for s in sites:                     # 兜底：任何漏掉的站追加在后面，绝不丢站
        if not any(s is x for x in new_sites):
            new_sites.append(s)

    moved = [s.get("key") or s.get("name") for s in new_sites] != keys
    if demoted:
        print("  [后置] 连续 %d 次失败：%s" % (DEMOTE_AFTER, ", ".join(demoted)))
    else:
        print("  排位无需调整")
    conf["sites"] = new_sites
    return conf, home, demoted, moved, seen_alive


GF_SITE_KEY = "干饭"
GF_NAME_BASE = "干饭🍚小苹果（默认）"
GF_NAME_ALERT_JAR = "干饭🍚小苹果（⚠️有新jar·看仓库）"
GF_NAME_ALERT_FP = "干饭🍚小苹果（⚠️后端有变·看仓库）"


def _until_ts(v):
    """alert_until 兼容数字时间戳与常见字符串写法，坏值当 0。"""
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.datetime.strptime(v.strip(), fmt).timestamp()
            except Exception:
                continue
    return 0.0


def update_alert(state, jar_info=None, fp_changes=None, days=7, fp_days=3):
    """有新 jar 或后端结构变化时，把告警状态记进 state，并用站名提示（不看仓库也能看到）。"""
    now = time.time()
    jars = dict(state.get("jars") or {})
    reasons = []
    if jar_info:
        for name, md5, has2, size in jar_info[1]:
            if not md5 or md5 == "-":
                continue
            prev = jars.get(name)
            if has2 and prev != md5:
                reasons.append("新jar:%s" % name)
                state["alert_until"] = now + days * 86400
            jars[name] = md5
    if fp_changes:
        reasons.append("结构变化:%s" % "/".join(fp_changes))
        state["alert_until"] = max(_until_ts(state.get("alert_until")), now + fp_days * 86400)
    state["jars"] = jars
    if reasons:
        state["alert_reason"] = "、".join(reasons)
    active = now < _until_ts(state.get("alert_until"))
    if active:
        print("  [告警] 站名已标记：%s（到期前每次都会显示）" % (state.get("alert_reason") or "-"))
    elif state.get("alert_reason"):
        print("  告警已过期，站名恢复正常（原原因：%s）" % state["alert_reason"])
        state["alert_reason"] = ""
    return active


def apply_alert_label(conf, active, reason=""):
    """把第一条（干饭）的显示名换成带告警的版本，或者换回来。"""
    for site in conf.get("sites", []):
        if site.get("key") != GF_SITE_KEY:
            continue
        if not active:
            want = GF_NAME_BASE
        elif reason.startswith("新jar") or "新jar" in reason:
            want = GF_NAME_ALERT_JAR
        else:
            want = GF_NAME_ALERT_FP
        if site.get("name") != want:
            print("  站名：%s → %s" % (site.get("name"), want))
            site["name"] = want
    return conf


def now_cst():
    """北京时间（UTC+8），不依赖 tzdata，Windows/Linux 通用。"""
    t = time.gmtime(time.time() + 8 * 3600)
    return time.strftime("%Y-%m-%d %H:%M:%S", t)


def write_summary(path, gf_ok, gf_dom, j_real, j_used, changed, ext_rows=None, xd_ok=None, xd_dom=None,
                  col_rows=None, demoted=None, jar_info=None, fp_changes=None, alert_on=None,
                  alert_reason=None, rotations=None):
    ok = bool(gf_ok) and bool(j_real)
    lines = ["## 干饭 / 行动 / 金牌 探活汇总", ""]
    lines.append("时间：%s (北京时间)" % now_cst())
    lines.append("")
    lines.append("| 站点 | 实测在线 | 首选 / 当前域名 |")
    lines.append("| --- | --- | --- |")
    lines.append("| 干饭（默认） | %s | %s |" % ("1" if gf_ok else "0", gf_dom or "-"))
    lines.append("| 行动（备源） | %s | %s |" % ("1" if xd_ok else "0", xd_dom or "-"))
    lines.append("| 金牌 | %d | %s |" % (len(j_real), j_real[0] if j_real else "-"))
    lines.append("")
    lines.append("状态：%s" % ("✅ 正常" if ok else "❌ 有站点全部探活失败，需要人工确认域名或协议"))
    if not gf_ok:
        lines.append("")
        lines.append("> 干饭不通：先看 cos 下发地址是否还能取到，再看后端是否换了协议（换协议要重出 gf_spider.jar）。")
    if not xd_ok:
        lines.append("")
        lines.append("> 行动不通：**不影响状态判定**（它是备源），但干饭一旦出事就没有第二条命了。"
                     "先看 123clouddisk 下发链是否还通，再看 `43.241.18.119:18004` 是否换端口；"
                     "若两个 App 同时挂，通常是上游整套下线，别浪费时间换域名。")
    if not j_real:
        lines.append("")
        lines.append("> 金牌 0 个在线域名，本次已回退到内置种子域名写入（防止线路被清空），需人工排查。")
    if changed:
        lines.append("")
        lines.append("本次更新：%s" % "、".join(
            ("md5 %s→%s" % (c[1], c[2])) if c[0] == "md5" else ("%s(%d→%d)" % c) for c in changed))
    if j_used:
        lines.append("")
        lines.append("金牌写入域名：" + " ".join("`%s`" % d.replace("https://", "") for d in j_used))
    if col_rows:
        lines.append("")
        lines.append("### 采集站实测（详情接口 + 首个 m3u8）")
        lines.append("")
        lines.append("| 站点 | 实测 | 详情 / 首字节 / 片名 |")
        lines.append("| --- | --- | --- |")
        for name, hit, total, detail in col_rows:
            lines.append("| %s | %s | %s |" % (name, "✅" if hit else "❌", detail))
    if demoted is not None:
        lines.append("")
        lines.append("### 自动排位（前 5 位固定）")
        lines.append("")
        if demoted:
            lines.append("连续 %d 次取不到列表，已挪到末尾（恢复后自动回原位）：%s"
                         % (DEMOTE_AFTER, "、".join(demoted)))
        else:
            lines.append("本次无站点被后置。")
    if ext_rows:
        lines.append("")
        lines.append("### 其他站点域名巡检（只报告，不自动删）")
        lines.append("")
        lines.append("| 站点 | 在线域名 | 首个可用 |")
        lines.append("| --- | --- | --- |")
        for name, hit, total, first in ext_rows:
            lines.append("| %s | %d/%d | %s |" % (name, hit, total, first or "全不通，建议手删"))
    if fp_changes is not None:
        lines.append("")
        lines.append("### App 后端结构指纹（干饭 / 行动 / 橘汁）")
        lines.append("")
        if fp_changes:
            lines.append("**有变化**：%s —— 上游可能换了框架/路由，建议复测播放。" % "、".join(fp_changes))
        else:
            lines.append("本次无结构变化（根路径响应、/api/1 路由均与上次一致）。")
        if rotations:
            lines.append("")
            lines.append("域名轮换（结构一致，不告警）：%s" % "、".join(rotations))
    if jar_info:
        local_md5, rows = jar_info
        lines.append("")
        lines.append("### 公开合集 jar 跟版监测")
        lines.append("")
        lines.append("| 合集 | md5 | 含 AppDrama2 | 大小 |")
        lines.append("| --- | --- | --- | --- |")
        for name, md5, has2, size in rows:
            lines.append("| %s | %s | %s | %.0f KB |" % (
                name, (md5 or "-")[:8], {True: "✅ 是", False: "否"}.get(has2, "抓取失败"), size / 1024.0))
        lines.append("")
        lines.append("本地 `gf_spider.jar` md5：`%s`" % (local_md5 or "-"))
    if alert_on is not None:
        lines.append("")
        lines.append("### 站名告警")
        lines.append("")
        if alert_on:
            _label = GF_NAME_ALERT_JAR if ("新jar" in (alert_reason or "")) else GF_NAME_ALERT_FP
            lines.append("第一条已改成 `%s`，原因：%s（到期自动恢复）" % (_label, alert_reason or "-"))
        else:
            lines.append("未标记。")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("  汇总已写入 %s" % path)


def write_heartbeat(path, gf_ok, gf_dom, j_real, j_used, ext_rows=None, xd_ok=None, xd_dom=None,
                    col_rows=None, demoted=None, jar_info=None, fp_changes=None, alert_on=None,
                    alert_reason=None, rotations=None):
    """每次运行都改写心跳文件：既防止公共仓库 60 天无活动被停用定时任务，也让仓库里能直接看到最近一次探活结果。"""
    ok = bool(gf_ok) and bool(j_real)
    lines = [
        "# 自动探活心跳（GitHub Actions 每天北京时间 06:30 / 18:30 更新）",
        "last_run: %s (Asia/Shanghai)" % now_cst(),
        "ganfan_domain: %s" % (gf_dom or "-"),
        "ganfan_alive: %d" % (1 if gf_ok else 0),
        "xingdong_domain: %s" % (xd_dom or "-"),
        "xingdong_alive: %d" % (1 if xd_ok else 0),
        "jinpai_alive: %d" % len(j_real),
        "jinpai_first: %s" % (j_used[0] if j_used else "-"),
        "collector_alive: %d/%d" % (
            sum(1 for r in (col_rows or []) if r[1]),
            len(col_rows or [])),
        "other_sites_dead: %s" % (", ".join(
            [n for n, h, t, f in (ext_rows or []) if h == 0] +
            [n for n, h, t, d in (col_rows or []) if h == 0]) or "无"),
        "status: %s" % ("OK" if ok else "FAILED（有站点全部探不到，已回退种子域名，请看 Actions 汇总）"),
        "demoted: %s" % (", ".join(demoted or []) or "无"),
    ]
    if jar_info:
        local_md5, rows = jar_info
        lines.append("jar_local: %s" % (local_md5[:8] if local_md5 else "-"))
        for name, md5, has2, size in rows:
            lines.append("jar_watch_%s: md5=%s appdrama2=%s" % (
                name, (md5 or "-")[:8],
                {True: "是", False: "否"}.get(has2, "抓取失败")))
        hit = [name for name, md5, has2, size in rows if has2]
        lines.append("jar_update: %s" % (
            "发现含 AppDrama2 的公开合集：%s（比一下 md5 再决定要不要换）" % ", ".join(hit)
            if hit else "无"))
    if fp_changes is not None:
        lines.append("app_structure_changed: %s" % (", ".join(fp_changes) or "无"))
    if rotations is not None:
        lines.append("domain_rotated: %s" % (", ".join(rotations) or "无"))
    if alert_on is not None:
        lines.append("alert_label: %s" % (
            ("已标记（%s）" % (alert_reason or "-")) if alert_on else "无"))
    lines += [
        "",
    ]
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("  心跳已写入 %s" % path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="wpgz.json", help="要更新的配置文件（默认 wpgz.json）")
    ap.add_argument("--dry-run", action="store_true", help="只探活，不写文件")
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--retries", type=int, default=2, help="探活失败重试轮数（默认 2）")
    ap.add_argument("--summary", default="", help="把汇总写成 markdown 文件（给 GitHub Actions 用）")
    ap.add_argument("--heartbeat", default="", help="心跳文件路径：每次运行都写入时间和在线数，防止仓库 60 天无活动被停用定时任务")
    ap.add_argument("--state", default="", help="自动排位状态文件，默认与 json 同目录的 probe_state.json")
    args = ap.parse_args()

    print("① 抓取社区多仓里的金牌域名 ...")
    found = harvest()

    print("② 合并已知域名 + 主机名变体 ...")
    j_cand = variants(set(SEED["jinpai"]) | found)
    print("  金牌候选 %d 个" % len(j_cand))

    print("③ 探活 ...")
    gf = probe_ganfan(args.timeout)
    gf_ok, gf_dom = bool(gf), (gf[1] if gf else None)
    xd = probe_xingdong(args.timeout)
    xd_ok, xd_dom = bool(xd), (xd[1] if xd else None)
    j_alive = alive(j_cand, lambda d: probe_jinpai(d, args.timeout), "金牌", args.retries)

    j_real = list(j_alive)          # 实测结果（不含回退），用于判定和告警
    if not j_real:
        print("!! 金牌全部探活失败：要么域名全换，要么协议变了（需要重出 wp_gz_spider.jar）")
    if not j_alive:
        j_alive = SEED["jinpai"][:]

    print("④ 载入配置与状态 ...")
    with open(args.json, encoding="utf-8") as f:
        conf_cur = json.load(f)
    st_path = state_path_for(args.json, args.state)
    state = load_state(st_path)

    print("⑤ 巡检 ext 里写死域名的站点 ...")
    ext_rows = probe_ext_sites(conf_cur, max(5, args.timeout // 2))

    print("⑥ 实测采集站（api 为 http 的那批）...")
    col_rows, col_alive = probe_type1_sites(conf_cur, max(5, args.timeout // 2))

    print("⑦ 三个 App 后端结构指纹（干饭 / 行动 / 橘汁）...")
    new_fps, fp_changes, new_doms, rotations = probe_app_fingerprints(state, max(5, args.timeout // 2))

    print("⑧ 公开合集 jar 跟版监测 ...")
    jar_info = watch_public_jars(max(30, args.timeout * 2))

    print("⑨ 按实测结果排位（连续 %d 次失败后置，恢复自动回位）..." % DEMOTE_AFTER)
    conf_cur, home, demoted, moved, seen_alive = apply_order(
        conf_cur, state["home"], state["fails"], col_alive, state["seen_alive"])
    state["home"] = home
    state["seen_alive"] = seen_alive
    state["demoted"] = demoted
    state["fp"] = new_fps
    state["dom"] = new_doms

    alert_on = update_alert(state, jar_info, fp_changes)
    conf_cur = apply_alert_label(conf_cur, alert_on, state.get("alert_reason") or "")
    if not args.dry_run:
        save_state(st_path, state)
        print("  排位/告警状态已写入 %s" % st_path)

    print("⑩ 改写配置 ...")
    conf, conf_changed = rewrite(args.json, j_alive, args.dry_run, conf_cur)

    ok = gf_ok and bool(j_real)
    if args.summary:
        write_summary(args.summary, gf_ok, gf_dom, j_real, j_alive, conf_changed, ext_rows, xd_ok, xd_dom,
                      col_rows, demoted, jar_info, fp_changes, alert_on, state.get("alert_reason"),
                      rotations)
    if args.heartbeat:
        write_heartbeat(args.heartbeat, gf_ok, gf_dom, j_real, j_alive, ext_rows, xd_ok, xd_dom, col_rows,
                        demoted, jar_info, fp_changes, alert_on, state.get("alert_reason"), rotations)
    print("⑪ 完成。壳子里重新加载一次配置即可生效。")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
