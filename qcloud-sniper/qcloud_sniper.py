#!/usr/bin/env python3
"""腾讯云轻量 4核4G 秒杀工具（接口直连通道）。

子命令:
  selftest   离线自检（不联网，验证算法/解析/载荷/时钟）
  probe      联网探活（只读，不发抢购请求）
  discover   从 F12 的 cURL 文件或手工参数生成 state/config.json
  doctor     校验 cookie / 时钟 / 参数 / 档期
  snipe      到点抢购
  order      查看已抢到的订单

设计原则: 不猜参数、不硬编码月份、不自伤式狂刷。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
STATE.mkdir(parents=True, exist_ok=True)

ACT_API = "https://act-api.cloud.tencent.com"
EP_SECKILL = "/dianshi/query-seckill-by-date"
EP_BUY = "/dianshi/do-goods"
REFERER = "https://cloud.tencent.com/"
DEFAULT_ACTIVITY_PAGE = "https://cloud.tencent.com/act/pro/lhsale?page=lighthouse2021"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
REGION_NAMES = {1: "广州", 4: "上海", 8: "北京", 7: "成都", 9: "南京", 6: "深圳", 3: "香港"}
THROTTLE_WORDS = ("频繁", "频率", "验证", "稍后", "拥挤", "人多", "限流", "risk", "busy")
SOLD_WORDS = ("售罄", "库存", "抢光", "不足", "已抢完", "无货", "结束", "不存在")


def _need_aiohttp():
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        sys.exit("[!] 缺依赖：先跑 ./run.sh setup 或 pip install -r requirements.txt")


# ---------------------------------------------------------------- 配置

@dataclass
class Config:
    activity_id: int = 0
    business_id: int = 0
    goods_act_id: str = ""
    goods_type: str = "bundle_budget_mc_lg4_01"
    time_span: str = "12m"
    blueprint_id: str = "LINUX_UNIX"
    image_id: str = "lhbp-eqora508"
    region_ids: list[int] = field(default_factory=lambda: [1, 4, 8])
    target_time: str = ""
    from_url: str = REFERER
    activity_page: str = DEFAULT_ACTIVITY_PAGE
    cookie_file: str = str(ROOT / "cookies.json")
    advance_ms: int = 1200
    interval_ms: int = 30
    concurrency: int = 12
    duration_s: int = 90
    # discover 记录：这组参数是什么时候从哪个请求里提的
    discovered_at: str = ""
    source: str = ""


CONFIG_FIELDS = tuple(Config.__dataclass_fields__.keys())


def cfg_path() -> Path:
    return STATE / "config.json"


def load_cfg() -> Config:
    p = cfg_path()
    if not p.exists():
        return Config()
    raw = json.loads(p.read_text(encoding="utf-8"))
    return Config(**{k: v for k, v in raw.items() if k in CONFIG_FIELDS})


def save_cfg(cfg: Config) -> None:
    cfg_path().write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------------------------------------------------------------- 基础算法

def csrf_from_skey(skey: str) -> str:
    """腾讯 g_tk 算法：与前端 JS 的 32 位版本在低 31 位上等价。"""
    if not skey:
        return ""
    h = 5381
    for ch in skey:
        h += (h << 5) + ord(ch)
    return str(2147483647 & h)


def load_cookies(path: str | Path) -> dict[str, str]:
    """支持三种格式：Playwright 导出的 JSON 数组 / 单行 Cookie 头 / Netscape cookies.txt。"""
    p = Path(path)
    if not p.exists():
        return {}
    txt = p.read_text(encoding="utf-8", errors="ignore").strip()
    if not txt:
        return {}
    if txt[0] in "[{":
        try:
            data = json.loads(txt)
        except json.JSONDecodeError:
            data = []
        if isinstance(data, dict):
            data = data.get("cookies") or []
        out: dict[str, str] = {}
        for c in data:
            if isinstance(c, dict) and c.get("name") and c.get("value") is not None:
                out[str(c["name"])] = str(c["value"])
        return out
    out = {}
    for line in txt.splitlines():
        line = line.strip()
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        if "\t" in line:
            cols = line.split("\t")
            if len(cols) >= 7:
                out[cols[5]] = cols[6]
        elif "=" in line:
            for item in line.split(";"):
                if "=" in item:
                    k, _, v = item.partition("=")
                    k = k.strip()
                    if k:
                        out[k] = v.strip()
    return out


def skey_of(cookies: dict[str, str]) -> str:
    return cookies.get("skey") or cookies.get("p_skey") or ""


def headers_for(cfg: Config, csrf: str) -> dict[str, str]:
    h = {
        "User-Agent": UA,
        "Origin": "https://cloud.tencent.com",
        "Referer": cfg.from_url or REFERER,
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    if csrf:
        h["X-Csrf-Token"] = csrf
    return h


def seckill_payload(activity_id: int, days: int = 3) -> dict[str, Any]:
    return {
        "activity_id": activity_id,
        "preview": 0,
        "seckill_type": "block",
        "goods_type": "goods",
        "days": days,
    }


def buy_payload(cfg: Config, region_id: int) -> dict[str, Any]:
    return {
        "activity_id": cfg.activity_id,
        "agent_channel": {
            "fromChannel": "",
            "fromSales": "",
            "isAgentClient": False,
            "fromUrl": cfg.from_url,
        },
        "business": {"id": cfg.business_id, "from": "lightningDeals"},
        "goods": [
            {
                "act_id": cfg.goods_act_id,
                "type": cfg.goods_type,
                "goods_param": {
                    "BlueprintId": cfg.blueprint_id,
                    "area": 1,
                    "ddocUnionConnect": 0,
                    "goodsNum": 1,
                    "imageId": cfg.image_id,
                    "scenario": "0",
                    "timeSpanUnit": cfg.time_span,
                    "zone": "",
                    "regionId": region_id,
                    "type": cfg.goods_type,
                },
            }
        ],
        "preview": 0,
    }


def walk(node: Any):
    yield node
    if isinstance(node, dict):
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from walk(v)


def find_order_ids(data: Any) -> dict[str, Any]:
    hits: dict[str, Any] = {}
    for node in walk(data):
        if not isinstance(node, dict):
            continue
        for k, v in node.items():
            if isinstance(v, (str, int)) and re.search(r"order|deal|trade|big", str(k), re.I):
                hits.setdefault(str(k), v)
    return hits


def pick_slots(data: Any, goods_act_id: str) -> list[dict[str, Any]]:
    if not goods_act_id:
        return []
    return [
        n
        for n in walk(data)
        if isinstance(n, dict) and str(n.get("act_id", "")) == str(goods_act_id)
    ]


# ---------------------------------------------------------------- cURL 解析

def normalize_curl(text: str) -> str:
    """抹平 bash / cmd / PowerShell 三种 Copy as cURL 的转义差异。"""
    t = text.replace("\\r\\n", "\n").replace("\\n", "\n")
    t = t.replace('\\"', '"').replace('^"', '"').replace("`\"", '"')
    t = t.replace("\\/", "/")
    return t


def parse_curl(text: str) -> dict[str, Any]:
    """从 F12 的 Copy as cURL / 请求体 / 响应体里提取抢购参数。允许混入响应样例。"""
    text = normalize_curl(text)
    out: dict[str, Any] = {}

    def grab(pat: str) -> str | None:
        m = re.search(pat, text)
        return m.group(1) if m else None

    aid = grab(r'"activity_id"\s*:\s*"?(\d+)')
    bid = grab(r'"business"\s*:\s*\{[^{}]*?"id"\s*:\s*(\d+)')
    act = grab(r'"act_id"\s*:\s*"?(\d{5,})')
    gtype = grab(r'"type"\s*:\s*"([A-Za-z0-9_]{6,})"')
    if aid:
        out["activity_id"] = int(aid)
    if bid:
        out["business_id"] = int(bid)
    if act:
        out["goods_act_id"] = act
    if gtype:
        out["goods_type"] = gtype

    optional = {
        "time_span": r'"timeSpanUnit"\s*:\s*"([^"]+)"',
        "image_id": r'"imageId"\s*:\s*"([^"]+)"',
        "blueprint_id": r'"BlueprintId"\s*:\s*"([^"]+)"',
        "from_url": r'"fromUrl"\s*:\s*"(https?[^"]*)"',
    }
    for key, pat in optional.items():
        v = grab(pat)
        if v:
            out[key] = v

    regions = re.findall(r'"regionId"\s*:\s*(\d+)', text)
    if regions:
        out["region_ids"] = sorted({int(x) for x in regions})

    ck = (
        re.search(r"(?:-b|--cookie)\s+'([^']+)'", text)
        or re.search(r'(?:-b|--cookie)\s+"([^"]+)"', text)
        or re.search(r"-H\s+'?[Cc]ookie:\s*([^'\"]+)'?", text)
    )
    if ck:
        out["cookie_header"] = ck.group(1).strip()

    page = grab(r'(https://cloud\.tencent\.com/act/[^\s\'"\\]+)')
    if page:
        out["activity_page"] = page
    return out


# ---------------------------------------------------------------- 时钟

def server_now(offset: float) -> datetime:
    return datetime.now() + timedelta(seconds=offset)


async def sync_clock(session, cfg: Config, quiet: bool = False) -> float:
    best: tuple[float, float] | None = None
    for _ in range(5):
        t0 = time.time()
        try:
            async with session.post(
                ACT_API + EP_SECKILL,
                json=seckill_payload(cfg.activity_id),
                headers=headers_for(cfg, ""),
                timeout=__import__("aiohttp").ClientTimeout(total=8),
            ) as r:
                hdr = r.headers.get("Date") or r.headers.get("date")
                await r.read()
            t1 = time.time()
            if hdr:
                srv = parsedate_to_datetime(hdr).timestamp()
                off = srv - (t0 + t1) / 2
                if best is None or abs(off) < abs(best[0]):
                    best = (off, t1 - t0)
        except Exception:
            pass
        await asyncio.sleep(0.12)
    if best is None:
        if not quiet:
            print("[!] 时间校准失败，改用本地时钟")
        return 0.0
    if not quiet:
        print(f"[*] 服务器时钟偏移 {best[0] * 1000:+.0f}ms（RTT {best[1] * 1000:.0f}ms）")
    return best[0]


# ---------------------------------------------------------------- selftest

SELFTEST_JS = r"""
const skey = process.argv[2];
let h = 5381;
for (let i = 0; i < skey.length; i++) h += (h << 5) + skey.charCodeAt(i);
console.log(String(2147483647 & h));
"""


def cmd_selftest(_: argparse.Namespace) -> int:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, bool(ok), detail))

    # 1. g_tk 算法与 JS 32 位实现交叉验证
    node = None
    try:
        node = subprocess.run(["node", "-v"], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        node = None
    if node:
        sk = ROOT / "state" / "_selftest_g_tk.js"
        sk.write_text(SELFTEST_JS, encoding="utf-8")
        samples = ["a", "@abcdef", "8029747040huifiuieg", "x" * 64, "中文skey值", "0QKZ6m"]
        bad = []
        for s in samples:
            try:
                js = subprocess.run(
                    ["node", str(sk), s], capture_output=True, text=True, timeout=15
                ).stdout.strip()
            except Exception as e:  # pragma: no cover
                bad.append(f"{s!r}: node error {e}")
                continue
            py = csrf_from_skey(s)
            if js != py:
                bad.append(f"{s!r}: py={py} js={js!r}")
        check("csrf 与 JS g_tk 一致", not bad, "; ".join(bad) or f"{len(samples)} 组向量一致（{node}）")
        sk.unlink(missing_ok=True)
    else:
        check("csrf 与 JS g_tk 一致", True, "跳过：本机无 node")

    check("csrf 空 skey 返回空", csrf_from_skey("") == "", repr(csrf_from_skey("")))
    v = csrf_from_skey("@abc")
    check("csrf 落在 31 位域内", v.isdigit() and 0 <= int(v) < 2**31, v)

    # 2. cookie 三格式
    tmp = STATE / "_selftest_cookies"
    tmp.mkdir(exist_ok=True)
    pw = tmp / "pw.json"
    pw.write_text(
        json.dumps([{"name": "skey", "value": "AAA", "domain": ".cloud.tencent.com"},
                    {"name": "uin", "value": "o123"}]),
        encoding="utf-8",
    )
    hdr = tmp / "hdr.txt"
    hdr.write_text("skey=BBB; uin=o456; qcc_session=CCC", encoding="utf-8")
    ns = tmp / "ns.txt"
    ns.write_text(
        "# Netscape HTTP Cookie File\n"
        ".cloud.tencent.com\tTRUE\t/\tTRUE\t0\tskey\tDDD\n"
        ".cloud.tencent.com\tTRUE\t/\tTRUE\t0\tuin\to789\n",
        encoding="utf-8",
    )
    check("cookie: Playwright JSON", load_cookies(pw).get("skey") == "AAA", str(load_cookies(pw)))
    check("cookie: 单行头", load_cookies(hdr).get("skey") == "BBB")
    check("cookie: Netscape", load_cookies(ns).get("skey") == "DDD")
    check("skey_of 回退 p_skey", skey_of({"p_skey": "X"}) == "X")
    for f in tmp.iterdir():
        f.unlink()
    tmp.rmdir()

    # 3. cURL 解析
    sample = (ROOT / "samples" / "req.txt").read_text(encoding="utf-8")
    got = parse_curl(sample)
    check("cURL: activity_id", got.get("activity_id") == 163657332947307, str(got.get("activity_id")))
    check("cURL: business_id", got.get("business_id") == 23768, str(got.get("business_id")))
    check("cURL: goods_act_id", got.get("goods_act_id") == "1843055693251603")
    check("cURL: goods_type", got.get("goods_type") == "bundle_budget_mc_lg4_01")
    check("cURL: region_ids", got.get("region_ids") == [1], str(got.get("region_ids")))
    check("cURL: cookie 提取", "skey=SAMPLE_SKEY_VALUE" in got.get("cookie_header", ""))
    check("cURL: timeSpan/imageId", got.get("time_span") == "12m" and got.get("image_id") == "lhbp-eqora508")

    # 4. 载荷结构
    cfg = Config(activity_id=111, business_id=222, goods_act_id="333")
    p = buy_payload(cfg, 4)
    gp = p["goods"][0]["goods_param"]
    check("载荷: 顶层键", set(p) == {"activity_id", "agent_channel", "business", "goods", "preview"})
    check("载荷: regionId 生效", gp["regionId"] == 4 and gp["goodsNum"] == 1)
    check("载荷: business.from", p["business"]["from"] == "lightningDeals")
    check("载荷可 JSON 序列化", len(json.dumps(p, ensure_ascii=False)) > 100)

    # 5. 响应解析
    resp = {"code": 0, "data": {"dealId": "20261124-1", "bigOrderId": 998877, "goods": [{"act_id": "333"}]}}
    ids = find_order_ids(resp)
    check("订单号提取", ids.get("bigOrderId") == 998877 and "dealId" in ids, str(ids))
    check("档期匹配", len(pick_slots({"data": {"list": [{"act_id": "333", "start_time": "15:00"}]}}, "333")) == 1)
    check("档期不串号", pick_slots({"data": [{"act_id": "999"}]}, "333") == [])

    # 6. 配置读写（用临时副本，绝不覆盖真实 state/config.json）
    bak = cfg_path().read_bytes() if cfg_path().exists() else None
    try:
        cfg.target_time = "15:00:00"
        save_cfg(cfg)
        back = load_cfg()
        check("配置往返", back.activity_id == 111 and back.region_ids == [1, 4, 8]
              and back.target_time == "15:00:00")
        check("配置文件已生成", cfg_path().exists())
    finally:
        if bak is None:
            cfg_path().unlink(missing_ok=True)
        else:
            cfg_path().write_bytes(bak)

    # 7. 本地时钟
    check("本地时钟可用", abs(time.time() - datetime.now().timestamp()) < 2)

    width = max(len(n) for n, _, _ in results)
    print("\n离线自检")
    print("─" * 68)
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL':5} {name:<{width}}  {detail}")
    fails = [r for r in results if not r[1]]
    print("─" * 68)
    print(f"合计 {len(results)} 项，通过 {len(results) - len(fails)}，失败 {len(fails)}")
    return 0 if not fails else 1


# ---------------------------------------------------------------- probe

async def cmd_probe(_: argparse.Namespace) -> int:
    _need_aiohttp()
    import aiohttp

    print("[*] 探活（只读，不发抢购）")
    async with aiohttp.ClientSession() as s:
        for url in ("https://cloud.tencent.com/", ACT_API + EP_SECKILL):
            t0 = time.time()
            try:
                if url.endswith(EP_SECKILL):
                    async with s.post(
                        url,
                        json=seckill_payload(0),
                        headers=headers_for(Config(), ""),
                        timeout=aiohttp.ClientTimeout(total=12),
                    ) as r:
                        body = await r.text()
                        code = r.status
                else:
                    async with s.get(url, headers={"User-Agent": UA},
                                     timeout=aiohttp.ClientTimeout(total=12)) as r:
                        body = (await r.text())[:200]
                        code = r.status
                dt = (time.time() - t0) * 1000
                print(f"    {code}  {dt:6.0f}ms  {url}")
                print(f"          {body[:160].replace(chr(10), ' ')}")
            except Exception as e:
                print(f"    ERR       {url}  {type(e).__name__}: {e}")
    print("[*] 判读：cloud.tencent.com 返回 200、act-api 返回结构化 JSON（即使 code=401）= 链路正常")
    return 0


# ---------------------------------------------------------------- discover

ARG_TO_FIELD = {
    "activity_id": "activity_id",
    "business_id": "business_id",
    "goods_act_id": "goods_act_id",
    "goods_type": "goods_type",
    "time_span": "time_span",
    "image_id": "image_id",
    "blueprint_id": "blueprint_id",
    "from_url": "from_url",
    "activity_page": "activity_page",
}


def cmd_discover(args: argparse.Namespace) -> int:
    cfg = load_cfg()
    got: dict[str, Any] = {}
    src: list[str] = []

    if args.curl_file:
        text = Path(args.curl_file).read_text(encoding="utf-8", errors="ignore")
        got.update(parse_curl(text))
        src.append(f"cURL:{args.curl_file}")
    if args.from_json:
        got.update(json.loads(Path(args.from_json).read_text(encoding="utf-8")))
        src.append(f"json:{args.from_json}")
    if args.cookie_header:
        got["cookie_header"] = args.cookie_header
    for arg_name, field_name in ARG_TO_FIELD.items():
        val = getattr(args, arg_name, None)
        if val not in (None, "", 0):
            got[field_name] = val
    if args.region_ids:
        got["region_ids"] = [int(x) for x in args.region_ids.split(",") if x.strip()]

    ck = got.pop("cookie_header", None)
    cookie_path = Path(cfg.cookie_file)
    if ck:
        cookie_path.write_text(ck, encoding="utf-8")
        print(f"[*] Cookie 已写入 {cookie_path}（{len(ck)} 字符）")

    applied = []
    for k, v in got.items():
        if k in CONFIG_FIELDS and v not in (None, ""):
            setattr(cfg, k, v)
            applied.append(f"{k}={v}")
    if applied:
        cfg.discovered_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cfg.source = ", ".join(src) or "manual"
        save_cfg(cfg)
        print("[*] 已更新参数：" + "  ".join(applied))

    cookies = load_cookies(cookie_path)
    skey = skey_of(cookies)
    print(f"[*] Cookie: {len(cookies)} 条 | skey {'OK' if skey else '缺失'} | "
          f"csrf {csrf_from_skey(skey) or '-'}")

    missing = [f for f in ("activity_id", "business_id", "goods_act_id")
               if not getattr(cfg, f)]
    if missing:
        print(f"[!] 还缺: {', '.join(missing)}")
        print("    最省事的做法：活动页点一次「立即抢购」→ F12/Network → 找 do-goods →")
        print("    右键 Copy as cURL (bash) → 存成 req.txt →")
        print("    python3 qcloud_sniper.py discover --curl-file req.txt")
        print(f"    参数落在 {cfg_path()}")
        return 2

    print("[*] 参数齐了。下一步: python3 qcloud_sniper.py doctor")
    return 0


# ---------------------------------------------------------------- doctor

async def cmd_doctor(_: argparse.Namespace) -> int:
    _need_aiohttp()
    import aiohttp

    cfg = load_cfg()
    ok = True
    cookies = load_cookies(cfg.cookie_file)
    skey = skey_of(cookies)
    csrf = csrf_from_skey(skey)
    print("1) 登录态")
    print(f"   cookies={len(cookies)}  skey={'OK' if skey else '缺失'}  csrf={csrf or '-'}  "
          f"file={cfg.cookie_file}")
    if not skey:
        ok = False
        print("   → 浏览器登录 cloud.tencent.com 后执行: node qcloud_snipe_ui.js export")

    print("2) 参数")
    print(f"   activity_id={cfg.activity_id}  business_id={cfg.business_id}  "
          f"goods_act_id={cfg.goods_act_id}")
    print(f"   type={cfg.goods_type}  span={cfg.time_span}  regions={cfg.region_ids}")
    if cfg.discovered_at:
        print(f"   来源={cfg.source}  时间={cfg.discovered_at}")
    if not (cfg.activity_id and cfg.business_id and cfg.goods_act_id):
        ok = False
        print("   → 参数不全，先跑 discover")

    if not ok:
        print("\n结论：还不能抢（上面的 → 是待办）")
        return 2

    async with aiohttp.ClientSession(cookies=cookies) as s:
        print("3) 时钟")
        offset = await sync_clock(s, cfg)
        print(f"   服务器时间 ≈ {server_now(offset):%Y-%m-%d %H:%M:%S.%f}"[:-3])

        print("4) 档期")
        try:
            async with s.post(
                ACT_API + EP_SECKILL,
                json=seckill_payload(cfg.activity_id),
                headers=headers_for(cfg, csrf),
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                data = await r.json(content_type=None)
        except Exception as e:
            print(f"   请求失败 {type(e).__name__}: {e}")
            return 1
        code = data.get("code")
        print(f"   query-seckill code={code} msg={data.get('msg')}")
        if code != 0:
            print("   → activity_id 过期/不对（活动 ID 会随月变化），重新 discover")
            return 2
        slots = pick_slots(data, cfg.goods_act_id)
        if not slots:
            dump = STATE / "seckill-dump.json"
            dump.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"   → 返回里没有 act_id={cfg.goods_act_id}，活动可能改名/换 ID")
            print(f"   原始响应: {dump}")
            return 1
        print(f"   命中 {len(slots)} 条档期：")
        for slot in slots[:10]:
            summary = {k: slot[k] for k in
                       ("act_id", "start_time", "end_time", "status", "stock", "price")
                       if k in slot}
            print("   " + json.dumps(summary or slot, ensure_ascii=False)[:200])

    print("\n结论：参数有效，可以 snipe")
    return 0


# ---------------------------------------------------------------- snipe

async def wait_for_slot(cfg: Config, offset: float, start_in: float) -> None:
    if start_in > 0:
        fire_at = server_now(offset) + timedelta(seconds=start_in)
    else:
        if not cfg.target_time:
            sys.exit("[!] 需要 --at HH:MM:SS（北京时间）")
        hh, mm, ss = (int(x) for x in cfg.target_time.split(":"))
        now = server_now(offset)
        target = now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        fire_at = target - timedelta(milliseconds=cfg.advance_ms)
        print(f"[*] 场次 {target:%H:%M:%S}  提前 {cfg.advance_ms}ms  "
              f"触发 {str(fire_at)[11:23]}")
    # 交互终端里用 \r 覆盖同一行；被重定向到文件/管道时 \r 不生效会刷满屏，改成每秒一行
    tty = sys.stdout.isatty()
    last_line = -1
    while True:
        left = (fire_at - server_now(offset)).total_seconds()
        if left <= 0:
            break
        if tty:
            print(f"\r[*] 倒计时 {left:7.3f}s ", end="", flush=True)
        else:
            sec = int(left)
            if sec != last_line:
                last_line = sec
                print(f"[*] 倒计时 {left:.1f}s")
        await asyncio.sleep(0.01 if left < 3 else min(0.5, max(0.05, left / 3)))
    print("\n[!] 开火")


async def snipe(cfg: Config, session, csrf: str) -> dict[str, Any] | None:
    stop = asyncio.Event()
    stats: Counter[str] = Counter()
    hit: dict[str, Any] = {}
    inflight: set[asyncio.Task] = set()
    deadline = time.monotonic() + cfg.duration_s
    cap = max(2, cfg.concurrency)
    sent = 0
    last_report = time.monotonic()

    async def attempt(region_id: int) -> None:
        nonlocal sent
        sent += 1
        try:
            async with session.post(
                ACT_API + EP_BUY,
                json=buy_payload(cfg, region_id),
                headers=headers_for(cfg, csrf),
                timeout=__import__("aiohttp").ClientTimeout(total=5),
            ) as r:
                data = await r.json(content_type=None)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            stats["异常"] += 1
            if stats["异常"] <= 3:
                print(f"[x] {REGION_NAMES.get(region_id, region_id)} {type(e).__name__}: {e}")
            return
        code = data.get("code")
        msg = str(data.get("msg") or data.get("message") or "")
        if code == 0:
            payload = dict(data)
            payload["_region"] = REGION_NAMES.get(region_id, str(region_id))
            hit.update(payload)
            stop.set()
            return
        if code in (401, 403):
            stats["登录失效"] += 1
            stop.set()
            return
        if any(w in msg for w in THROTTLE_WORDS):
            stats["风控"] += 1
        elif any(w in msg for w in SOLD_WORDS):
            stats["售罄"] += 1
        else:
            stats["其他"] += 1
            if stats["其他"] <= 5:
                print(f"[.] {REGION_NAMES.get(region_id, region_id)} code={code} {msg[:60]}")

    try:
        while not stop.is_set() and time.monotonic() < deadline:
            for rid in cfg.region_ids:
                if len(inflight) >= cap:
                    break
                t = asyncio.create_task(attempt(rid))
                inflight.add(t)
                t.add_done_callback(inflight.discard)
            interval = max(5, cfg.interval_ms) / 1000.0
            await asyncio.sleep(interval * random.uniform(0.7, 1.35))

            now = time.monotonic()
            if now - last_report >= 5:
                if stats["风控"] > 20:
                    cfg.interval_ms = min(400, int(cfg.interval_ms * 1.5))
                    print(f"[!] 风控偏多，间隔升到 {cfg.interval_ms}ms")
                    stats["风控"] = 0
                print(f"[*] 已发 {sent} | 售罄 {stats['售罄']} | 风控 {stats['风控']} | "
                      f"异常 {stats['异常']} | 其他 {stats['其他']} | "
                      f"剩余 {deadline - now:.0f}s")
                last_report = now
    finally:
        for t in list(inflight):
            t.cancel()
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)
    return hit or None


async def cmd_snipe(args: argparse.Namespace) -> int:
    _need_aiohttp()
    import aiohttp

    cfg = load_cfg()
    for name in ("advance_ms", "interval_ms", "concurrency"):
        v = getattr(args, name, None)
        if v is not None:
            setattr(cfg, name, v)
    if args.duration is not None:
        cfg.duration_s = args.duration
    if args.at:
        cfg.target_time = args.at
    if args.regions:
        cfg.region_ids = [int(x) for x in args.regions.split(",") if x.strip()]

    cookies = load_cookies(cfg.cookie_file)
    csrf = csrf_from_skey(skey_of(cookies))
    if not csrf:
        print("[!] 没有 skey：先 export cookie")
        return 2
    if not (cfg.activity_id and cfg.business_id and cfg.goods_act_id):
        print("[!] 参数不全：先 discover")
        return 2

    print(f"[*] activity={cfg.activity_id} business={cfg.business_id} "
          f"act={cfg.goods_act_id}")
    print(f"[*] 地域={cfg.region_ids} 并发={cfg.concurrency} 间隔={cfg.interval_ms}ms "
          f"时长={cfg.duration_s}s")

    connector = aiohttp.TCPConnector(
        limit=cfg.concurrency + 16, ttl_dns_cache=300, enable_cleanup_closed=True
    )
    timeout = aiohttp.ClientTimeout(total=6, connect=3, sock_connect=3, sock_read=6)
    async with aiohttp.ClientSession(
        cookies=cookies, connector=connector, timeout=timeout
    ) as session:
        offset = await sync_clock(session, cfg)

        if args.dry:
            async with session.post(
                ACT_API + EP_SECKILL,
                json=seckill_payload(cfg.activity_id),
                headers=headers_for(cfg, csrf),
            ) as r:
                data = await r.json(content_type=None)
            print("[dry] query-seckill → " + json.dumps(data, ensure_ascii=False)[:400])
            return 0 if data.get("code") == 0 else 1

        await wait_for_slot(cfg, offset, args.start_in)
        hit = await snipe(cfg, session, csrf)

    if not hit:
        print("\n[!] 本轮未抢到。排查顺序：参数是否当月 → 是否已售罄 → 是否被风控")
        return 1

    path = STATE / f"order-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(hit, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n" + "=" * 64)
    print(f"🎉 code=0  地域={hit.get('_region')}")
    print(json.dumps({k: v for k, v in hit.items() if k != "_region"},
                     ensure_ascii=False, indent=2)[:1500])
    ids = find_order_ids(hit)
    if ids:
        print(f"[*] 订单标识: {ids}")
    print(f"[*] 原始响应: {path}")
    print("[!] 立刻付款: https://console.cloud.tencent.com/expense/deal （超时自动取消）")
    return 0


def cmd_order(_: argparse.Namespace) -> int:
    files = sorted(STATE.glob("order-*.json"))
    if not files:
        print("暂无订单记录")
        return 1
    for f in files[-5:]:
        data = json.loads(f.read_text(encoding="utf-8"))
        print(f"{f.name}  {find_order_ids(data) or json.dumps(data, ensure_ascii=False)[:160]}")
    print("付款: https://console.cloud.tencent.com/expense/deal")
    return 0


# ---------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="qcloud_sniper",
        description="腾讯云轻量 4核4G 秒杀（接口直连）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="典型流程: selftest → probe → discover → doctor → snipe",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest", help="离线自检（不联网）")
    sub.add_parser("probe", help="联网探活（只读）")

    d = sub.add_parser("discover", help="解析/写入参数")
    d.add_argument("--curl-file", help="F12 Copy as cURL 保存的文件")
    d.add_argument("--from-json", help="直接给一个参数 JSON 文件")
    d.add_argument("--cookie-header", help="Cookie 字符串（也可直接编辑 cookies.json）")
    d.add_argument("--activity-id", type=int)
    d.add_argument("--business-id", type=int)
    d.add_argument("--goods-act-id")
    d.add_argument("--goods-type")
    d.add_argument("--time-span")
    d.add_argument("--image-id")
    d.add_argument("--blueprint-id")
    d.add_argument("--from-url")
    d.add_argument("--activity-page")
    d.add_argument("--region-ids", help="逗号分隔，如 1,4,8")

    sub.add_parser("doctor", help="校验登录态/参数/时钟/档期")

    s = sub.add_parser("snipe", help="到点抢购")
    s.add_argument("--at", help="场次 HH:MM:SS（北京时间），如 15:00:00")
    s.add_argument("--start-in", type=float, default=0.0, help="距现在 N 秒开始（联调用）")
    s.add_argument("--advance-ms", type=int)
    s.add_argument("--interval-ms", type=int)
    s.add_argument("--concurrency", type=int)
    s.add_argument("--duration", type=int, help="持续秒数，默认读配置 90")
    s.add_argument("--regions")
    s.add_argument("--dry", action="store_true", help="只查一次档期，不发抢购")

    sub.add_parser("order", help="查看已抢到的订单")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    table = {
        "selftest": lambda a: cmd_selftest(a),
        "probe": lambda a: asyncio.run(cmd_probe(a)),
        "discover": cmd_discover,
        "doctor": lambda a: asyncio.run(cmd_doctor(a)),
        "snipe": lambda a: asyncio.run(cmd_snipe(a)),
        "order": cmd_order,
    }
    return table[args.cmd](args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[!] 已中断")
        sys.exit(130)
