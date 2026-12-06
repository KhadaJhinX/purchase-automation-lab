#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
阿里云轻量应用服务器 38 元 / 68 元 抢购工具  ——  aliyun-sniper
纯标准库实现，不需要 pip install 任何东西。

核心思路（和腾讯云那套不一样，别搞混）：
  腾讯云  : 秒杀走 act-api/dianshi/do-goods，纯接口就能下成单。
  阿里云  : 下单必须登录态 + common-buy 下单页，接口层只做「看」不做「下」。
            所以本工具把能力拆成两条腿：
              ① 接口层（无登录可用）：查场次、查库存余量、查实时价格  → 决定「什么时候点」
              ② 页面层（要登录）：CDP 驱动你自己的 Chrome 去点、去确认  → 决定「点下去」
            接口层能拿到「库存 progress」，这是群里流传的攻略里没有的东西，
            所以不用瞎点：只在 progress < 100 的那一刻出手。

子命令
  selftest                      内置自检（离线，不需要网络）
  probe                         三个端点连通性 + 时钟偏移
  inventory [--activity ID]     场次时间表 + 各场已售百分比
  price [--region R] [--months N] [--spec V] [--json]
                                实时价格（无需登录）
  doctor                        体检：能不能开火
  watch [--interval 0.8]        盯库存，售罄→补货立刻报
  discover [--url U]            从活动页扒 activityId / 商品参数
  snipe --at HH:MM:SS           到点开火（调 aliyun_ui.js 驱动浏览器）
  order                         看最近一次开火的下单结果

所有金额在阿里云接口里单位是「分」，本工具统一 /100 显示成元。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")
LOGS = os.path.join(HERE, "logs")
CONFIG_PATH = os.path.join(STATE, "config.json")
RESULT_DIR = os.path.join(STATE, "runs")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

BASE = "https://t.aliyun.com"
EP_PRICE = BASE + "/abs/promotion/queryPrice"
EP_INVENTORY = BASE + "/abs/promotion/queryActivityInventory"
ACTIVITY_URL = "https://www.aliyun.com/minisite/goods"

H_COMMON = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Origin": "https://www.aliyun.com",
    "Referer": ACTIVITY_URL,
}

# ---------------------------------------------------------------- 商品字典
# commodityId / specCode 从活动页真实 queryPrice 请求体里扒出来的（2026-11-27 验证）
COMMODITY_ID = 10000014831
SPEC_CODE = "swas"
APP_IMAGE = "9caeef89ed3d4c518fbebdb470640280"   # 宝塔Linux面板

REGIONS = {
    "cn-hangzhou": "华东1（杭州）",
    "cn-shanghai": "华东2（上海）",
    "cn-beijing": "华北2（北京）",
    "cn-shenzhen": "华南1（深圳）",
    "cn-chengdu": "西南1（成都）",
    "cn-wuhan-lr": "华中1（武汉-本地地域）",
    "cn-guangzhou": "华南3（广州）",
    "cn-zhangjiakou": "华北3（张家口）",
}

# version_type 值 = 套餐配置; 名字随便写，接口只认 value
SPECS = {
    "2c2g200m": ("swas.s.c2m2s40b1.linux", "2 核 vCPU|2 GB 内存|40 GB ESSD|200 Mbps 限峰值带宽"),
    "2c0.5g": ("swas.s.c2m05s20b1.linux", "2 核 vCPU|0.5 GB 内存|20 GB ESSD|200 Mbps 限峰值带宽"),
    "2c1g": ("swas.s.c2m1s40b1.linux", "2 核 vCPU|1 GB 内存|40 GB ESSD|200 Mbps 限峰值带宽"),
}

DEFAULT_CFG = {
    "activity_ids": [1913055633380818],
    "activity_url": ACTIVITY_URL,
    "commodity_id": COMMODITY_ID,
    "spec": "2c2g200m",
    "regions": ["cn-hangzhou", "cn-beijing", "cn-shanghai"],
    "months": 12,
    "target_price": 38.0,          # 元；下单页价格 <= 这个值才算抢到
    "fallback_price": 68.0,        # 元；38 抢不到时这个价也接受，设 null 关闭
    "user_code": "",               # 推广码，别人的攻略里带 mqqk4aei，别替别人赚佣金
    "prefer": "grab",              # grab=优先"立即抢购"按钮, buy=优先"立即购买"
    "cdp_endpoint": "http://127.0.0.1:9222",
    "lead_ms": 2000,               # 提前多少毫秒开点（浏览器内部计时）
    "warmup_sec": 45,              # 提前多少秒把浏览器拉起来预热页面（页面加载要 5~12s）
    "max_click_ms": 45000,         # 最多连点到什么时候
}


# ---------------------------------------------------------------- 基础设施
def now_ms() -> int:
    return int(time.time() * 1000)


def load_cfg() -> dict:
    cfg = dict(DEFAULT_CFG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print(f"  [warn] 配置读不了（{e}），先用默认值")
    return cfg


def save_cfg(cfg: dict) -> None:
    os.makedirs(STATE, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def http_json(url: str, data: bytes | None = None, timeout: float = 15.0,
              headers: dict | None = None) -> tuple[dict, dict]:
    """返回 (json, meta)。meta 里有 http 状态、耗时、服务器 Date 头。"""
    h = dict(H_COMMON)
    if headers:
        h.update(headers)
    if data is not None:
        h["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    req = urllib.request.Request(url, data=data, headers=h)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            meta = {
                "http": r.status,
                "ms": round((time.time() - t0) * 1000, 1),
                "date": r.headers.get("Date"),
                "len": len(raw),
            }
            return json.loads(raw.decode("utf-8", "replace")), meta
    except urllib.error.HTTPError as e:
        body = e.read()[:400].decode("utf-8", "replace")
        return {"success": False, "code": f"HTTP_{e.code}", "message": body}, {
            "http": e.code, "ms": round((time.time() - t0) * 1000, 1),
            "date": e.headers.get("Date") if e.headers else None, "len": len(body)}
    except Exception as e:
        return {"success": False, "code": "NET_ERROR", "message": str(e)[:180]}, {
            "http": 0, "ms": round((time.time() - t0) * 1000, 1), "date": None, "len": 0}


def server_offset_ms(date_header: str | None) -> int | None:
    """用响应头 Date 反推服务器比本机快/慢多少毫秒。"""
    if not date_header:
        return None
    try:
        from email.utils import parsedate_to_datetime
        srv = parsedate_to_datetime(date_header)
        if srv.tzinfo is None:
            srv = srv.replace(tzinfo=timezone.utc)
        return int(srv.timestamp() * 1000 - now_ms())
    except Exception:
        return None


def fmt_money(cents) -> str:
    if cents is None:
        return "—"
    try:
        return f"¥{float(cents) / 100.0:.2f}"
    except Exception:
        return str(cents)


def fmt_ts(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%m-%d %H:%M:%S")
    except Exception:
        return str(ms)


def money(cents) -> float:
    try:
        return round(float(cents) / 100.0, 2)
    except Exception:
        return 0.0


# ---------------------------------------------------------------- 价格请求体
def build_price_param(cfg: dict, region: str, months: int | None = None,
                      spec: str | None = None) -> str:
    months = months or cfg["months"]
    spec_key = spec or cfg["spec"]
    ver, ver_name = SPECS.get(spec_key, SPECS["2c2g200m"])
    rname = REGIONS.get(region, region)
    unit = "Year" if months % 12 == 0 and months >= 12 else "Month"
    duration = str(months // 12 if unit == "Year" else months)

    body = {
        "commodityId": cfg["commodity_id"],
        "commodities": [{
            "couponNum": "default",
            "orderType": "BUY",
            "components": [
                {"componentCode": "instance_type", "componentName": "实例类型",
                 "instanceProperty": [{"code": "instance_type", "name": "服务器实例", "value": "server"}]},
                {"componentCode": "datadisk_type", "componentName": "数据盘类型",
                 "instanceProperty": [{"code": "datadisk_type", "name": "数据盘", "value": "essddatadisk"}]},
                {"componentCode": "region", "componentName": "地域",
                 "instanceProperty": [{"code": "region", "name": rname, "value": region}]},
                {"componentCode": "image_type", "componentName": "镜像类型",
                 "instanceProperty": [{"code": "image_type", "name": "应用镜像", "value": "appimage"}]},
                {"componentCode": "app_image", "componentName": "应用镜像",
                 "instanceProperty": [{"code": "app_image", "name": "宝塔Linux面板", "value": APP_IMAGE}]},
                {"componentCode": "version_type", "componentName": "套餐配置",
                 "instanceProperty": [{"code": "version_type", "name": ver_name, "value": ver}]},
                {"componentCode": "data_disk", "componentName": "数据盘",
                 "instanceProperty": [{"priceUnit": "", "code": "data_disk", "name": "0 GB",
                                       "displayUnit": "GB", "value": 0}]},
            ],
            "quantity": 1,
            "specCode": SPEC_CODE,
            "chargeType": "PREPAY",
            "pricingCycleTitle": "年" if unit == "Year" else "月",
            "duration": duration,
            "orderParams": {"queryGetCouponActivity": True,
                            "order_created_by": "merak",
                            "pricing_trigger_type": "default"},
            "chargeTypeTitle": "预付费",
            "commodityCode": SPEC_CODE,
            "autoRenew": False,
            "pricingCycle": unit,
            "config": {"orderType": "BUY", "supportAutoRenew": True,
                       "per_user_max_num": {"value": "60"},
                       "product_code": {"value": SPEC_CODE},
                       "pipCode": {"value": SPEC_CODE}},
        }],
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def parse_price(d: dict) -> dict:
    """把 queryPrice 的响应压成好读的几个数（全部 /100 成元）。"""
    out = {"ok": False, "final": None, "stand": None, "list": None,
           "activity": None, "raw_hint": None}
    if not d.get("success"):
        out["raw_hint"] = str(d.get("message"))[:120]
        return out
    items = (d.get("data") or {}).get("articleItemResults") or []
    if not items:
        out["raw_hint"] = "articleItemResults 为空"
        return out
    a = items[0]
    out["ok"] = True
    out["final"] = money(a.get("settlement", {}).get("settlementPrice"))
    out["stand"] = money(a.get("standDiscountPrice"))
    out["list"] = money(a.get("depreciateInfo", {}).get("listPrice"))
    fa = a.get("depreciateInfo", {}).get("finalActivity") or {}
    out["activity"] = fa.get("activityName")
    out["fee"] = money(fa.get("finalFee")) if fa.get("finalFee") else None
    out["item"] = a.get("articleItemName")
    return out


# ---------------------------------------------------------------- 子命令
def cmd_selftest(args) -> int:
    print("=" * 78)
    print(" aliyun-sniper 自检（离线）")
    print("=" * 78)
    ok = fail = 0
    def check(name, cond, detail=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  [PASS] {name}" + (f"  {detail}" if detail else ""))
        else:
            fail += 1
            print(f"  [FAIL] {name}  {detail}")

    # 1 金额换算
    check("金额 /100", money(6800) == 68.0 and money(38000) == 380.0, "6800→68.00")
    check("金额 None", money(None) == 0.0)
    check("fmt_money", fmt_money(6800) == "¥68.00")

    # 2 配置默认值完整
    for k in DEFAULT_CFG:
        check(f"默认配置含 {k}", k in DEFAULT_CFG)

    # 3 请求体结构
    cfg = dict(DEFAULT_CFG)
    p = build_price_param(cfg, "cn-hangzhou", 12, "2c2g200m")
    j = json.loads(p)
    check("commodityId 正确", j["commodityId"] == COMMODITY_ID, str(j["commodityId"]))
    c = j["commodities"][0]
    check("specCode=swas", c["specCode"] == "swas")
    check("chargeType=PREPAY", c["chargeType"] == "PREPAY")
    codes = [x["componentCode"] for x in c["components"]]
    need = {"instance_type", "datadisk_type", "region", "image_type",
            "app_image", "version_type", "data_disk"}
    check("7 个 component 齐全", need == set(codes), str(sorted(codes)))
    vt = [x for x in c["components"] if x["componentCode"] == "version_type"][0]
    check("套餐值正确", vt["instanceProperty"][0]["value"] == "swas.s.c2m2s40b1.linux")
    rg = [x for x in c["components"] if x["componentCode"] == "region"][0]
    check("地域值正确", rg["instanceProperty"][0]["value"] == "cn-hangzhou")
    check("12 月 → Year/1", c["pricingCycle"] == "Year" and c["duration"] == "1",
          f'{c["pricingCycle"]}/{c["duration"]}')
    j6 = json.loads(build_price_param(cfg, "cn-beijing", 6, "2c2g200m"))
    c6 = j6["commodities"][0]
    check("6 月 → Month/6", c6["pricingCycle"] == "Month" and c6["duration"] == "6")
    j36 = json.loads(build_price_param(cfg, "cn-shanghai", 36))
    check("36 月 → Year/3", j36["commodities"][0]["duration"] == "3")

    # 4 价格解析
    fake = {"success": True, "data": {"articleItemResults": [{
        "settlement": {"settlementPrice": 6800},
        "standDiscountPrice": 38000.0,
        "depreciateInfo": {"listPrice": 54000,
                           "finalActivity": {"activityName": "新用户1年79元", "finalFee": 7900}},
        "articleItemName": "轻量应用服务器"}]}}
    r = parse_price(fake)
    check("价格解析 final=68", r["final"] == 68.0, str(r["final"]))
    check("价格解析 list=540", r["list"] == 540.0, str(r["list"]))
    check("价格解析 activity", "79元" in (r["activity"] or ""))
    check("失败响应不算成功", parse_price({"success": False, "message": "x"})["ok"] is False)
    check("空 articleItemResults 不算成功",
          parse_price({"success": True, "data": {}})["ok"] is False)

    # 5 库存解析
    inv = {"success": True, "data": {"1913055633380818": [
        {"progress": 100.0, "startTime": 1795744800000, "endTime": 1795752000000},
        {"progress": 37.5, "startTime": 1795762800000, "endTime": 1795770000000}]}}
    rows = parse_inventory(inv, "1913055633380818")
    check("库存解析 2 场", len(rows) == 2)
    check("progress 原样", rows[0]["progress"] == 100.0 and rows[1]["progress"] == 37.5)
    check("startTime 解析", rows[0]["start"] == 1795744800000)
    check("空 data 不炸", parse_inventory({"success": True, "data": {}}, "9") == [])
    check("失败不炸", parse_inventory({"success": False}, "9") == [])

    # 6 时间工具
    check("fmt_ts", fmt_ts(1795744800000).startswith("11-27 10:00"),
          fmt_ts(1795744800000))
    check("server_offset 无头返回 None", server_offset_ms(None) is None)

    # 7 场次挑选
    t = pick_next_session([{"start": 1000, "end": 2000, "progress": 100.0},
                           {"start": 5000, "end": 6000, "progress": 0.0}], 3000)
    check("pick_next 选未来场", t is not None and t["start"] == 5000)
    check("pick_next 全过期返回 None",
          pick_next_session([{"start": 1, "end": 2, "progress": 0.0}], 9999) is None)

    # 8 目标价判定
    check("38 命中", hit_target(38.0, 38.0, 68.0) == "target")
    check("68 算保底", hit_target(68.0, 38.0, 68.0) == "fallback")
    check("119 不算", hit_target(119.0, 38.0, 68.0) is None)
    check("空价不算", hit_target(None, 38.0, 68.0) is None)

    print("-" * 78)
    print(f"  结果：{ok} PASS / {fail} FAIL")
    print("=" * 78)
    return 0 if fail == 0 else 1


def parse_inventory(d: dict, activity_id) -> list:
    if not d.get("success"):
        return []
    rows = (d.get("data") or {}).get(str(activity_id)) or []
    out = []
    for r in rows:
        out.append({
            "progress": float(r.get("progress") or 0.0),
            "start": int(r.get("startTime") or 0),
            "end": int(r.get("endTime") or 0),
        })
    out.sort(key=lambda x: x["start"])
    return out


def pick_next_session(rows: list, at_ms: int) -> dict | None:
    for r in rows:
        if r["end"] > at_ms:
            return r
    return None


def hit_target(price: float | None, target: float, fallback: float | None) -> str | None:
    if price is None:
        return None
    if price <= target + 1e-9:
        return "target"
    if fallback is not None and price <= fallback + 1e-9:
        return "fallback"
    return None


def cmd_probe(args) -> int:
    cfg = load_cfg()
    print("=" * 78)
    print(" 端点连通性")
    print("=" * 78)
    rows = []

    def one(name, fn):
        t0 = time.time()
        try:
            d, meta = fn()
            rows.append((name, meta["http"], meta["ms"], d.get("code"), meta["len"]))
            return meta
        except Exception as e:
            rows.append((name, 0, round((time.time() - t0) * 1000, 1), f"ERR {e}"[:40], 0))
            return None

    m_inv = one("库存 queryActivityInventory",
                lambda: http_json(f"{EP_INVENTORY}?activityIds={cfg['activity_ids'][0]}&preView=true"))
    m_pr = one("价格 queryPrice",
               lambda: http_json(EP_PRICE,
                                 urllib.parse.urlencode(
                                     {"param": build_price_param(cfg, cfg["regions"][0])}).encode()))
    one("活动页 minisite/goods",
        lambda: (lambda r: (json.loads('{"code":"HTML"}'), {"http": r[0], "ms": r[1],
                                                            "len": r[2], "date": None}))(
            _fetch_head(cfg["activity_url"])))

    print(f"  {'端 点':38} {'HTTP':>5} {'耗时':>9}  code / 长度")
    for name, http, ms, code, ln in rows:
        print(f"  {name:38} {http:>5} {ms:>8.0f}ms  {code} / {ln}")

    off = server_offset_ms(m_inv["date"]) if m_inv else None
    if off is not None:
        sign = "+" if off >= 0 else ""
        verdict = "OK" if abs(off) < 1500 else "偏差大，到点会提前/滞后"
        print(f"\n  时钟：服务器比本机 {sign}{off}ms  （{verdict}）")
    ok = all(r[1] == 200 for r in rows[:2])
    print(f"\n  结论：{'核心接口都通' if ok else '有接口不通，先查网络'}")
    return 0 if ok else 1


def _fetch_head(url: str, timeout: float = 12.0):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "zh-CN,zh;q=0.9"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return r.status, round((time.time() - t0) * 1000, 1), len(raw)


def cmd_inventory(args) -> int:
    cfg = load_cfg()
    ids = [args.activity] if args.activity else cfg["activity_ids"]
    url = f"{EP_INVENTORY}?activityIds={','.join(str(i) for i in ids)}&preView=true"
    d, meta = http_json(url)
    if not d.get("success"):
        print(f"  查询失败：{d.get('code')} {str(d.get('message'))[:100]}")
        return 1
    at = now_ms()
    print("=" * 78)
    print(f" 场次与库存   （查询耗时 {meta['ms']}ms）")
    print("=" * 78)
    any_row = False
    for aid in ids:
        rows = parse_inventory(d, aid)
        if not rows:
            print(f"  activity {aid}：接口没返回场次（id 可能失效）")
            continue
        any_row = True
        print(f"\n  activity {aid}：")
        print(f"    {'场次':26} {'已售':>7}   {'状态':12} 倒计时")
        for r in rows:
            p = r["progress"]
            if p >= 100.0:
                state = "售罄"
            elif p <= 0.0:
                state = "未开始/满货"
            else:
                state = "有货"
            if at < r["start"]:
                cd = f"还有 {_hms(r['start'] - at)}"
            elif at <= r["end"]:
                cd = f"进行中，剩 {_hms(r['end'] - at)}"
            else:
                cd = "已结束"
            print(f"    {fmt_ts(r['start'])} → {fmt_ts(r['end'])[6:]:17} "
                  f"{p:6.1f}%  {state:12} {cd}")
    if not any_row:
        return 1
    print("\n  提示：progress 是「已售百分比」，100% = 售罄；掉下来就是补货了。")
    return 0


def _hms(ms: int) -> str:
    s = max(0, int(ms / 1000))
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if h:
        return f"{h}时{m:02d}分{s:02d}秒"
    if m:
        return f"{m}分{s:02d}秒"
    return f"{s}秒"


def cmd_price(args) -> int:
    cfg = load_cfg()
    regions = [args.region] if args.region else cfg["regions"]
    months = args.months or cfg["months"]
    spec = args.spec or cfg["spec"]
    print("=" * 78)
    print(f" 实时价格  套餐={spec}  时长={months}月  目标={cfg['target_price']}元")
    print("=" * 78)
    print(f"  {'地域':16} {'到手价':>10} {'标准价':>10} {'原价':>10}  活动")
    results = {}

    def one(rc):
        data = urllib.parse.urlencode({"param": build_price_param(cfg, rc, months, spec)}).encode()
        d, meta = http_json(EP_PRICE, data)
        return rc, parse_price(d), meta

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(regions))) as ex:
        for rc, p, meta in ex.map(one, regions):
            results[rc] = p
            name = REGIONS.get(rc, rc)
            if not p["ok"]:
                print(f"  {name:16} {'—':>10} {'—':>10} {'—':>10}  {p.get('raw_hint')}")
                continue
            flag = ""
            ht = hit_target(p["final"], cfg["target_price"], cfg["fallback_price"])
            if ht == "target":
                flag = "  ★ 目标价！"
            elif ht == "fallback":
                flag = "  ○ 保底价"
            print(f"  {name:16} {fmt_money(int(p['final']*100)):>10} "
                  f"{fmt_money(int((p['stand'] or 0)*100)):>10} "
                  f"{fmt_money(int((p['list'] or 0)*100)):>10}  "
                  f"{(p.get('activity') or '')[:26]}{flag}")
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    print("\n  说明：到手价是接口当前算出来的成交价；抢购场次开始后它会跳到活动价。")
    return 0


def cmd_doctor(args) -> int:
    cfg = load_cfg()
    print("=" * 78)
    print(" 开火前体检")
    print("=" * 78)
    problems, warns = [], []

    # 1 连通 + 时钟
    d_inv, m_inv = http_json(f"{EP_INVENTORY}?activityIds={cfg['activity_ids'][0]}&preView=true")
    off = server_offset_ms(m_inv["date"])
    if m_inv["http"] != 200:
        problems.append(f"库存接口不通（HTTP {m_inv['http']}）")
    if off is None:
        warns.append("拿不到服务器时间，无法校准时钟")
    elif abs(off) > 1500:
        warns.append(f"本机时钟与阿里云差 {off}ms，建议校时（w32tm /resync 或 chronyc makestep）")
    ok1 = "✓" if m_inv["http"] == 200 else "✗"
    print(f"  [1] 库存接口   {ok1} HTTP {m_inv['http']}  {m_inv['ms']}ms"
          + (f"  时钟 {off:+d}ms" if off is not None else ""))

    # 2 activityId 还有没有场次
    rows = parse_inventory(d_inv, cfg["activity_ids"][0])
    if not rows:
        problems.append(f"activity {cfg['activity_ids'][0]} 没返回场次 → id 失效，跑 discover 重新抓")
        print(f"  [2] 场次       ✗ 无数据")
    else:
        at = now_ms()
        nxt = pick_next_session(rows, at)
        if nxt:
            if at < nxt["start"]:
                when = f"下一场 {fmt_ts(nxt['start'])}（还有 {_hms(nxt['start']-at)}）"
            else:
                when = (f"正在场次 {fmt_ts(nxt['start'])} 内（剩 {_hms(nxt['end']-at)}），"
                        f"已售 {nxt['progress']:.1f}%")
            print(f"  [2] 场次       ✓ {len(rows)} 场，{when}")
        else:
            print(f"  [2] 场次       ✓ {len(rows)} 场，今天已全部结束")
        if not nxt:
            problems.append("今日场次已全部结束，等明天")

    # 3 价格接口 + 商品参数是否还认
    data = urllib.parse.urlencode({"param": build_price_param(cfg, cfg["regions"][0])}).encode()
    d_pr, m_pr = http_json(EP_PRICE, data)
    p = parse_price(d_pr)
    if not p["ok"]:
        problems.append(f"价格接口不认这套商品参数：{p.get('raw_hint')}")
        print(f"  [3] 价格接口   ✗ {p.get('raw_hint')}")
    else:
        print(f"  [3] 价格接口   ✓ 当前到手 {fmt_money(int(p['final']*100))}"
              f"（原价 {fmt_money(int((p['list'] or 0)*100))}）")

    # 4 浏览器 / CDP
    cdp_ok, cdp_msg = _check_cdp(cfg["cdp_endpoint"])
    print(f"  [4] 浏览器 CDP {'✓' if cdp_ok else '✗'} {cdp_msg}")
    if not cdp_ok:
        warns.append("CDP 没连上：开火前要先按 README 用 --remote-debugging-port 启动 Chrome，"
                     "否则只能用 F12 直贴脚本（page-snippet.js）")

    # 5 结论
    print("-" * 78)
    for w in warns:
        print(f"  [警告] {w}")
    if problems:
        for pb in problems:
            print(f"  [阻断] {pb}")
        print("\n  结论：暂不能开火。先把上面的阻断项解决。")
        return 1
    print("\n  结论：可以开火。命令：./run.sh snipe --at HH:MM:SS")
    return 0


def _check_cdp(endpoint: str) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(endpoint.rstrip("/") + "/json/version", timeout=4) as r:
            j = json.loads(r.read())
            return True, f"{j.get('Browser', '?')} @ {endpoint}"
    except Exception as e:
        return False, f"连不上 {endpoint}（{type(e).__name__}）"


def cmd_watch(args) -> int:
    cfg = load_cfg()
    aid = args.activity or cfg["activity_ids"][0]
    interval = args.interval
    print("=" * 78)
    print(f" 盯库存  activity={aid}  间隔={interval}s   Ctrl-C 退出")
    print("=" * 78)
    last_state = {}
    prev_progress = {}
    started = now_ms()
    n = 0
    try:
        while True:
            n += 1
            d, meta = http_json(f"{EP_INVENTORY}?activityIds={aid}&preView=true", timeout=6)
            rows = parse_inventory(d, aid)
            at = now_ms()
            stamp = datetime.now().strftime("%H:%M:%S")
            if not rows:
                print(f"  [{stamp}] #{n} 无场次数据（code={d.get('code')}）")
            else:
                parts = []
                for r in rows:
                    key = r["start"]
                    p = r["progress"]
                    st = "售罄" if p >= 100 else ("有货" if p > 0 else "满货")
                    parts.append(f"{fmt_ts(r['start'])[6:]} {p:5.1f}% {st}")
                    # 状态翻转报警
                    if key in last_state and last_state[key] != st:
                        print(f"  >>> [{stamp}] 状态变化 {fmt_ts(key)[6:]}："
                              f"{last_state[key]} → {st}   <<<")
                    last_state[key] = st
                    if key in prev_progress and p != prev_progress[key]:
                        delta = p - prev_progress[key]
                        if delta > 0:
                            print(f"  >>> [{stamp}] {fmt_ts(key)[6:]} 被买走 "
                                  f"{delta:.1f}%，剩 {100 - p:.1f}%   <<<")
                        elif delta < 0:
                            print(f"  >>> [{stamp}] {fmt_ts(key)[6:]} 补货！"
                                  f"已售 {p:.1f}%（少了 {abs(delta):.1f}%）   <<<")
                    prev_progress[key] = p
                if n % 10 == 1:
                    print(f"  [{stamp}] #{n} {meta['ms']:.0f}ms  " + " | ".join(parts))
            if args.duration and (now_ms() - started) > args.duration * 1000:
                print(f"  到时退出（共查了 {n} 轮）。")
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n  已停止。")
    return 0


def cmd_discover(args) -> int:
    """从活动页 HTML/JS 里扒 activityId 与可能的商品码。"""
    cfg = load_cfg()
    url = args.url or cfg["activity_url"]
    print("=" * 78)
    print(f" discover  {url}")
    print("=" * 78)
    found = {}

    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
        with urllib.request.urlopen(req, timeout=25) as r:
            html = r.read().decode("utf-8", "replace")
    except Exception as e:
        print(f"  拉页面失败：{e}")
        return 1
    print(f"  页面 {len(html)} 字节")

    # activityId
    acts = set()
    for pat in (r'activityIds?["\']?\s*[:=]\s*["\']?(\d{15,20})',
                r'queryActivityInventory\?activityIds=(\d{15,20})',
                r'"activityId"\s*:\s*"?(\d{15,20})'):
        acts.update(re.findall(pat, html))
    if acts:
        found["activity_ids"] = sorted(acts)
        print(f"  activityId：{', '.join(sorted(acts))}")

    # common-buy 商品码
    codes = set(re.findall(r'commodityCode=([A-Za-z0-9_.]+)', html))
    if codes:
        found["commodity_codes"] = sorted(codes)
        print(f"  commodityCode：{', '.join(sorted(codes))}")
    swas = [c for c in codes if c.startswith("swas")]
    if swas:
        print(f"  → 轻量相关：{swas}")

    # specCode / version_type
    specs = set(re.findall(r'swas\.s\.[a-z0-9]+\.[a-z]+', html))
    if specs:
        found["specs"] = sorted(specs)
        print(f"  version_type：{len(specs)} 个 → {', '.join(sorted(specs)[:8])}")

    if "activity_ids" not in found:
        print("  ✗ 静态 HTML 里没有 activityId（页面是 JS 渲染的，真正的活动号在运行时才请求）")
        # 能连上浏览器就自动改用浏览器抓，省得用户记两条命令
        cdp = cfg.get("cdp_endpoint") or "http://127.0.0.1:9222"
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "samples", "discover-cdp.js")
        if _check_cdp(cdp) and shutil.which("node") and os.path.exists(script):
            print("    → 浏览器可用，自动改用浏览器抓一遍…\n")
            try:
                subprocess.run(["node", script, url], check=False)
            except Exception as e:
                print(f"    自动抓取失败：{e}")
        else:
            print("    → 让浏览器跑一遍再抓（需要先带调试端口启动浏览器）：")
            print("      node samples/discover-cdp.js <活动页URL>")

    # 顺手验证 activityId 是否还有场次
    if found.get("activity_ids"):
        print("\n  验证这些 activityId 还有没有场次：")
        ids = ",".join(found["activity_ids"])
        d, meta = http_json(f"{EP_INVENTORY}?activityIds={ids}&preView=true")
        for aid in found["activity_ids"]:
            rows = parse_inventory(d, aid)
            if rows:
                print(f"    {aid}: {len(rows)} 场，"
                      f"下一场 {fmt_ts(pick_next_session(rows, now_ms())['start']) if pick_next_session(rows, now_ms()) else '无'}")
            else:
                print(f"    {aid}: 无场次（已失效）")
        best = [a for a in found["activity_ids"] if parse_inventory(d, a)]
        if best:
            cfg["activity_ids"] = best
            save_cfg(cfg)
            print(f"  → 已写回配置：activity_ids={best}")

    if args.save and found:
        print(f"  → {CONFIG_PATH}")
    return 0


def cmd_snipe(args) -> int:
    cfg = load_cfg()
    aid = cfg["activity_ids"][0]

    # 1 确定目标时刻
    if args.at:
        d, _ = http_json(f"{EP_INVENTORY}?activityIds={aid}&preView=true")
        rows = parse_inventory(d, aid)
        at = now_ms()
        target = None
        for r in rows:
            if r["end"] <= at:
                continue
            label = datetime.fromtimestamp(r["start"] / 1000).strftime("%H:%M:%S")
            if label == args.at or label.startswith(args.at):
                target = r
                break
        if target is None:
            if getattr(args, "force", False):
                # --force：接口还没放出这场，或活动临时加场，按你给的时间点自己算
                hh, mm, ss = (int(x) for x in args.at.split(":"))
                fire = datetime.now().replace(hour=hh, minute=mm, second=ss, microsecond=0)
                f_ms = int(fire.timestamp() * 1000)
                target = {"start": f_ms, "end": f_ms + 2 * 3600 * 1000, "progress": 0.0}
                print(f"  [force] 场次表里没有 {args.at}，按你给的时间开火")
            else:
                print(f"  场次表里找不到 {args.at}。今天有：")
                for r in rows:
                    print("   ", datetime.fromtimestamp(r["start"] / 1000).strftime("%H:%M:%S"))
                print("  （确实要在这个时间点跑：加 --force）")
                return 1
    else:
        d, _ = http_json(f"{EP_INVENTORY}?activityIds={aid}&preView=true")
        rows = parse_inventory(d, aid)
        target = pick_next_session(rows, now_ms())
        if target is None:
            print("  今天没有未结束的场次了。")
            return 1

    start_ms = target["start"]
    warmup = args.warmup if args.warmup is not None else cfg["warmup_sec"]
    launch_at = start_ms - int(warmup) * 1000
    print("=" * 78)
    print(f" 开火计划  场次 {fmt_ts(start_ms)}  （每场 2 小时，期间可补货）")
    print(f"  提前 {warmup}s 拉起浏览器预热；浏览器内部再提前 {cfg['lead_ms']}ms 开点")
    print(f"  目标价 ≤{cfg['target_price']}元"
          + (f"  保底价 ≤{cfg['fallback_price']}元" if cfg.get('fallback_price') else ""))
    print("=" * 78)

    # 2 预热等待：这段时间只观察库存，到点才拉浏览器
    at0 = now_ms()
    if at0 < launch_at:
        print(f"  等待预热（{_hms(launch_at - at0)}后启动浏览器）…")
    else:
        print("  已过预热点，立即启动浏览器。")
    last_p = None
    last_beat = 0
    while True:
        left = launch_at - now_ms()
        if left <= 0:
            break
        try:
            d2, _ = http_json(f"{EP_INVENTORY}?activityIds={aid}&preView=true", timeout=5)
            r2 = [x for x in parse_inventory(d2, aid) if x["start"] == start_ms]
            if r2:
                p2 = r2[0]["progress"]
                if p2 != last_p:
                    last_p = p2
                    print(f"    [{datetime.now():%H:%M:%S}] 已售 {p2:.1f}%"
                          f"  距预热启动 {_hms(left)}")
        except Exception:
            pass
        # 每 30s 报一次平安，避免长时间静默
        if now_ms() - last_beat > 30000:
            last_beat = now_ms()
            print(f"    [{datetime.now():%H:%M:%S}] 待命中  距预热启动 {_hms(left)}")
        time.sleep(min(3.0, max(0.2, (left - 3000) / 1000)))

    # 3 起手：调浏览器脚本
    js = os.path.join(HERE, "aliyun_ui.js")
    if not os.path.exists(js):
        print(f"  找不到 {js}")
        return 1
    max_ms = getattr(args, "max_ms", None) or cfg["max_click_ms"]
    lead = getattr(args, "lead", None)
    if lead is None:
        lead = cfg["lead_ms"]
    prefer = getattr(args, "prefer", None) or cfg.get("prefer", "grab")
    url = getattr(args, "url", None) or cfg["activity_url"]
    cmd = ["node", js, "snipe",
           "--cdp", cfg["cdp_endpoint"],
           "--url", url,
           "--match", args.match or "2核2G",
           "--target", str(cfg["target_price"]),
           "--max-ms", str(max_ms),
           "--at", str(start_ms),
           "--lead", str(lead),
           "--prefer", prefer]
    if cfg.get("fallback_price"):
        cmd += ["--fallback", str(cfg["fallback_price"])]
    if getattr(args, "min_price", None):
        cmd += ["--min-price", str(args.min_price)]
    print("\n  执行：" + " ".join(cmd) + "\n")
    os.makedirs(LOGS, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = os.path.join(LOGS, f"snipe-{stamp}.log")
    with open(log_path, "w", encoding="utf-8") as lf:
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace")
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.rstrip("\n")
                print("  " + line)
                lf.write(line + "\n")
            proc.wait(timeout=cfg["max_click_ms"] / 1000 + 90)
        except subprocess.TimeoutExpired:
            proc.kill()
            print("  [warn] 浏览器脚本超时被终止")
        except FileNotFoundError:
            print("  [err] 没装 node")
            return 1
    print(f"\n  日志：{log_path}")
    return 0


def cmd_order(args) -> int:
    print("=" * 78)
    print(" 最近开火结果")
    print("=" * 78)
    if not os.path.isdir(LOGS):
        print("  还没有记录。")
        return 0
    files = sorted((os.path.join(LOGS, f) for f in os.listdir(LOGS) if f.endswith(".log")),
                   key=os.path.getmtime, reverse=True)[:5]
    if not files:
        print("  还没有记录。")
        return 0
    for f in files:
        print(f"\n  ── {os.path.basename(f)}  "
              f"({datetime.fromtimestamp(os.path.getmtime(f)):%m-%d %H:%M:%S})")
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                lines = [l.rstrip() for l in fh]
        except Exception as e:
            print(f"     读不了：{e}")
            continue
        key = [l for l in lines if re.search(r"命中|成交|价格|下单成功|SUCCESS|FAIL|失败|售罄", l)]
        for l in (key or lines)[-12:]:
            print("     " + l[:150])
    return 0


# ---------------------------------------------------------------- 入口
def main() -> int:
    p = argparse.ArgumentParser(
        prog="aliyun_sniper",
        description="阿里云轻量应用服务器 38/68 元抢购工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="常用：./run.sh selftest → probe → inventory → price → doctor")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("selftest", help="离线自检")

    sub.add_parser("probe", help="端点连通性 + 时钟偏移")

    a = sub.add_parser("inventory", help="场次与库存")
    a.add_argument("--activity", type=int, help="指定 activityId")

    a = sub.add_parser("price", help="实时价格")
    a.add_argument("--region", help="地域 code，如 cn-hangzhou")
    a.add_argument("--months", type=int, help="时长（月），12/24/36")
    a.add_argument("--spec", choices=list(SPECS), help="套餐")
    a.add_argument("--json", action="store_true", help="额外打印原始解析结果")

    sub.add_parser("doctor", help="开火前体检")

    a = sub.add_parser("watch", help="盯库存/补货")
    a.add_argument("--interval", type=float, default=0.8, help="轮询间隔秒")
    a.add_argument("--activity", type=int)
    a.add_argument("--duration", type=int, help="跑多少秒后退出")

    a = sub.add_parser("discover", help="从活动页扒参数")
    a.add_argument("--url", help="活动页 URL")
    a.add_argument("--save", action="store_true", help="写回配置")

    a = sub.add_parser("snipe", help="到点开火")
    a.add_argument("--at", help="场次时刻 HH:MM:SS（默认下一场）")
    a.add_argument("--match", help="页面上要匹配的卡片文案，默认 2核2G")
    a.add_argument("--warmup", type=int, help="提前多少秒拉起浏览器（默认 45）")
    a.add_argument("--max-ms", dest="max_ms", type=int, help="开火后最多点多少毫秒（默认 45000）")
    a.add_argument("--lead", type=int, help="提前多少毫秒开点（默认 2000）")
    a.add_argument("--prefer", choices=["grab", "buy"], help="优先抢购按钮（grab）还是立即购买（buy）")
    a.add_argument("--url", help="活动页地址（默认读配置）")
    a.add_argument("--min-price", dest="min_price", type=float, help="低于此金额视为单价忽略（默认 5）")
    a.add_argument("--force", action="store_true", help="--at 不在场次表里也照跑（临时加场/联调用）")

    sub.add_parser("order", help="看最近开火结果")

    args = p.parse_args()
    if not args.cmd:
        p.print_help()
        return 0
    os.makedirs(STATE, exist_ok=True)
    os.makedirs(LOGS, exist_ok=True)
    if not os.path.exists(CONFIG_PATH):
        save_cfg(dict(DEFAULT_CFG))
    fn = globals().get("cmd_" + args.cmd)
    if fn is None:
        p.print_help()
        return 2
    return fn(args)


if __name__ == "__main__":
    sys.exit(main())
