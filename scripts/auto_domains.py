#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
瓜子 / 金牌 域名自动探活 + 自动改写 wpgz.json
=================================================
用法（在放 wpgz.json 的目录里执行）：

    python auto_domains.py                # 探活并直接改写 wpgz.json（会先备份）
    python auto_domains.py --dry-run      # 只看结果，不写文件
    python auto_domains.py --json tv.json # 指定要改的 json

流程：
 1. 从几个还在维护的社区多仓接口里抓 csp_Guazi / csp_JinPai 的 ext 域名；
 2. 补上 www./m./api./vip. 主机名变体；
 3. 逐个探活（金牌用真实签名接口探，瓜子用框架特征探），记录响应耗时；
 4. 按耗时排序，改写成 3 条线路（每条顺序错开），备份原文件后覆盖；
 5. 打印报告。两个站任一探活为 0 时退出码 1（方便监控报警）。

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

# 社区多仓：域名都是从这些地方的 ext 里流出来的，多写几个更保险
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
SEED = {
    "guazi": [
        "https://sdapi.wjwyms.com", "https://apinew.uozvr.com", "https://api.w32z7vtd.com",
        "https://apinew.qksov.com", "https://apinew.qwepe.com", "https://gzapi.45366fut.com",
        "https://gzapi.n55zw7th.com", "https://gzapi.tt9butrf.com", "https://gzapi.unggfd5u.com",
    ],
    "jinpai": [
        "https://www.sunnafh.com", "https://www.x8kb9k8.com", "https://www.jpyy.com",
        "https://m.sunnafh.com", "https://m.x8kb9k8.com", "https://m.jpyy.com",
        "https://x8kb9k8.com", "https://jpyy.com",
    ],
}

JP_KEY = "cb808529bae6b6be45ecfab29a4889bc"
JP_DEVICE = "63ffad23-a598-4f96-85d7-7bf5f3e4a0a2"

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

HOST_RE = re.compile(r'https?://[a-zA-Z0-9][a-zA-Z0-9.-]+\.[a-zA-Z]{2,10}')
VARIANT_PREFIX = ["www.", "m.", "api.", "vip."]


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA_PC})
    return urllib.request.urlopen(req, timeout=timeout, context=CTX).read().decode("utf-8", "ignore")


def harvest():
    """从社区多仓里挖 csp_Guazi / csp_JinPai 的 ext 域名。"""
    found = {"guazi": set(), "jinpai": set()}
    for u in SOURCES:
        try:
            text = fetch(u)
        except Exception as e:
            print("  [源失败] %s (%s)" % (u, type(e).__name__))
            continue
        hits = 0
        alias = {"guazi": ("csp_Guazi", "csp_Gz360", "瓜子"), "jinpai": ("csp_JinPai", "csp_Jpys", "金牌")}
        for kind in alias:
            for api in alias[kind]:
                for m in re.finditer(re.escape(api), text):
                    seg = text[m.start():m.start() + 700]
                    for h in HOST_RE.findall(seg):
                        h = h.rstrip("/")
                        if "github" in h or "raw." in h:
                            continue
                        found[kind].add(h)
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


def probe_guazi(base, timeout=8):
    """瓜子：同款后端根路径会返回 {"code":-1,"message":"不存在的路由",...}。"""
    t0 = time.time()
    try:
        req = urllib.request.Request(base + "/", headers={"User-Agent": UA_OK, "lang": "zh_cn"})
        body = urllib.request.urlopen(req, timeout=timeout, context=CTX).read()[:400].decode("utf-8", "ignore")
    except Exception:
        return None
    cost = time.time() - t0
    if "不存在的路由" in body or ('"code"' in body and '"message"' in body):
        return cost
    return None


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
    return lst[off:] + lst[:off]


def rewrite(path, guazi, jinpai, dry=False):
    with open(path, encoding="utf-8") as f:
        conf = json.load(f)
    changed = []
    g_cycles = [rotate(guazi, 0), rotate(guazi, min(3, len(guazi) - 1)), rotate(guazi, min(6, len(guazi) - 1))]
    j_cycles = [rotate(jinpai, 0), rotate(jinpai, min(2, len(jinpai) - 1)), rotate(jinpai, min(4, len(jinpai) - 1))]
    gi = ji = 0
    for site in conf.get("sites", []):
        api = site.get("api", "")
        if api == "csp_Guazi":
            new = g_cycles[gi % 3]
            gi += 1
        elif api == "csp_JinPai":
            new = j_cycles[ji % 3]
            ji += 1
        else:
            continue
        old = (site.get("ext") or {}).get("site") or []
        if old != new:
            changed.append((site.get("key"), len(old), len(new)))
            site["ext"] = {"site": new}
    if dry:
        print("  [dry-run] 将更新 %d 条线路" % len(changed))
        return conf, changed
    bak = path + ".bak"
    shutil.copyfile(path, bak)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(conf, f, ensure_ascii=False, indent=2)
    print("  已备份 %s，已写入 %s（%d 条线路更新）" % (bak, path, len(changed)))
    return conf, changed


def now_cst():
    """北京时间（UTC+8），不依赖 tzdata，Windows/Linux 通用。"""
    t = time.gmtime(time.time() + 8 * 3600)
    return time.strftime("%Y-%m-%d %H:%M:%S", t)


def write_summary(path, g_real, j_real, g_used, j_used, changed):
    ok = bool(g_real) and bool(j_real)
    lines = ["## 瓜子 / 金牌 域名探活汇总", ""]
    lines.append("时间：%s (北京时间)" % now_cst())
    lines.append("")
    lines.append("| 站点 | 实测在线 | 首选域名 |")
    lines.append("| --- | --- | --- |")
    lines.append("| 瓜子 | %d | %s |" % (len(g_real), g_real[0] if g_real else "-"))
    lines.append("| 金牌 | %d | %s |" % (len(j_real), j_real[0] if j_real else "-"))
    lines.append("")
    lines.append("状态：%s" % ("✅ 正常" if ok else "❌ 有站点全部探活失败，需要人工确认域名或协议"))
    if not g_real:
        lines.append("")
        lines.append("> 瓜子 0 个在线域名，本次已回退到内置种子域名写入（防止线路被清空），需人工排查。")
    if not j_real:
        lines.append("")
        lines.append("> 金牌 0 个在线域名，本次已回退到内置种子域名写入（防止线路被清空），需人工排查。")
    if changed:
        lines.append("")
        lines.append("本次更新线路：%s" % "、".join("%s(%d→%d)" % c for c in changed))
    if g_used:
        lines.append("")
        lines.append("瓜子写入域名：" + " ".join("`%s`" % d.replace("https://", "") for d in g_used))
    if j_used:
        lines.append("")
        lines.append("金牌写入域名：" + " ".join("`%s`" % d.replace("https://", "") for d in j_used))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("  汇总已写入 %s" % path)


def write_heartbeat(path, g_real, j_real, g_used, j_used):
    """每次运行都改写心跳文件：既防止公共仓库 60 天无活动被停用定时任务，也让仓库里能直接看到最近一次探活结果。"""
    ok = bool(g_real) and bool(j_real)
    lines = [
        "# 自动探活心跳（GitHub Actions 每天北京时间 06:30 更新）",
        "last_run: %s (Asia/Shanghai)" % now_cst(),
        "guazi_alive: %d" % len(g_real),
        "jinpai_alive: %d" % len(j_real),
        "guazi_first: %s" % (g_used[0] if g_used else "-"),
        "jinpai_first: %s" % (j_used[0] if j_used else "-"),
        "status: %s" % ("OK" if ok else "FAILED（有站点全部探不到，已回退种子域名，请看 Actions 汇总）"),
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
    args = ap.parse_args()

    print("① 抓取社区多仓里的域名 ...")
    found = harvest()

    print("② 合并已知域名 + 主机名变体 ...")
    g_cand = variants(set(SEED["guazi"]) | found["guazi"])
    j_cand = variants(set(SEED["jinpai"]) | found["jinpai"])
    print("  瓜子候选 %d 个，金牌候选 %d 个" % (len(g_cand), len(j_cand)))

    print("③ 探活 ...")
    g_alive = alive(g_cand, lambda d: probe_guazi(d, args.timeout), "瓜子", args.retries)
    j_alive = alive(j_cand, lambda d: probe_jinpai(d, args.timeout), "金牌", args.retries)

    g_real, j_real = list(g_alive), list(j_alive)          # 实测结果（不含回退），用于判定和告警
    if not g_real:
        print("!! 瓜子全部探活失败：要么域名全换，要么协议变了（需要重出 jar）")
    if not j_real:
        print("!! 金牌全部探活失败：同上")
    if not g_alive:
        g_alive = SEED["guazi"][:]
    if not j_alive:
        j_alive = SEED["jinpai"][:]

    print("④ 改写配置 ...")
    _, conf_changed = rewrite(args.json, g_alive, j_alive, args.dry_run)

    ok = bool(g_real) and bool(j_real)
    if args.summary:
        write_summary(args.summary, g_real, j_real, g_alive, j_alive, conf_changed)
    if args.heartbeat:
        write_heartbeat(args.heartbeat, g_real, j_real, g_alive, j_alive)
    print("⑤ 完成。壳子里重新加载一次配置即可生效。")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
