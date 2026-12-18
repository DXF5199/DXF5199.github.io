import json
import re
import requests
import numpy as np
import pandas as pd
from scipy import stats
from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone
import time
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

try:
    from zoneinfo import ZoneInfo
    CN_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    CN_TZ = timezone(timedelta(hours=8))


def now_cn():
    """返回北京时间（兼容无 zoneinfo 的环境）。"""
    return datetime.now(CN_TZ)


def ts_to_date_cn(ts):
    """把 Unix 时间戳转成北京时间日期字符串。"""
    return datetime.fromtimestamp(int(ts), CN_TZ).strftime("%Y-%m-%d")

# 配置指数代码映射
# source 决定「估值 / 权重」的来源（CSI=中证官网、CNI=国证官网、WIND=万得、SP=标普、US=腾讯），
# wind_code 决定「点位」的来源：配了就走 Wind 官方日线（2026-11-13 起全部改 Wind）。
# 为什么点位居 Wind：中证官网 index-perf 要 T+1 上午才补前一日，Wind 收盘当晚就有，
# 同一时刻跑会出现「一半 D 日、一半 D-1 日」的错位；且两边数值完全一致
# （实测 2026-11-11 H00922：Wind 12046.6777 / 官网 12046.68）。估值仍用官网免费权重文件。
INDEX_CONFIG = [
    {"code": "H00922", "name": "中证红利全收益", "source": "CSI", "wind_code": "H00922.CSI"},
    {"code": "932305CNY010", "name": "智选高股息全收益", "source": "CSI", "wind_code": "932305CNY010.CSI"},
    {"code": "H20955", "name": "红利低波100全收益", "source": "CSI", "wind_code": "H20955.CSI"},
    {"code": "932422CNY010", "name": "A500红利低波全收益", "source": "CSI", "wind_code": "932422CNY010.CSI"},
    # 中证国信价值全收益（H21052）：价格指数 931052，估值权重走中证官网免费文件；
    # 点位自 2026-11-13 起改取 Wind（H21052.CSI），与其余中证指数一致。
    {"code": "H21052", "name": "国信价值全收益", "source": "CSI", "wind_code": "H21052.CSI"},
    # 中证红利价值全收益（H20270）：价格指数 H30270，估值权重走中证官网免费文件；
    # 点位日常走 Wind（H20270.CSI），历史点位首次以中证官网免费接口补齐（省积分）。
    {"code": "H20270", "name": "中证红利价值全收益", "source": "CSI", "wind_code": "H20270.CSI"},
    # 中证2000（全收益口径 932000CNY010）：点位改取 Wind（932000CNY010.CSI）；
    # 成份股权重、行业分布、PB/股息率仍走中证官网免费接口（free_only），
    # 只有「近10年 PE/PB 历史序列」中证官网不提供，首次嵌入时用 Wind 一次性补齐。
    {"code": "932000CNY010", "name": "中证2000全收益", "source": "CSI", "free_only": True,
     "wind_code": "932000CNY010.CSI"},
    {"code": "868008.WI", "name": "万得微盘股指数", "source": "WIND"},
    # 万得微盘股日频等权指数（8841431.WI）：与 868008 同选样（市值最小 400 只）但逐日
    # 再平衡，2021-03-08 发布、基点 1000，Wind 提供 2010-01-04 起回溯点位。
    # 同样是 Wind 独有、无免费源与可推算代理，故走 WINDIDX：只认 Wind、不推算不回退。
    # 只在指数分析台与指数回测工具出现，红利估值仪表盘不展示（DASHBOARD_EXCLUDED_INDICES）。
    {"code": "8841431.WI", "name": "万得微盘股日频等权指数", "source": "WINDIDX",
     "first_date": "2010-01-04"},
    # 标普中国A股大盘红利低波50指数（总收益）：官网有 Akamai 防护无法程序化抓取，
    # 点位只认 Wind 官方日频（SPCLLHCT.SPI）。早先版本的「515450 净值推算 + ypingcn
    # 周频校正」已移除：取不到就保留上一交易日收盘，等下次运行补齐。
    {"code": "SPCNALV50TR", "name": "标普红利低波50全收益", "source": "SP"},
    # 纳斯达克100指数（价格收益 NDX）：美股指数，数据源为腾讯行情日 K。
    # 注意为价格指数口径（不含股息再投资），与 A 股全收益指数口径不同。
    {"code": "usNDX", "name": "纳斯达克100指数", "source": "US"},
    # 回测工具的比较基准：仅用于回测对照，不展示在画像/估值等模块
    {"code": "H00300", "name": "沪深300全收益", "source": "CSI", "benchmark_only": True,
     "wind_code": "H00300.CSI"}
]

# 指数 -> 场内 ETF 映射（用于把回撤分位线换算成可交易的价格）
# 口径说明：指数为全收益口径，ETF 为价格口径且会现金分红除息，二者长期存在漂移。
# 这里统一以“最新一期”的比价为基准做等比换算，用于给出当下可参考的价格位置。
ETF_CONFIG = {
    "中证红利全收益": [
        {"code": "515080", "market": "sh", "name": "中证红利ETF招商"},
        {"code": "515180", "market": "sh", "name": "红利ETF易方达"},
    ],
    "智选高股息全收益":   [{"code": "159207", "market": "sz", "name": "高股息ETF广发"}],
    "红利低波100全收益":  [{"code": "159307", "market": "sz", "name": "红利低波100ETF博时"}],
    "A500红利低波全收益": [
        {"code": "563510", "market": "sh", "name": "A500红利低波ETF易方达"},
        {"code": "560570", "market": "sh", "name": "A500红利ETF国联安"},
    ],
    "中证红利价值全收益":   [{"code": "563700", "market": "sh", "name": "红利价值ETF易方达"}],
    "标普红利低波50全收益": [
        {"code": "515450", "market": "sh", "name": "红利低波50ETF南方"},
    ],
}


def etf_metas_of(value):
    """兼容旧的单 ETF 字典写法，统一返回 ETF 配置列表。"""
    if isinstance(value, dict):
        return [value]
    return list(value or [])

# 指数估值（成分股权重加权）
# 值为 (价格指数代码, 数据来源)：CSI=中证指数官网、CNI=国证指数官网。
# 权重来源都是指数公司公开文件（中证为月度、国证为每日），个股行情每日实时，
# 因此估值数据每个交易日都会刷新。
VALUATION_CONFIG = {
    "中证红利全收益": ("000922", "CSI"),
    "智选高股息全收益": ("932305", "CSI"),
    "红利低波100全收益": ("930955", "CSI"),
    "A500红利低波全收益": ("932422", "CSI"),
    "国信价值全收益": ("931052", "CSI"),
    "中证2000全收益": ("932000", "CSI"),
    # 标普官方不公开指数权重文件（需 SPICE 账号）：成份股/权重/总市值/申万行业
    # 一律走 Wind（见 WIND_COMPONENT_INDICES），按 ISO 周缓存、每周只刷一次省积分；
    # 跟踪 ETF 全持仓仅作 Wind 失败时的回退（滞后一个报告期，且是占净值比）。
    "中证红利价值全收益": ("H30270", "CSI"),
    "标普红利低波50全收益": ("515450", "SP"),
}

CSI_WEIGHT_URL = (
    "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/"
    "file/autofile/closeweight/{code}closeweight.xls"
)
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q={symbols}"
TENCENT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://gu.qq.com/",
}
# 腾讯行情字段下标
# 腾讯行情日 K 接口（proxy 域名，web.ifzq.gtimg.cn 主站有 WAF 校验）：
# 用于美股指数（如纳斯达克100）的日线抓取，返回 [[date, open, close, high, low, volume], ...]。
US_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
US_KLINE_HEADERS = {
    "User-Agent": TENCENT_HEADERS["User-Agent"],
    "Referer": "https://gu.qq.com/",
}

TENCENT_FIELD_PE = 39    # 市盈率(TTM)
TENCENT_FIELD_PB = 46    # 市净率
TENCENT_FIELD_DY = 64    # 股息率(%)
TENCENT_FIELD_TIME = 30  # 行情时间戳 YYYYMMDDHHMMSS
TENCENT_FIELD_MARKET_CAP = 45  # 总市值(亿元)

# 国证指数官网：样本权重下载接口（完整成分股权重，每日更新）
CNI_WEIGHT_URL = (
    "https://www.cnindex.com.cn/sample-detail/download-history?indexcode={code}"
)
CNI_HEADERS = {
    "User-Agent": TENCENT_HEADERS["User-Agent"],
    "Referer": "https://www.cnindex.com.cn/module/index-detail.html",
}

# 中证指数官网：行业权重分布接口（cicsType = 1/2/3/4 对应一/二/三/四级行业）
CSI_INDUSTRY_URL = (
    "https://www.csindex.com.cn/csindex-home/index/weight/"
    "industry-weight-two-new/{code}?cicsType={level}"
)
# 中证一级行业权重（部分新指数只发布到一级）
CSI_INDUSTRY_L1_URL = (
    "https://www.csindex.com.cn/csindex-home/index/weight/industry-weight/{code}"
)
CSI_HEADERS = {
    "User-Agent": TENCENT_HEADERS["User-Agent"],
    "Referer": "https://www.csindex.com.cn/",
}
# 行业分类层级：2 = 中证二级行业
INDUSTRY_LEVEL = 2
INDUSTRY_LEVEL_NAME = {1: "一", 2: "二", 3: "三", 4: "四"}

# 成分股总市值分档（单位：亿元）——(名称, 下限, 上限)，上限为 None 表示不封顶
MARKET_CAP_BUCKETS = [
    ("大盘股", 500, None),
    ("中盘股", 100, 500),
    ("小盘股", None, 100),
]

# 东方财富 secid 市场前缀：1=沪市，0=深市
SECID_PREFIX = {"sh": "1", "sz": "0"}


def _request_with_retry(url, tries=3, sleep_seconds=1.5, **kwargs):
    """带重试的 GET：对短暂网络错误重试；对明确的客户端错误码直接失败，不重试。"""
    last_error = None
    for attempt in range(tries):
        try:
            response = requests.get(url, **kwargs)
            if response.status_code == 200:
                return response
            last_error = f"HTTP {response.status_code}"
            # 403/429 多为中证官网的反爬限流，退避后重试通常能过
            if response.status_code in (403, 429):
                time.sleep(sleep_seconds * (attempt + 2))
                continue
            # 4xx 属于客户端错误，重试通常无效，直接失败
            if 400 <= response.status_code < 500:
                break
        except requests.RequestException as e:
            last_error = str(e)
        if attempt < tries - 1:
            time.sleep(sleep_seconds)
    raise requests.RequestException(last_error or "请求失败")


# ===== Wind Alice 官方数据通道（MCP over HTTP）=====
# 用 API Key 直连 Wind 数据服务，取官方日频点位、加权 PB、成份股总市值中位数。
# Key 只从环境变量读取：本地 export WIND_API_KEY=...，GitHub Actions 用仓库 Secret。
# 该通道是点位与估值的唯一来源；失败时保留上一交易日的本地数据，不中断更新、也不做推算。
WIND_MCP_URL = "https://mcp.wind.com.cn/vserver_wind_tools/mcp/"
WIND_API_KEY = os.environ.get("WIND_API_KEY", "").strip()
# 各指数的 Wind 官方代码：日频点位、加权估值走这条通道（ETF 行情不在此列，用新浪免费接口）。
WIND_CODES = {
    "中证红利全收益": "H00922.CSI",
    "智选高股息全收益": "932305CNY010.CSI",
    "红利低波100全收益": "H20955.CSI",
    "A500红利低波全收益": "932422CNY010.CSI",
    "国信价值全收益": "H21052.CSI",
    "中证红利价值全收益": "H20270.CSI",
    # 中证2000：日常「官方加权 PB」与「首次补齐历史 PE/PB 序列」都用这个代码。
    # 这里必须用价格指数 932000.CSI，不能用全收益 932000CNY010.CSI ——
    # Wind 对全收益代码只给 PB、PE 返回空，补历史时会丢一半数据。
    "中证2000全收益": "932000.CSI",
    "万得微盘股指数": "868008.WI",
    "万得微盘股日频等权指数": "8841431.WI",
    "标普红利低波50全收益": "SPCLLHCT.SPI",
    "纳斯达克100指数": "NDX.GI",
    "沪深300全收益": "H00300.CSI",
}

# 价格指数（不含股息再投资）历史数据：画像「各年度收益」图新增的「价格指数」系列。
# 值为 (价格指数代码, 数据源策略)：
#   WIND      = 优先 Wind（与全收益点位同源、同时点、更及时），取不到再回退免费源
#   WIND_ONLY = 只走 Wind；标普官网有 Akamai 防护、无免费源
#   FREE      = 只走免费源；智选高股息 932305 在 Wind 无价格指数 K 线
# 免费源均走中证官网。
PRICE_INDEX_CONFIG = {
    "中证红利全收益": ("000922", "WIND"),
    "智选高股息全收益": ("932305", "FREE"),
    "红利低波100全收益": ("930955", "WIND"),
    "A500红利低波全收益": ("932422", "WIND"),
    "国信价值全收益": ("931052", "WIND"),
    "中证红利价值全收益": ("H30270", "WIND"),
    "标普红利低波50全收益": ("SPCLLHCP.SPI", "WIND_ONLY"),
}
# 价格指数的 Wind 代码：WIND / WIND_ONLY 策略取数用；FREE 策略暂不使用（保留备用，
# 若日后 Wind 补上 932305 价格 K 线再切回 WIND）。
PRICE_INDEX_WIND_CODES = {
    "中证红利全收益": "000922.CSI",
    "智选高股息全收益": "932305.CSI",
    "红利低波100全收益": "930955.CSI",
    "A500红利低波全收益": "932422.CSI",
    "国信价值全收益": "931052.CSI",
    "中证红利价值全收益": "H30270.CSI",
    "标普红利低波50全收益": "SPCLLHCP.SPI",
}
# 价格指数序列嵌入前端时的字段名（与全收益的 dates 对齐，缺失日为 null）
PRICE_FIELD = "price_values"

# WINDIDX 指数的默认历史起点（未单独指定 first_date 时使用）。
WINDIDX_FIRST_DATE = "2015-01-01"
# 走免费数据源的指数（INDEX_CONFIG 里标了 free_only 的）：点位、估值、成分股、行业
# 全部用中证官网免费接口，一律不调用 Wind，省积分。
FREE_ONLY_INDICES = {item["name"] for item in INDEX_CONFIG if item.get("free_only")}
# 这些指数的 PE 用「剔除亏损股」口径（与中证官网一致，避免 2000 只小盘股里
# 600 只亏损股的负盈利把整体法 PE 拉到 100 倍以上），股息率分母用全部权重。
PE_EXCLUDE_LOSSES = {"中证2000全收益"}
DY_TOTAL_WEIGHT = {"中证2000全收益"}

# ===== 估值水位表的指标口径（同时决定要花多少 Wind 积分）=====
# 页面列：PB｜PB 10年分位｜加权股息率｜成分股｜更新日期。各指数「只算、只存」自己
# 需要的那几列，不需要的指标不取数、不写进 HTML（页面单元格显示「—」占位）：
#   PB_ONLY_INDICES  中证2000 —— 只算 PB（PE 仅内部用来续算分位历史）
#   DY_ONLY_INDICES  红利/高股息类 + 国信价值 —— 只算加权股息率，PE/PB 彻底移除
#   纳斯达克100指数   —— 不展示任何估值，且不在 VALUATION_CONFIG 中，不产生请求
#   万得微盘股指数    —— 不在 VALUATION_CONFIG，其 PB 由 _apply_micro_daily 单独处理
PB_ONLY_INDICES = {
    "中证2000全收益",
}
DY_ONLY_INDICES = {
    "中证红利全收益", "智选高股息全收益",
    "红利低波100全收益", "A500红利低波全收益", "中证红利价值全收益",
    "标普红利低波50全收益", "国信价值全收益",
}
# 仍需向 Wind 取「官方加权 PB」的指数（其余指数不再调用 Wind 估值接口）：
#   中证2000 —— 点位与成份股仍走中证官网免费接口，只有 PB 直接用 Wind 官方值，
#               不再按成份股自算（见 FREE_ONLY_PB_OVERRIDE）。
#   万得微盘股指数 —— 不在本循环，其 PB 由 _apply_micro_daily 单独取 Wind。
WIND_PB_INDICES = {
    "中证2000全收益",
}
# 「免费源算 PE/股息率 + Wind 覆盖 PB」的指数：中证2000 属于此类
FREE_ONLY_PB_OVERRIDE = {n for n in WIND_PB_INDICES if n in FREE_ONLY_INDICES}
# 成份股/行业仍取 Wind 的指数：标普系（红利低波50）跟踪 ETF 的持仓
# 是滞后一期披露，用 Wind 的实时成份股更准（其余指数一律走中证/国证官网免费权重文件）
WIND_COMPONENT_INDICES = {"标普红利低波50全收益"}


def valuation_metrics(name):
    """该指数在估值表里需要「计算并保存」的指标集合：{'pb'} / {'dy'} / 空集。

    与页面端 VALUATION_FIELDS 一一对应，两边要一起改。
    """
    if name in PB_ONLY_INDICES:
        return {"pb"}
    if name in DY_ONLY_INDICES:
        return {"dy"}
    return set()

# ===== Wind 调用的重试与熔断策略 =====
# Wind MCP 网关偶发超时、返回空响应、SSE 被截断都很常见，绝大多数重试一次就能拿到。
# 直接回退的话，那项数据就停在上一交易日/免费源，只能靠人工重跑一次 Action 来补，
# 代价远高于在本地多重试几次。
WIND_MAX_ATTEMPTS = 3           # 瞬时故障（5xx/429/空响应/SSE 截断）的总尝试次数
WIND_TIMEOUT_ATTEMPTS = 2       # 超时类只多试 1 次：每次都要等满 timeout，成本太高
WIND_RETRY_DELAYS = (3, 8)      # 第 1、2 次重试前的等待秒数（指数退避，避免打到同一个坏节点）
WIND_CONNECT_TIMEOUT = 15       # 连接超时单独设短：网络不通时快速失败，而不是干等 180s
WIND_MAX_CONSECUTIVE_FAILS = 2  # 连续几个调用彻底失败即熔断当轮 Wind，防止网关宕机拖死流程
WIND_FAIL_TIME_BUDGET = 240     # 本轮因失败累计耗时上限（秒），超过即熔断

# 本次运行内 Wind 通道是否已被判定不可用（鉴权失败/额度不足/连续失败等），避免每个指数重复试错
_WIND_STATE = {"ok": True, "reason": "", "consecutive_fail": 0, "failed_seconds": 0.0}
# 本次运行的 Wind 调用计数（工具名 -> 次数），结束时打印，便于核对积分消耗
_WIND_USAGE = {}
# 本轮取数失败清单：{工具｜参数: (原因, 类型)}。类型 retry = 瞬时故障（值得自动补抓一轮），
# fatal = 参数类错误（补抓也没用，只为提示）
_WIND_FAILURES = {}

# 自动补抓用的环境变量：子进程里置 1，保证「整轮补抓」最多只做一次，不会无限递归
WIND_AUTO_RETRY_ENV = "WIND_AUTO_RETRY_ROUND"
WIND_AUTO_RETRY_DELAY = 30      # 补抓前等待秒数，给网关留出恢复时间


def _record_wind_failure(tool_name, params, reason, kind="retry"):
    """登记一处取数失败（同一请求只记一次），供结束时汇总与自动补抓判断。"""
    key = f"{tool_name}｜{json.dumps(params, ensure_ascii=False)[:90]}"
    _WIND_FAILURES.setdefault(key, (str(reason)[:140], kind))


def wind_has_retryable_failure():
    """是否有值得再跑一轮的失败：只认瞬时故障，参数类错误补也没用。"""
    return any(kind == "retry" for _reason, kind in _WIND_FAILURES.values())


def wind_failures_report():
    """汇总本轮未取到的 Wind 数据：打印清单，并在 Actions 里打一条黄色告警。"""
    if not _WIND_FAILURES:
        return
    print(f"\n⚠️ 本轮有 {len(_WIND_FAILURES)} 处 Wind 取数未成功，"
          f"对应数据已改用免费源或停在上一交易日（不做推算）：")
    for key, (reason, _kind) in _WIND_FAILURES.items():
        print(f"   • {key}｜{reason}")
    print("   这些数据下次运行会自动补齐；若想立刻补齐，再点一次 Run workflow 即可。")
    # 这一行会被 GitHub Actions 渲染成黄色告警，比在一大堆日志里翻更醒目
    print(f"::warning::Wind 取数有 {len(_WIND_FAILURES)} 处失败，"
          f"部分估值/点位停在上一交易日，建议再运行一次补齐")


def wind_usage_report():
    """打印本次运行的 Wind 调用汇总（次数），方便对照账户积分明细。"""
    if not _WIND_USAGE:
        return
    total = sum(_WIND_USAGE.values())
    detail = "、".join(f"{k} × {v}" for k, v in
                      sorted(_WIND_USAGE.items(), key=lambda kv: -kv[1]))
    print(f"📊 本次运行 Wind 调用合计 {total} 次：{detail}")


def wind_configured():
    """是否配置了 API Key 且通道未被判定失效。"""
    return bool(WIND_API_KEY) and _WIND_STATE["ok"]


def _parse_wind_response(resp):
    """解析 Wind MCP 网关响应，并判断这次失败值不值得重试。

    返回 (status, text)：
      ok     —— 成功（text 为工具输出，允许空字符串：该区间本来就没有数据）
      retry  —— 瞬时故障：5xx/429/空响应/SSE 被截断/限流，重试通常即可成功
      auth   —— 鉴权失败，整轮停用 Wind
      quota  —— 积分或额度不足，整轮停用 Wind
      fatal  —— 其它业务错误（参数不对等），重试无意义
    """
    if resp.status_code != 200:
        if resp.status_code in (401, 403):
            return "auth", f"HTTP {resp.status_code}"
        if resp.status_code == 402:
            return "quota", "HTTP 402（积分不足）"
        if resp.status_code >= 500 or resp.status_code == 429:
            return "retry", f"HTTP {resp.status_code}"
        return "fatal", f"HTTP {resp.status_code}"

    # 服务端返回 SSE（text/event-stream），requests 对这类响应默认按
    # Latin-1 解码，中文会变乱码，必须强制 UTF-8。
    resp.encoding = "utf-8"
    body = resp.text or ""
    if not body.strip():
        return "retry", "返回空响应"

    msg = None
    # 正常取数走 SSE；出错时（如积分余额不足）服务端直接回普通 JSON，两种格式都要能解析，
    # 否则真实原因会被「空响应」掩盖。
    if body.lstrip().startswith("{"):
        try:
            msg = json.loads(body)
        except json.JSONDecodeError:
            msg = None
    if msg is None:
        # 响应体较大时单个 JSON 会被拆成多条 data: 行，按 SSE 规范用换行拼接后再解析。
        events, cur = [], []
        for ln in body.splitlines():
            if ln.startswith("data:"):
                cur.append(ln[5:].lstrip())
            elif not ln.strip() and cur:
                events.append(cur)
                cur = []
        if cur:
            events.append(cur)
        if not events:
            return "retry", "返回空响应"
        for chunk in ("\n".join(events[0]), "".join(events[0])):
            try:
                msg = json.loads(chunk)
                break
            except json.JSONDecodeError:
                continue
    if msg is None:
        # SSE 被截断或拼接失败：重试一次基本就能恢复
        return "retry", "响应内容无法解析为 JSON"

    if msg.get("error"):
        err = msg["error"]
        text = (json.dumps(err, ensure_ascii=False) if isinstance(err, dict)
                else str(err))[:200]
        low = text.lower()
        if any(k in low for k in ("rate limit", "too many", "限流", "频率", "busy", "timeout")):
            return "retry", text
        return "fatal", text

    result = msg.get("result") or {}
    content = result.get("content") or [{}]
    text = (content[0] or {}).get("text", "") or ""
    if result.get("isError"):
        # 积分余额不足 / 额度用尽等账户级问题：本次运行整体停用 Wind 通道
        code = (result.get("structuredContent") or {}).get("code")
        if code == 402 or any(k in text for k in ("余额不足", "积分", "额度", "余额")):
            return "quota", text[:200]
        return "fatal", text[:200] or "Wind 工具返回错误"
    return "ok", text


def _wind_call(tool_name, params, timeout=120):
    """调用 Wind MCP 网关上的数据工具，返回其文本结果；失败抛异常。

    瞬时故障（超时、5xx、429、空响应、SSE 截断）按指数退避重试：
    这类抖动多半重试一次就能拿到，比直接回退、再人工重跑一次 Action 划算得多。
    鉴权失败与积分不足不重试，直接熔断当轮 Wind 通道。
    """
    if not WIND_API_KEY:
        raise RuntimeError("未配置 WIND_API_KEY")
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "market_call_tool",
                          "arguments": {"toolName": tool_name,
                                        "arguments": json.dumps(params, ensure_ascii=False)}}}
    headers = {"Authorization": "Bearer " + WIND_API_KEY,
               "Accept": "application/json, text/event-stream"}

    last_error = "未知错误"
    attempt = 0
    max_attempts = WIND_MAX_ATTEMPTS
    while attempt < max_attempts:
        attempt += 1
        started = time.monotonic()
        try:
            resp = requests.post(WIND_MCP_URL, json=payload, headers=headers,
                                 timeout=(WIND_CONNECT_TIMEOUT, timeout))
            status, text = _parse_wind_response(resp)
        except requests.Timeout:
            # 超时要等满 timeout 才返回，重试成本高，只多试一次
            status, text = "retry", f"请求超时（等待 {timeout}s 无响应）"
            max_attempts = min(max_attempts, WIND_TIMEOUT_ATTEMPTS)
        except requests.RequestException as e:
            # 连接被拒 / DNS 失败等，通常很快返回，按普通瞬时故障处理
            status, text = "retry", f"{type(e).__name__}: {str(e)[:120]}"

        if status == "ok":
            _WIND_STATE["consecutive_fail"] = 0
            _WIND_USAGE[tool_name] = _WIND_USAGE.get(tool_name, 0) + 1
            return text

        if status == "auth":
            _WIND_STATE.update(ok=False, reason=f"鉴权失败（{text}）")
            raise RuntimeError(f"Wind 鉴权失败（{text}），本次改用免费源或保留本地数据")

        if status == "quota":
            _WIND_STATE.update(ok=False, reason=f"积分不足（{text[:80]}）")
            raise RuntimeError(
                f"Wind 积分余额不足，本次改用其它免费源或保留本地数据：{text[:120]}")

        if status == "fatal":
            # 参数类错误重试也没用；只影响这一项，不熔断整轮，也不触发自动补抓
            _record_wind_failure(tool_name, params, text, kind="fatal")
            raise RuntimeError(text)

        # status == "retry"
        last_error = text
        _WIND_STATE["failed_seconds"] += time.monotonic() - started
        if attempt < max_attempts:
            delay = WIND_RETRY_DELAYS[min(attempt - 1, len(WIND_RETRY_DELAYS) - 1)]
            print(f"   ↻ Wind {tool_name} 第 {attempt} 次尝试失败（{text}），{delay}s 后重试")
            time.sleep(delay)

    # 重试耗尽：登记失败清单，并在连续失败/超时预算耗尽时熔断当轮 Wind
    _WIND_STATE["consecutive_fail"] += 1
    _record_wind_failure(tool_name, params, last_error)
    if (_WIND_STATE["consecutive_fail"] >= WIND_MAX_CONSECUTIVE_FAILS
            or _WIND_STATE["failed_seconds"] >= WIND_FAIL_TIME_BUDGET):
        _WIND_STATE.update(
            ok=False,
            reason=f"连续 {_WIND_STATE['consecutive_fail']} 次失败（{last_error[:60]}）")
        print(f"⚠️ Wind 通道连续失败 {_WIND_STATE['consecutive_fail']} 次"
              f"（累计耗时 {_WIND_STATE['failed_seconds']:.0f}s），"
              f"本轮剩余数据改用免费源或保留本地数据，不再继续空等。")
    raise requests.RequestException(f"Wind 调用失败（{tool_name}）：{last_error}")


def wind_index_kline(windcode, begin_date, end_date):
    """取指数日频收盘点位，返回 {YYYY-MM-DD: 收盘}；无数据返回空 dict。"""
    text = _wind_call("get_index_kline", {
        "windcode": windcode, "begin_date": begin_date,
        "end_date": end_date, "period": "10", "count": 0,
    })
    doc = json.loads(text)
    block = doc.get("data") or {}
    if isinstance(block, dict) and isinstance(block.get("data"), dict):
        block = block["data"]
    rows = (block or {}).get("rows") or []
    cols = [c.get("name") for c in (block or {}).get("columns") or []]
    i_time = cols.index("TIME") if "TIME" in cols else 0
    i_close = cols.index("MATCH") if "MATCH" in cols else 2
    out = {}
    for row in rows:
        try:
            # 日期用 _norm_wind_date 归一：Wind 有时返回 2026-11-12T15:00:02，
            # 有时只返回 20261112，直接截前 10 位会写出「20261112」这种非法键，
            # 前端按字符串比较日期时会当成新的一天插到末尾，把序列搞乱。
            d = _norm_wind_date(row[i_time])
            v = float(row[i_close])
        except (IndexError, TypeError, ValueError):
            continue
        if d and v > 0:
            out[d] = v
    return out


def _norm_wind_date(raw):
    """把 Wind 的 20261105 / 2026-11-05T15:00:02 统一成 YYYY-MM-DD。"""
    s = str(raw).strip()
    m = re.match(r"^(\d{4})-?(\d{2})-?(\d{2})", s)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def wind_index_pb_series(windcode="868008.WI", begin_date=None, end_date=None):
    """取指数日频 PB 序列，返回 {YYYY-MM-DD: PB}。

    逐日序列是各交易日收盘后重算值，与指数点位同步变动；而「某日市净率」
    的单日快照查询可能返回滞后一日的值（实测 2026-11-05 快照给 2.0287，
    序列给 2.0873，后者才与当日 +2.93% 的涨幅吻合），因此 PB 一律以本函数为准。
    单次最多返回 100 个交易日，长区间需由调用方分段。
    """
    # 问法里只写 Wind 代码、不能带指数中文名：带「万得微盘股指数」时，Wind 会
    # 忽略括号里的代码而按名字取数——传入 932000.CSI 也会返回微盘的 PB（实测
    # 2026-11-16 微盘 1.9314 / 中证2000 2.161，带名字时两者都给了 1.9314）。
    question = (f"请逐行列出指数({windcode})在{begin_date}至{end_date}"
                f"期间每个交易日的市净率PB，按日期升序，不要汇总")
    doc = json.loads(_wind_call("get_index_fundamentals", {"question": question}))
    blocks = (doc.get("data") or {}).get("data") or []
    out = {}
    for blk in blocks:
        names = [c.get("name", "") for c in blk.get("columns") or []]
        for row in blk.get("rows") or []:
            d, pb = None, None
            for name, val in zip(names, row):
                if name == "日期" and val:
                    d = _norm_wind_date(val)
                elif "市净率" in name and isinstance(val, (int, float)):
                    pb = float(val)
            if d and pb and pb > 0:
                out[d] = round(pb, 4)
    return out


def wind_index_valuation_full(name, trade_date=None):
    """取指数官方加权 PE / PB / 股息率，返回 {"pe","pb","dy","date"}。

    Wind 的 get_index_fundamentals 按成份股加权聚合返回一行指数数据；当指数
    层面缺某项指标时（例如中证2000 没有股息率），结果会下钻成个股明细，因此
    解析时只认「首列等于目标 Wind 代码」的那一行，避免把个股值当成指数值。
    """
    code = WIND_CODES.get(name)
    if not code:
        return None
    when = trade_date or "最新交易日"
    text = _wind_call("get_index_fundamentals", {
        "question": f"查询{code}在{when}的市盈率PE、市净率PB、股息率"}, timeout=150)
    blocks = (json.loads(text).get("data") or {}).get("data") or []
    out = {"pe": None, "pb": None, "dy": None, "date": None}
    for blk in blocks:
        names = [c.get("name", "") for c in blk.get("columns") or []]
        for row in blk.get("rows") or []:
            if not row or str(row[0]).strip().upper() != code.upper():
                continue
            for col, val in zip(names, row):
                try:
                    fv = float(val)
                except (TypeError, ValueError):
                    fv = None
                if fv:  # 0 视为缺失（如标普指数无 PE 时 Wind 返回 0）
                    if "市盈率" in col and out["pe"] is None:
                        out["pe"] = fv
                    elif "市净率" in col and out["pb"] is None:
                        out["pb"] = fv
                    elif "股息率" in col and out["dy"] is None:
                        out["dy"] = fv
                m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", col)
                if m and not out["date"]:
                    out["date"] = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    if out["pb"] is None and out["pe"] is None:
        return None
    return out


def wind_index_pepb_series(windcode, begin_date, end_date, page_rows=100,
                           max_calls=30, freq="每个交易日"):
    """取指数 PE / PB 序列，返回 ({date: pe}, {date: pb})。

    与 wind_index_pb_series 同源，但一次问答同时取 PE 与 PB；接口单次最多返回
    100 行，因此按日期窗口滚动翻页。仅用于「第一次把某个指数纳入工具时」补齐
    历史估值序列（中证2000 之类官网不提供历史 PE/PB 的指数），日常更新不调用。

    PE 必须写明「市盈率PE_TTM_剔除亏损股」这一固定问法：只写「市盈率PE」时，
    Wind 返回的是含亏损股负盈利的整体法（中证2000 会到 127 倍），与官网口径
    （约 37 倍）差 3 倍多，也会让估值分位完全失真。
    """
    pe_map, pb_map = {}, {}
    cursor = begin_date
    for _ in range(max_calls):
        fields = "市盈率PE_TTM_剔除亏损股、市净率PB"
        question = (f"请逐行列出指数({windcode})在{cursor}至{end_date}期间{freq}的"
                    f"{fields}，按日期升序，不要汇总")
        doc_text = _wind_call("get_index_fundamentals", {"question": question},
                              timeout=180)
        try:
            doc = json.loads(doc_text)
        except ValueError:
            # 区间内没有数据时 Wind 直接回一句「没找到数据」，按空结果处理
            print(f"Wind 历史估值：{doc_text[:40] or '空响应'}（{cursor} 起），停止翻页")
            break
        blocks = (doc.get("data") or {}).get("data") or []
        got = 0
        newest = None
        for blk in blocks:
            names = [c.get("name", "") for c in blk.get("columns") or []]
            for row in blk.get("rows") or []:
                d, pe, pb = None, None, None
                for name, val in zip(names, row):
                    if name == "日期" and val:
                        d = _norm_wind_date(val)
                    elif "市盈率" in name and isinstance(val, (int, float)):
                        pe = float(val)
                    elif "市净率" in name and isinstance(val, (int, float)):
                        pb = float(val)
                if not d:
                    continue
                got += 1
                newest = max(newest or d, d)
                if pe and pe > 0:
                    pe_map[d] = round(pe, 4)
                if pb and pb > 0:
                    pb_map[d] = round(pb, 4)
        if got < page_rows or not newest or newest >= end_date:
            break
        # 下一页从"最新一天"继续（含当天，接口按自然日截断即可，重复点会被覆盖）
        cursor = newest
    return pe_map, pb_map


def seed_pepb_history_from_wind(name, begin_date="2015-01-01",
                                freq="每个交易日", min_points=100):
    """一次性用 Wind 补齐某指数的历史 PE/PB 序列（仅首次纳入工具时调用）。

    中证官网只提供最近 20 个交易日的市盈率/股息率文件，没有长历史 PE/PB，
    因此「近10年估值分位」必须借助 Wind 补一段序列。补齐一次即可：之后每天由
    脚本按中证官网免费权重文件 + 个股行情自算最新值并追加，不再调用 Wind。
    """
    code = WIND_CODES.get(name)
    if not code:
        print(f"⚠️ {name}：未配置 Wind 代码，跳过历史估值补齐")
        return None
    if not wind_configured():
        print(f"⚠️ {name}：Wind 通道不可用（未配置密钥或额度不足），估值分位暂时留空")
        return None
    end = now_cn().strftime("%Y-%m-%d")
    try:
        # 按「日频」补历史：微盘拥挤度用「微盘 PB / 中证2000 PB」比值，需要与微盘的
        # pb_daily（日频）逐日对齐，周频样本会让比值曲线前段稀疏、分位失真。
        # 代价是一次性约 8 次调用（3 年多约 780 个交易日，接口每页 100 行），
        # 之后每天由中证官网数据追加，不再调用 Wind。
        pe_map, pb_map = wind_index_pepb_series(
            code, begin_date, end, freq=freq)
    except Exception as e:
        print(f"⚠️ {name}：Wind 历史 PE/PB 补齐失败（{str(e)[:70]}），估值分位暂时留空，下次运行会重试")
        return None
    dates = sorted(set(pe_map) | set(pb_map))
    if len(dates) < min_points:
        print(f"⚠️ {name}：Wind 只返回 {len(dates)} 个历史点，暂不写入")
        return None
    print(f"{name}：Wind 一次性补齐 {len(dates)} 个历史点"
          f"（{dates[0]} ~ {dates[-1]}），此后按免费数据每日追加，不再调用 Wind")
    return {"dates": dates,
            "pe": [pe_map.get(d) for d in dates],
            "pb": [pb_map.get(d) for d in dates]}


def wind_index_valuation(windcode="868008.WI", trade_date=None):
    """取指数加权 PB、PE；成份股总市值中位数仅在接口恰好返回时解析。

    返回 {"pb","pe","mcap","date"}；不传 trade_date 时取最新交易日。
    解析不到 PB 时返回 None，由调用方回退到自算口径。

    注意：该接口按自然语言解析取数口径，问法必须固定。实测「加权市净率」
    会被解析成另一套口径（返回 5.07，与万得终端的 2.03 不符），
    因此这里固定用「市净率PB、市盈率PE」的模板问法。
    2026-11-13 起该接口不再返回「成份股总市值中位数」，mcap 通常为 None，
    由调用方 `_apply_micro_daily` 改用「全市场市值最小 400 只」自算。
    """
    if trade_date:
        y, m, d = trade_date.split("-")
        when = f"{int(y)}年{int(m)}月{int(d)}日"
    else:
        when = "最新交易日"
    # 单日快照只用来拿 PE / 市值中位数 / 日期；PB 以逐日序列为准（快照常滞后一日）。
    # 关键：快照解析失败时**不能直接放弃**——序列里往往仍有当天的 PB。
    # 旧版在取序列之前就 `if pb is None: return None`，导致快照一失效，
    # 逐日序列这条更可靠的路径根本不会执行，pb_daily 就永久停更。
    pb = pe = mcap = None
    data_date = None
    try:
        question = f"查询指数({windcode}){when}的市净率PB、市盈率PE"
        doc = json.loads(_wind_call("get_index_fundamentals", {"question": question}))
        blocks = (doc.get("data") or {}).get("data") or []
        for blk in blocks:
            names = [c.get("name", "") for c in blk.get("columns") or []]
            for row in blk.get("rows") or []:
                for name, val in zip(names, row):
                    # 「交易时间」形如 20261105 15:00:02，比「日期」列更常返回，优先采信
                    if "交易时间" in name and val:
                        data_date = _norm_wind_date(val) or data_date
                    elif name == "日期" and val:
                        data_date = _norm_wind_date(val) or data_date
                    elif "市值中位数" in name and isinstance(val, (int, float)):
                        mcap = float(val)
                    elif "市净率" in name and isinstance(val, (int, float)):
                        pb = float(val)
                    elif "市盈率" in name and isinstance(val, (int, float)):
                        pe = float(val)
    except Exception as e:
        print(f"微盘估值：单日快照查询失败，改由逐日序列取值: {e}")

    # 逐日序列：PB 的权威来源（单日快照会滞后一日，见 wind_index_pb_series）。
    # 整段序列一并回传，调用方用它校正滞后值、并补齐漏跑的交易日。
    series = {}
    if trade_date:
        try:
            begin = (datetime.strptime(trade_date, "%Y-%m-%d")
                     - timedelta(days=12)).strftime("%Y-%m-%d")
            series = wind_index_pb_series(windcode, begin, trade_date)
            if series.get(trade_date):
                pb = series[trade_date]
                data_date = data_date or trade_date
        except Exception as e:
            print(f"微盘估值：PB 序列查询失败，沿用快照值 {pb}: {e}")

    if pb is None:
        return None
    return {"pb": round(pb, 4), "pe": round(pe, 4) if pe is not None else None,
            "mcap": round(mcap, 4) if mcap is not None else None, "date": data_date,
            "series": series}


def fetch_risk_free_rate():
    """抓取中债国债收益率曲线最新的 10 年期到期收益率（%）。

    只用中国债券信息网（yield.chinabond.com.cn）的免费收益率曲线接口，
    不再调用 Wind EDB（省积分：该值与 Wind 完全同源，无需付费）。
    返回 (收益率%, 曲线日期)；失败返回 (None, "")。
    """
    url = "https://yield.chinabond.com.cn/cbweb-mn/yc/inityc"
    payload = {"xyzSelect": "txy", "workTime": "", "dxbj": "0", "qxll": "0",
               "yqqxN": "N", "yqqxK": "K", "wrjxCBFlag": "0"}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": "https://yield.chinabond.com.cn/cbweb-cbrc-web",
    }
    last_error = None
    for attempt in range(3):
        try:
            response = requests.post(url, data=payload, headers=headers, timeout=20)
            if response.status_code == 200:
                data = response.json()
                block = data[1][1][0]
                worktime = str(block.get("worktime", ""))
                for x, y in block["seriesData"]:
                    if abs(float(x) - 10.0) < 1e-6:
                        return round(float(y), 2), worktime
                return None, ""
            last_error = f"HTTP {response.status_code}"
        except (requests.RequestException, ValueError, KeyError, IndexError) as e:
            last_error = str(e)
        if attempt < 2:
            time.sleep(1.5)
    print(f"中债10年期国债收益率抓取失败: {last_error}")
    return None, ""



def fetch_etf_from_eastmoney(code, market):
    """东方财富行情接口：f43 为最新价，需按 f59 的小数位还原。"""
    secid = f"{SECID_PREFIX.get(market, '1')}.{code}"
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {"secid": secid, "fields": "f43,f57,f58,f59,f60,f86"}
    try:
        response = _request_with_retry(
            url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        payload = response.json()
        data = payload.get("data") or {}
        price, scale = data.get("f43"), data.get("f59")
        if price is None or scale is None:
            return {}
        factor = 10 ** int(scale)
        quote = {
            "price": round(float(price) / factor, 4),
            "name": data.get("f58") or "",
        }
        if data.get("f60") is not None:
            quote["prev_close"] = round(float(data["f60"]) / factor, 4)
        if data.get("f86"):
            quote["quote_date"] = ts_to_date_cn(data["f86"])
        return quote
    except (requests.RequestException, ValueError, TypeError, KeyError) as e:
        print(f"东方财富 ETF {code} 抓取失败: {e}")
    return {}


def fetch_etf_from_kline(code, market):
    """日 K 线兜底：取最后一根收盘价，解决盘前（快照最新价为 0）ETF 不更新的问题。

    主用腾讯 `newfqkline`（与美股指数同一个接口，A 股 ETF 也返回 day 数组，
    最后一根可能是当日盘中价，与快照口径一致）；东财 push2his 作备选——
    该域名对连续请求较敏感，实测会间歇性 RemoteDisconnected，不能当唯一来源。
    口径：**不复权**（param 不传 fq），因为「现价 ÷ 前高对应价」按真实成交价换算，
    复权价会与历史点位对不上。
    """
    symbol = f"{market}{code}"
    try:
        r = _request_with_retry(
            US_KLINE_URL, params={"param": f"{symbol},day,,,5,"},
            headers=US_KLINE_HEADERS, timeout=20)
        data = r.json().get("data")
        rows = ((data or {}).get(symbol) or {}).get("day") or []
        if rows:
            last = rows[-1]
            if len(last) >= 3 and last[2] is not None:
                close = float(last[2])
                if close > 0:
                    return {"price": round(close, 4), "quote_date": str(last[0])}
    except (requests.RequestException, ValueError, TypeError, KeyError):
        pass

    secid = f"{SECID_PREFIX.get(market, '1')}.{code}"
    try:
        r = _request_with_retry(
            "https://push2his.eastmoney.com/api/qt/stock/kline/get",
            params={"secid": secid, "fields1": "f1,f2,f3,f4,f5,f6",
                    "fields2": "f51,f52,f53", "klt": "101", "fqt": "0",
                    "end": "20500101", "lmt": "5"},
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
            timeout=20)
        data = r.json().get("data") or {}
        klines = data.get("klines") or []
        if klines:
            parts = klines[-1].split(",")
            if len(parts) >= 3:
                close = float(parts[2])
                if close > 0:
                    return {"price": round(close, 4), "name": data.get("name") or "",
                            "quote_date": parts[0]}
    except (requests.RequestException, ValueError, TypeError, KeyError):
        pass
    return {}


def fetch_etf_from_sina(code, market):
    """新浪行情接口，作为东方财富不可用时的备用源。"""
    url = "https://hq.sinajs.cn/list=" + f"{market}{code}"
    try:
        response = _request_with_retry(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"},
            timeout=20,
        )
        # 该接口返回 GBK 编码文本：名称,今开,昨收,最新价,最高,最低,...,日期,时间
        response.encoding = "gbk"
        body = response.text
        if '="' not in body:
            return {}
        fields = body.split('="')[1].strip('";\n').split(",")
        if len(fields) < 32:
            return {}
        return {
            "price": float(fields[3]),
            "prev_close": float(fields[2]),
            "name": fields[0],
            "quote_date": fields[30],
        }
    except (requests.RequestException, ValueError, IndexError) as e:
        print(f"新浪 ETF {code} 抓取失败: {e}")
    return {}


def fetch_etf_quotes_batch_sina():
    """一次性批量抓取全部 ETF 行情（纯免费源，不消耗 Wind 积分）。

    用新浪批量接口：一次请求即可拿到全部代码的收盘价与前收盘
    （逐只请求极易触发 Forbidden 限流）。个别缺失的在 fetch_etf_quote
    里再按「东财 → 新浪单只」兜底。
    """
    all_metas = [m for v in ETF_CONFIG.values() for m in etf_metas_of(v)]
    codes = [meta["code"] for meta in all_metas]
    if not codes:
        return {}
    symbols = ",".join(f"{meta['market']}{meta['code']}" for meta in all_metas)
    url = "https://hq.sinajs.cn/list=" + symbols
    quotes = {}
    try:
        response = _request_with_retry(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"},
            timeout=20,
        )
        response.encoding = "gbk"
        for line in response.text.strip().split("\n"):
            matched = re.search(r'hq_str_[a-z]{2}(\d{6})="', line)
            if not matched or '="' not in line:
                continue
            fields = line.split('="')[1].strip('";\n').split(",")
            if len(fields) < 32:
                continue
            try:
                price = float(fields[3])
            except (ValueError, IndexError):
                continue
            # 盘前（约 09:15 之前）新浪给的最新价是 0.000，不能当收盘价写库，
            # 也不能算「取到了」——留空让 fetch_etf_quote 走东财兜底或保留旧值。
            if price <= 0:
                continue
            try:
                quotes[matched.group(1)] = {
                    "price": price,
                    "prev_close": float(fields[2]),
                    "name": fields[0],
                    "quote_date": fields[30],
                }
            except (ValueError, IndexError):
                continue
    except (requests.RequestException, ValueError) as e:
        print(f"新浪批量行情抓取失败: {e}")
        return {}

    missing = [c for c in codes if c not in quotes]
    print(f"新浪批量行情：获取 {len(quotes)}/{len(codes)} 只 ETF"
          + (f"，无有效报价 {','.join(missing)}（盘前或停牌）" if missing else ""))
    return quotes


def fetch_etf_quote(etf_meta, batch_quotes=None):
    """优先复用批量结果，再按 东方财富 -> 新浪单只 的顺序兜底。"""
    hit = (batch_quotes or {}).get(etf_meta["code"])
    if hit and hit.get("price"):
        return hit
    # 兜底顺序：东财快照 → 新浪快照 → 东财日K。
    # 日K 放最后，专门解决盘前运行（快照最新价为 0）时 ETF 整天不更新的问题。
    for fetcher in (fetch_etf_from_eastmoney, fetch_etf_from_sina, fetch_etf_from_kline):
        quote = fetcher(etf_meta["code"], etf_meta["market"])
        if quote.get("price") and quote["price"] > 0:
            return quote
    return {}


def build_etf_block(data_obj, etf_meta, quote):
    """把各条回撤分位线换算成 ETF 价格。

    指数点位与 ETF 价格近似等比，故先由「现价 /(1+当前回撤)」反推出零回撤
    （即历史前高）对应的价格，再按分位线自身的回撤幅度折算：
        price(dd) = peak_price * (1 + dd / 100)

    序列字段（drawdowns/percentiles）已不内嵌 HTML，这里由 values 现算：
    当前回撤 = 末点相对历史前高；分位线末值 = 最后一个完整窗口的分位。
    """
    values = data_obj.get("values") or []
    if not values:
        return {}

    drawdowns = _calc_drawdowns(values)
    current_dd = float(drawdowns[-1])
    price = float(quote["price"])
    denominator = 1 + current_dd / 100.0
    if abs(denominator) < 1e-9:
        return {}
    peak_price = price / denominator  # 回撤 0% 时的价格，即前高对应价

    levels = {}
    for p_name, (years, q) in PERCENTILE_SPECS.items():
        w = 1218 if years == 5 else 2431
        window = drawdowns[-w:]
        if len(window) < w:
            levels[p_name] = None
        else:
            last_q = float(np.percentile(window, (100 - q)))  # linear 插值，同 pandas rolling quantile
            levels[p_name] = round(peak_price * (1 + last_q / 100.0), 4)

    return {
        "code": etf_meta["code"],
        "name": etf_meta.get("name") or quote.get("name") or "",
        "price": round(price, 4),
        "prev_close": quote.get("prev_close"),
        "price_date": quote.get("quote_date"),
        "index_date": data_obj["dates"][-1] if data_obj.get("dates") else None,
        "current_drawdown": round(current_dd, 2),
        "peak_price": round(peak_price, 4),
        "levels": levels,
        "updated_at": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _etf_block_same(new_block, old_block):
    """比较新旧 ETF 价格块（忽略每次运行都会变的 updated_at）。"""
    if not new_block or not old_block:
        return False
    for k in ("code", "name", "price", "price_date", "levels", "current_drawdown"):
        if new_block.get(k) != old_block.get(k):
            return False
    return True


def _tracking_changed(prev, cur):
    """比较新旧跟踪数据（忽略 updated_at），判断是否需要写回。"""
    for k in ("fund_code", "fund_name", "inception", "periods", "years",
              "years_year", "skipped_periods", "nav"):
        if (prev or {}).get(k) != cur.get(k):
            return True
    return False


def _parse_pct(raw):
    """把 '5.96%' 这类文本转成浮点数；'---' 或空值返回 None。"""
    if raw is None:
        return None
    text = str(raw).strip().replace("%", "").replace(",", "")
    if text in ("", "---", "--", "-"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def fetch_fund_period_returns(code):
    """抓取天天基金「阶段涨幅」，返回 {阶段名: 收益率(%)}。"""
    url = "https://fundf10.eastmoney.com/FundArchivesDatas.aspx"
    params = {"type": "jdzf", "code": code, "to": "", "per": "1", "sdate": "", "edate": ""}
    headers = dict(FUND_F10_HEADERS, Referer=f"https://fundf10.eastmoney.com/jdzf_{code}.html")
    result = {}
    try:
        response = requests.get(url, params=params, headers=headers, timeout=25)
        response.encoding = "utf-8"
        for block in re.findall(r"<ul>(.*?)</ul>", response.text, re.S):
            title = re.search(r"class='title'>([^<]*)<", block)
            values = re.findall(r"<li class='tor[^']*'>([^<]*)<", block)
            if not title or not values:
                continue
            pct = _parse_pct(values[0])  # 第一个数值列即“涨幅”
            if pct is not None:
                result[title.group(1).strip()] = pct
    except (requests.RequestException, ValueError, TypeError) as e:
        print(f"抓取基金 {code} 阶段涨幅失败: {e}")
    return result


def fetch_fund_year_returns(code):
    """抓取天天基金「年度涨幅」，返回 {年份字符串: 收益率(%)}。"""
    url = "https://fundf10.eastmoney.com/FundArchivesDatas.aspx"
    params = {"type": "yearzf", "code": code, "to": "", "per": "1", "sdate": "", "edate": ""}
    headers = dict(FUND_F10_HEADERS, Referer=f"https://fundf10.eastmoney.com/jdzf_{code}.html")
    result = {}
    try:
        response = requests.get(url, params=params, headers=headers, timeout=25)
        response.encoding = "utf-8"
        text = response.text
        year_headers = re.findall(r"<th>(\d{4})年度</th>", text)
        values_row = []
        for tr in re.findall(r"<tr>(.*?)</tr>", text, re.S):
            cells = [re.sub(r"<[^>]+>", "", x).strip() for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if cells and cells[0] == "阶段涨幅":
                values_row = cells[1:]
                break
        for year, raw in zip(year_headers, values_row):
            pct = _parse_pct(raw)
            if pct is not None:
                result[year] = pct
    except (requests.RequestException, ValueError, TypeError) as e:
        print(f"抓取基金 {code} 年度涨幅失败: {e}")
    return result


def compute_index_returns(data_obj):
    """用页面内的全收益指数日序列，算出与天天基金同口径的收益。

    年度收益 = 该年最后一个交易日点位 / 上一年最后一个交易日点位 - 1；
    今年来   = 最新点位 / 上一年最后一个交易日点位 - 1。
    """
    dates = data_obj.get("dates") or []
    values = data_obj.get("values") or []
    if len(dates) < 2 or len(values) < 2:
        return {"periods": {}, "years": []}

    def value_at_or_before(target_date):
        idx = bisect_left(dates, target_date)
        if idx < len(dates) and dates[idx] == target_date:
            return values[idx]
        return values[idx - 1] if idx > 0 else None

    def pct_return(start_value):
        if not start_value:
            return None
        return round((values[-1] / start_value - 1) * 100, 2)

    last_date = datetime.strptime(dates[-1], "%Y-%m-%d")

    periods = {"今年来": pct_return(value_at_or_before(f"{last_date.year - 1}-12-31"))}

    # 年度收益：从指数序列起始年到上一个完整自然年，全部列出
    first_year = int(dates[0][:4])
    years_out = []
    for y in range(last_date.year - 1, first_year - 1, -1):
        start = value_at_or_before(f"{y - 1}-12-31")
        end = value_at_or_before(f"{y}-12-31")
        if start and end:
            years_out.append({"year": y, "value": round((end / start - 1) * 100, 2)})

    return {"periods": periods, "years": years_out}


def fetch_fund_inception(code):
    """从天天基金净值序列取首个净值日（近似成立日）。

    天天基金的“阶段涨幅”对存续不足的基金会给出不可靠数值（例如成立 1.5 年的基金
    也会列出近3年、近5年涨幅），因此需要用真实存续长度来过滤可对比的阶段。
    """
    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    try:
        response = requests.get(url, headers=FUND_F10_HEADERS, timeout=25)
        response.encoding = "utf-8"
        match = re.search(r"Data_ACWorthTrend\s*=\s*(\[.*?\]);", response.text, re.S)
        if not match:
            return None
        series = json.loads(match.group(1))
        if not series:
            return None
        return datetime.fromtimestamp(series[0][0] / 1000).strftime("%Y-%m-%d")
    except (requests.RequestException, ValueError, TypeError) as e:
        print(f"获取基金 {code} 成立日失败: {e}")
        return None


def fetch_fund_nav_history(code):
    """抓取天天基金「复权净值走势」，返回 {"dates": [...], "values": [...]}。

    用 Data_netWorthTrend 的每日净值回报率 equityReturn（含分红再投资）复利累乘
    得到复权净值序列，与全收益指数「分红再投资」口径一致，可同日直接对比；
    前端「今年以来逐日跟踪走势」折线图用它归一化到上年末后与指数叠加。
    注意：不能用 Data_ACWorthTrend 的累计净值——累计净值对分红只做绝对额加总、
    不做再投资复利，红利基金分红多时误差可达 1 个百分点。
    """
    url = f"https://fund.eastmoney.com/pingzhongdata/{code}.js"
    try:
        response = requests.get(url, headers=FUND_F10_HEADERS, timeout=25)
        response.encoding = "utf-8"
        match = re.search(r"Data_netWorthTrend\s*=\s*(\[.*?\]);", response.text, re.S)
        if not match:
            return None
        series = json.loads(match.group(1))
        if not series:
            return None
        dates, values = [], []
        cum = 1.0
        for row in series:
            try:
                ts = row.get("x")
                er = row.get("equityReturn") or 0
                cum *= (1 + float(er) / 100)
                dates.append(ts_to_date_cn(ts / 1000))
                values.append(round(cum, 6))
            except (TypeError, ValueError, OSError):
                continue
        if len(dates) < 2:
            return None
        return {"dates": dates, "values": values}
    except (requests.RequestException, ValueError, TypeError) as e:
        print(f"抓取基金 {code} 复权净值序列失败: {e}")
        return None


def _aligned_ytd(data_obj, nav_history):
    """基金与全收益指数「今年来」按同一截止日对齐计算。

    基金取复权净值（Data_netWorthTrend 的 equityReturn 累乘，含分红再投资），
    指数取全收益点位；截止日取 min(基金最新净值日, 指数最新交易日)，基准为
    上一自然年最后一个交易日（若当日无数据则取其前最后一个交易日）。
    返回 {"fund": .., "index": .., "end_date": ..} 或 None。

    这样做的原因：天天基金「阶段涨幅-今年来」按基金最新已披露净值日计算，
    而基金净值披露常比指数点位晚一个交易日（尤其晚间 21 点前后运行 Action 时），
    若直接拿它去减指数当日「今年来」，会凭空多出约 0.5~2pp 的假跟踪差。
    """
    if not nav_history:
        return None
    idx_dates = data_obj.get("dates") or []
    idx_vals = data_obj.get("values") or []
    nv_dates = nav_history.get("dates") or []
    nv_vals = nav_history.get("values") or []
    if len(idx_dates) < 2 or len(nv_dates) < 2:
        return None

    def at_or_before(dates, vals, target):
        i = bisect_left(dates, target)
        if i < len(dates) and dates[i] == target:
            return vals[i]
        return vals[i - 1] if i > 0 else None

    end_date = min(idx_dates[-1], nv_dates[-1])
    ref_date = f"{int(end_date[:4]) - 1}-12-31"
    idx_end = at_or_before(idx_dates, idx_vals, end_date)
    idx_ref = at_or_before(idx_dates, idx_vals, ref_date)
    nv_end = at_or_before(nv_dates, nv_vals, end_date)
    nv_ref = at_or_before(nv_dates, nv_vals, ref_date)
    if not (idx_end and idx_ref and nv_end and nv_ref):
        return None
    fund = round((nv_end / nv_ref - 1) * 100, 2)
    index = round((idx_end / idx_ref - 1) * 100, 2)
    return {"fund": fund, "index": index, "end_date": end_date}


def build_tracking_block(data_obj, etf_meta):
    """组装「ETF 收益 vs 全收益指数收益」的阶段与年度对比数据。

    差值 = 基金收益 - 指数收益，通常为小幅负值，主要来自管理费、托管费与跟踪误差。
    基金成立日永不改变、年度涨幅一年才变一次，都做缓存以省请求；
    阶段涨幅是滚动区间、每日随净值变化，保持每次抓取。
    """
    code = etf_meta["code"]
    prev = data_obj.get("tracking") or {}
    # 缓存只在「同一只基金」之间有效：换 ETF（如 A500 由 563510 换成 560570）时，
    # 旧基金的成立日会被当成新基金的，进而把「今年来」可比性、阶段涨幅剔除判断
    # 全部算错（560570 成立于 2025-09-10，沿用 563510 的 2025-11-17 就会误判）。
    if str(prev.get("fund_code") or "") != str(code):
        prev = {}
    index_returns = compute_index_returns(data_obj)
    fund_periods = fetch_fund_period_returns(code)
    # 复权净值序列提前取好：既用于「今年来」同日对齐计算，也用于「成立以来」回退与前端逐日走势图
    nav_history = fetch_fund_nav_history(code)

    # 成立日永不变：已有则直接复用，省 1 次请求
    inception = prev.get("inception") or fetch_fund_inception(code)

    # 年度涨幅一年才变一次：同一年内复用上次结果（缓存键 = 刷新年份）
    cur_year = now_cn().year
    if prev.get("years_year") == cur_year and prev.get("years"):
        fund_years = {str(item["year"]): item["fund"] for item in prev["years"]
                      if item.get("fund") is not None}
    else:
        fund_years = fetch_fund_year_returns(code)

    # 基金真实存续年数：用于剔除天天基金给出的、超出其历史的阶段涨幅
    last_date_str = data_obj.get("dates")[-1] if data_obj.get("dates") else None
    fund_age_years = None
    if inception and last_date_str:
        fund_age_years = (datetime.strptime(last_date_str, "%Y-%m-%d")
                          - datetime.strptime(inception, "%Y-%m-%d")).days / 365.25

    # 「今年来」的参考起点是上一年最后一个交易日：基金若在该起点之后才成立，
    # 天天基金的「今年来」字段会回退成成立以来或占位值，与指数 YTD 不可比
    # （例如当年新成立的 ETF 会返回成立以来的假值，产生数十个百分点的假跟踪差）。
    ytd_ok = True
    if inception and last_date_str:
        ytd_ref = f"{int(last_date_str[:4]) - 1}-12-31"
        ytd_ok = inception <= ytd_ref

    # 「今年来」优先用同日对齐口径（基金复权净值 vs 全收益指数同截止日），
    # 对齐失败再回退到天天基金阶段涨幅 vs 指数当日口径。
    aligned_ytd = _aligned_ytd(data_obj, nav_history) if ytd_ok else None

    periods = []
    for label, need_years in TRACKING_PERIODS:
        if label == "今年来" and not ytd_ok:
            continue  # 基金在当年才成立，「今年来」不可比
        if fund_age_years is not None and need_years and fund_age_years < need_years:
            continue  # 存续不足，该阶段不可比
        if label == "今年来" and aligned_ytd:
            periods.append({
                "period": label,
                "fund": aligned_ytd["fund"],
                "index": aligned_ytd["index"],
                "diff": round(aligned_ytd["fund"] - aligned_ytd["index"], 2),
            })
            continue
        fund_value = fund_periods.get(label)
        index_value = index_returns["periods"].get(label)
        if fund_value is None or index_value is None:
            continue
        periods.append({
            "period": label,
            "fund": fund_value,
            "index": index_value,
            "diff": round(fund_value - index_value, 2),
        })

    # 年度对比只保留基金有完整披露的年份，避免出现整列无数据的空行
    years = []
    for item in index_returns["years"]:
        fund_value = fund_years.get(str(item["year"]))
        if fund_value is None:
            continue
        index_value = item["value"]
        years.append({
            "year": item["year"],
            "fund": fund_value,
            "index": index_value,
            "diff": round(fund_value - index_value, 2),
        })

    # 当年新成立的基金既没有完整年度，也没有可比的「今年来」，
    # 此时用「成立以来」补一条对比：基金取复权净值首末值，指数取成立日（或之后首个交易日）至最新。
    if not periods and not years and inception and nav_history:
        nv_dates = nav_history.get("dates") or []
        nv_vals = nav_history.get("values") or []
        d_hist = data_obj.get("dates") or []
        v_hist = data_obj.get("values") or []
        if len(nv_dates) >= 2 and d_hist and len(d_hist) == len(v_hist):
            start_date = nv_dates[0]
            idx_start = None
            for dt, val in zip(d_hist, v_hist):
                if dt >= start_date and val:
                    idx_start = val
                    break
            if idx_start and v_hist[-1]:
                fund_ret = (nv_vals[-1] / nv_vals[0] - 1) * 100
                idx_ret = (v_hist[-1] / idx_start - 1) * 100
                periods.append({
                    "period": "成立以来",
                    "fund": round(fund_ret, 2),
                    "index": round(idx_ret, 2),
                    "diff": round(fund_ret - idx_ret, 2),
                })

    if not periods and not years:
        return {}

    skipped = [lbl for lbl, need in TRACKING_PERIODS
               if need and fund_age_years is not None and fund_age_years < need]

    return {
        "fund_code": code,
        "fund_name": etf_meta.get("name", ""),
        "inception": inception,
        "source": "天天基金",
        "source_url": f"http://fundf10.eastmoney.com/jdzf_{code}.html",
        "periods": periods,
        "years": years,
        "nav": nav_history,
        "years_year": cur_year,
        "skipped_periods": skipped,
        "updated_at": now_cn().strftime("%Y-%m-%d %H:%M:%S"),
    }


# 天天基金收益口径：阶段涨幅 + 年度涨幅（均为含分红再投资的复权收益，可与全收益指数直接比较）
FUND_F10_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://fundf10.eastmoney.com/",
}
# 与天天基金“阶段涨幅”对齐的对比口径；数值为该阶段所需的存续年数
TRACKING_PERIODS = [("今年来", 0)]


def fetch_csi_index_perf(code, start_date, end_date):
    """中证官网指数日频点位（免费，价格/全收益指数通用），返回 {YYYY-MM-DD: close}。

    接口对单次区间长度与请求频率敏感：区间过长或请求过快会返回空 data（实测约 1 年
    一块、块间留 2~3s 最稳），长区间请用 fetch_csi_index_perf_full 分块。
    """
    url = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
    params = {
        "indexCode": code,
        "startDate": start_date.replace("-", ""),
        "endDate": end_date.replace("-", ""),
    }
    r = _request_with_retry(url, params=params, timeout=60, headers=CSI_HEADERS)
    doc = r.json()
    out = {}
    for row in (doc.get("data") or []):
        d = str(row.get("tradeDate", ""))
        if len(d) == 8:
            d = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
        v = row.get("close")
        if d and v is not None:
            try:
                out[d] = float(v)
            except (TypeError, ValueError):
                pass
    return out


def fetch_csi_index_perf_full(code, first_date, last_date):
    """中证官网价格指数全历史：按自然年分块，逐块限速 + 重试，返回 {date: close}。"""
    result = {}
    y0, y1 = int(first_date[:4]), int(last_date[:4])
    for y in range(y0, y1 + 1):
        start = max(f"{y}-01-01", first_date)
        end = min(f"{y}-12-31", last_date)
        if start > end:
            continue
        part = {}
        for attempt in range(5):
            try:
                part = fetch_csi_index_perf(code, start, end)
            except Exception as e:
                part = {}
                print(f"    中证官网 {code} {y} 年第 {attempt + 1} 次失败: {e}")
            if part:
                break
            time.sleep(5 * (attempt + 1))
        result.update(part)
        if part:
            print(f"    中证官网 {code} {y} 年取到 {len(part)} 个交易日")
        else:
            print(f"    ⚠️ 中证官网 {code} {y} 年无数据")
        time.sleep(2)
    return result


def fetch_price_index_history(name, since_date):
    """取某指数「价格口径」的日频点位，优先 Wind、取不到再回退免费源。

    数据源策略见 PRICE_INDEX_CONFIG：
      WIND      —— 先 Wind，取不到回退免费源（中证/国证官网）；
      WIND_ONLY —— 只 Wind（标普，官网有反爬、无免费源）；
      FREE      —— 只免费源（智选高股息，Wind 无价格指数 K 线）。

    返回 {YYYY-MM-DD: close}。since_date 为本地已有价格序列的末点；首跑（无价格
    序列）传 None，会触发全历史回填。增量模式从 since_date 回退 10 天取，便于
    覆盖 Wind/官网偶发的次日修正。
    """
    code, source = PRICE_INDEX_CONFIG[name]
    begin = ((datetime.strptime(since_date, "%Y-%m-%d") - timedelta(days=10))
             .strftime("%Y-%m-%d") if since_date else None)
    end = now_cn().strftime("%Y-%m-%d")
    result = {}

    if source in ("WIND", "WIND_ONLY"):
        # Wind 优先：与全收益点位同源、同时点（收盘当晚即有），比中证官网 T+1 更及时。
        if wind_configured():
            try:
                # 标普价格指数 Wind 历史起点约 2016-09；其余从 2014-12-20 起，
                # 覆盖全收益点位（2015-01-01 起）的整个区间。
                wind_start = begin or ("2016-09-01" if source == "WIND_ONLY" else "2014-12-20")
                result = wind_index_kline(PRICE_INDEX_WIND_CODES[name], wind_start, end)
            except Exception as e:
                result = {}
                print(f"    {name}：Wind 价格指数取数失败，回退免费源: {e}")
            if result:
                return result
        if source == "WIND_ONLY":
            return {}
        print(f"    {name}：Wind 价格指数无数据，回退免费源")

    # 免费源兜底：中证官网。
    if begin is None:
        result = fetch_csi_index_perf_full(code, "2014-12-20", end)
    else:
        result = fetch_csi_index_perf(code, begin, end)
    return result


def fetch_us_history(code, last_saved_date=None):
    """抓取美股指数（如纳斯达克100）的最近交易日收盘点位。

    数据源：腾讯行情日 K 接口（proxy.finance.qq.com 的 newfqkline 接口）。
    日 K 返回 [[date, open, close, high, low, volume, ...], ...]，收盘价在 index 2。
    拉取最近 60 个交易日，既能补齐节假日/漏跑，又不会用远端数据覆盖网页历史序列。
    """
    try:
        param = f"{code},day,,,60,qfq"
        r = _request_with_retry(US_KLINE_URL, params={"param": param},
                                headers=US_KLINE_HEADERS, timeout=20)
        payload = r.json()
        data = payload.get("data")
        if not isinstance(data, dict):
            return {}
        rows = (data.get(code) or {}).get("day") or []
        result = {}
        for row in rows:
            if len(row) >= 3 and row[0] and row[2] is not None:
                result[str(row[0])] = float(row[2])
        # 丢弃当日尚未收盘定稿的 K 线：美股常规收盘 16:00 ET（夏令时=北京时间次日
        # 04:00、冬令时=次日 05:00），统一以次日 05:30 为安全阈值——早于该时刻的
        # 当日 K 线仍是盘中价，不能当作收盘价写进网页。
        if result:
            last_date = max(result)
            try:
                d = datetime.strptime(last_date, "%Y-%m-%d").date()
                final_at = datetime(d.year, d.month, d.day, 5, 30, 0, tzinfo=CN_TZ) + timedelta(days=1)
                if now_cn() < final_at:
                    result.pop(last_date, None)
                    print(f"美股指数 {code}：{last_date} 当日 K 线尚未收盘定稿，暂不写入。")
            except (TypeError, ValueError):
                pass
        if result:
            latest = max(result)
            print(f"美股指数 {code}：获取 {len(result)} 条数据，最新 {latest} / {result[latest]:.2f}")
        return result
    except Exception as e:
        print(f"抓取美股指数 {code} 历史行情失败: {e}")
    return {}

# 标普系指数（SP 源）：只认 Wind 官方日频。早先版本在 Wind 不可用时用跟踪 ETF
# 累计净值推算点位、再靠 ypingcn 的周频官方点位校正漂移；累计净值未按再投资复利
# 计息，误差会随交易日累积，已按要求移除：Wind 取不到就保留上一交易日收盘，等下次运行补齐。
# 跟踪 ETF 仍用于「成份股画像」的权重回退（中报/年报全持仓），与点位无关。


def fetch_sp_weights(fund_code):
    """从天天基金 jjcc 接口解析跟踪 ETF（fund_code）最新一期「全持仓」明细。

    **仅在 Wind 取不到标普指数权重时作回退**（Wind 正常时这条路径不会执行）：
    标普道琼斯不公开权重文件，跟踪 ETF 的中报/年报全持仓是唯一免费近似，
    但它滞后一个报告期，且披露的是「占基金净值比」而非指数权重。

    季报只披露前十大，中报/年报为全持仓（约等于指数成分股数），
    取股票数最多的报告期。返回 ([(symbol, 名称, 权重%, None)], 权重日期)。
    """
    url = (
        "https://fundf10.eastmoney.com/FundArchivesDatas.aspx"
        f"?type=jjcc&code={fund_code}&topline=100"
    )
    r = _request_with_retry(url, timeout=20, headers={
        "User-Agent": TENCENT_HEADERS["User-Agent"],
        "Referer": f"https://fundf10.eastmoney.com/ccmx_{fund_code}.html",
    })
    r.encoding = "utf-8"
    match = re.search(r'content:"(.*?)"\s*,\s*arryear:', r.text, re.DOTALL)
    if not match:
        raise ValueError(f"{fund_code} 持仓接口解析失败（apidata.content 缺失）")
    content = match.group(1).replace('\\"', '"')

    best = None  # (权重日期, rows, 行数)
    for block in re.split(r"<div class='boxitem", content)[1:]:
        dm = re.search(r"截止至：<font class='px12'>(\d{4}-\d{2}-\d{2})</font>", block)
        if not dm:
            continue
        rows_b = []
        for tr in re.finditer(r"<tr>(.*?)</tr>", block, re.S):
            cell = tr.group(1)
            cm = re.search(r"unify/r/([01])\.(\d{6})", cell)
            nm = re.search(r"<td class='tol'><a[^>]*>([^<]+)</a>", cell)
            wm = re.search(r"<td class='tor'>([\d.]+)%</td>", cell)
            if not (cm and nm and wm):
                continue
            weight = float(wm.group(1))
            # 剔除零权重持仓：ETF 中报/年报会残留调样过渡期已基本清仓的
            # 尾仓（实测 22 只合计权重 0.00%），不属于指数成分股，
            # 计入会污染成分股计数与整体法 PE/PB
            if weight <= 0:
                continue
            exchange = {"1": "sh", "0": "sz"}.get(cm.group(1), "bj")
            rows_b.append((exchange + cm.group(2), nm.group(1), weight, None))
        if rows_b and (best is None or len(rows_b) > best[2]):
            best = (dm.group(1), rows_b, len(rows_b))
    if not best or best[2] < 30:
        raise ValueError(f"未找到 {fund_code} 全持仓报告期（中报/年报尚未披露）")
    print(f"标普指数画像：使用 {fund_code} 全持仓 {best[2]} 只（权重日 {best[0]}，滞后一个报告期）。")
    return best[1], best[0]


def fetch_wind_history(code, last_saved_date):
    """获取微盘股指数（868008.WI）的最新收盘：只认 Wind 官方日频。

    从本地末点回退 5 天起取数，返回的点会就地覆盖已有值（Wind 的收盘偶有次日修正，
    这段重叠窗口用来纠偏）。Wind 通道不可用（未配置 Key、鉴权失败、额度不足、网络
    异常）时**不再用同花顺 / 东财板块指数倒推**，直接返回空：调用方保留上一交易日
    收盘并打印警告，下次运行自动补齐。
    """
    try:
        if wind_configured() and last_saved_date:
            begin = (datetime.strptime(last_saved_date, "%Y-%m-%d")
                     - timedelta(days=5)).strftime("%Y-%m-%d")
            data = wind_index_kline(code, begin, now_cn().strftime("%Y-%m-%d"))
            fresh = {d: round(v, 2) for d, v in data.items() if d >= last_saved_date}
            if fresh:
                latest = max(fresh)
                print(f"微盘股指数{code}：Wind 官方日频取到 {len(fresh)} 个交易日，最新 {latest} / {fresh[latest]:.2f}")
                return fresh
            print(f"微盘股指数{code}：Wind 官方接口无 {last_saved_date} 之后的新数据。")
    except Exception as e:
        print(f"⚠️ 微盘股指数{code} Wind 官方接口失败，保留本地数据: {e}")
    return {}


def wind_latest_pb_date(windcode="868008.WI", since_date=None):
    """探测 Wind 上该指数最新、且已定稿的 PB 交易日（不早于 since_date）。

    万得微盘股指数 868008 在 Wind 上有「点位滞后、估值当日」的不同步：
    get_index_kline 的点位往往要 T+1 才补上前一交易日，而 get_index_fundamentals
    的逐日 PB 当日收盘就有。拥挤度 / 估值水位用的是 PB 而不是点位，这里单独
    探测 PB 的最新交易日，让估值不被点位滞后拖累、比值图追到最新那天。

    注意：A 股 15:00 收盘，15:00 之前 Wind 会把「今天」也列进逐日序列、但值
    是上一交易日收盘值的占位（实测 11-23 早盘查序列，11-23 被填成 11-20 的
    1.6726）。因此 15:00 前探测到「今天」必须回退到上一个真实交易日，否则会
    把昨天的 PB 误写成今天。
    探测失败或没有更新的日期时，原样返回 since_date（调用方退回点位末日）。
    """
    if not wind_configured():
        return since_date
    try:
        begin = ((datetime.strptime(since_date, "%Y-%m-%d") - timedelta(days=3))
                 .strftime("%Y-%m-%d") if since_date else None)
        now = now_cn()
        end = now.strftime("%Y-%m-%d")
        series = wind_index_pb_series(windcode, begin or end, end)
        if series:
            dates = sorted(series)
            latest = dates[-1]
            # 今天尚未收盘（15:00 前）：Wind 返回的「今天」是上一交易日收盘值的
            # 占位，不能当作已定稿的最新日，回退到上一个真实交易日。
            if latest == end and now.hour < 15:
                if len(dates) >= 2:
                    latest = dates[-2]
                else:
                    return since_date
            if not since_date or latest > since_date:
                return latest
    except Exception as e:
        print(f"微盘估值：探测最新 PB 交易日失败，沿用 {since_date}: {e}")
    return since_date




# ===== 微盘股每日估值自算（PB / 市值中位数） =====
# 万得 868008 的官方 PB、市值中位数只更新到 2026-11-05；此后每个交易日由脚本自算。
# 数据源用腾讯行情全市场快照（一次 60 只批量），不依赖任何成分股名单：
# 直接按总市值升序取前 400 只（剔除 ST/PT/退市/停牌），与万得「市值最小的 400 只」选样一致。
# 注意：行情地址模板统一用文件顶部的 TENCENT_QUOTE_URL（含 {symbols} 占位符），
# 这里不要再重新赋值，否则覆盖模板会让 fetch_stock_quotes 拼出空查询串。
# 自算整体法 PB（Σ总市值 / Σ净资产）与万得加权 PB 的口径校准系数：
# 2026-11-05 实测 Wind 2.0287 / 自算 1.9748 = 1.0273。仅用于消除口径系统差，避免曲线跳变。
MICRO_PB_CALIB = 1.0273
MICRO_TOP_N = 400
# 官方数据（Wind 868008）最后覆盖日；该日及之前一律用官方值，自算从次一交易日起生效。
MICRO_OFFICIAL_END = "2026-11-05"


def _tencent_batch(batch):
    """取一批股票（最多 60 只）的 名称/总市值/市净率/现价/成交量。"""
    try:
        resp = _request_with_retry(TENCENT_QUOTE_URL.format(symbols=",".join(batch)),
                                   headers=TENCENT_HEADERS, timeout=15)
        resp.encoding = "gbk"
        out = []
        for line in resp.text.split(";"):
            if "=" not in line:
                continue
            f = line.split("=", 1)[1].strip().strip('"').split("~")
            if len(f) < 48:
                continue
            name = f[1]
            try:
                price = float(f[3] or 0)
                vol = float(f[6] or 0)
                mc = float(f[45])   # 总市值（亿元）
                pb = float(f[46])   # 市净率
            except (TypeError, ValueError):
                continue
            upper = name.upper()
            if mc <= 0 or pb <= 0 or price <= 0 or vol <= 0:
                continue
            if "ST" in upper or "PT" in upper or "退" in name or "N" in upper or "C" in upper or "U" in upper:
                continue
            out.append((name, mc, pb))
        return out
    except Exception:
        return []


def _micro_top400_eastmoney(trade_date):
    """东财历史估值快照 -> 微盘口径成分股 [(code, 总市值元)]（按总市值升序取前 400 只）。

    口径与 allData 里 2016 年以来的回填序列一致：沪深 A 股（60/68/00/30 开头），
    剔除 ST/PT/退市与名称带 N/C/U 的新股。失败返回 None。
    """
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
        "Referer": "https://data.eastmoney.com/",
    }
    params = {
        "reportName": "RPT_VALUEANALYSIS_DET",
        "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,TOTAL_MARKET_CAP,PB_MRQ,TRADE_DATE",
        "filter": f"(TRADE_DATE='{trade_date}')",
        "sortColumns": "TOTAL_MARKET_CAP", "sortTypes": "1",
        "pageNumber": 1, "pageSize": 1000,
    }
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=20)
        res = (resp.json() or {}).get("result")
        rows = (res or {}).get("data") or []
        if not rows:
            return None
        row_date = str(rows[0].get("TRADE_DATE") or "")[:10]
        if row_date != trade_date:
            return None
        vals = []
        for x in rows:
            code = str(x.get("SECURITY_CODE") or "")
            if not code.startswith(("60", "68", "00", "30")):
                continue
            mc = x.get("TOTAL_MARKET_CAP") or 0
            pb = x.get("PB_MRQ") or 0
            if mc <= 0:
                continue
            nm = x.get("SECURITY_NAME_ABBR") or ""
            up = nm.upper()
            if "ST" in up or "PT" in up or "退" in nm or "N" in up or "C" in up or "U" in up:
                continue
            vals.append((code, mc, pb))
        if len(vals) < MICRO_TOP_N:
            return None
        return vals[:MICRO_TOP_N]
    except Exception as e:
        print(f"微盘估值：东财成分股快照取数失败 {trade_date}: {e}")
        return None


def fetch_micro_avg_mcap_eastmoney(trade_date):
    """东财历史估值快照 -> 微盘口径「平均市值」（全市场总市值最小 400 只的算术平均，亿元）。"""
    top = _micro_top400_eastmoney(trade_date)
    if not top:
        return None
    return round(float(sum(t[1] for t in top)) / len(top) / 1e8, 2)


def fetch_micro_selfcalc_eastmoney(trade_date):
    """东财历史快照 -> 微盘口径整体法 PB 与平均市值（逐日自算，无插值）。

    PB = Σ总市值 / Σ(总市值/市净率)（整体法） × 校准系数，与 2026-11 以后每日
    更新、以及 2018 年以来回填的 pb_daily 完全同一口径。
    返回 {"pb": float, "mcap_avg": float}，取不到返回 None。
    """
    top = _micro_top400_eastmoney(trade_date)
    if not top:
        return None
    valid = [(mc, pb) for _, mc, pb in top if pb and pb > 0]
    if len(valid) < 50:
        return None
    pbv = sum(mc for mc, _ in valid) / sum(mc / pb for mc, pb in valid) * MICRO_PB_CALIB
    avg = sum(t[1] for t in top) / len(top) / 1e8
    return {"pb": round(pbv, 4), "mcap_avg": round(avg, 2)}


def fetch_micro_exec_increase(trade_date):
    """东财高管持股变动 -> 当日微盘成分股中高管增持的股票家数（见底信号）。

    增持定义：CHANGE_SHARES > 0（董事/监事/高管及亲属通过二级市场增持），
    同一只股票当日多人/多笔增持只计 1 家。
    返回 {"count": 家数, "count_self": 本人增持家数, "amount": 增持金额(亿元)}；失败返回 None。
    """
    top = _micro_top400_eastmoney(trade_date)
    if not top:
        return None
    codes = {c for c, _, _ in top}
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
        "Referer": "https://data.eastmoney.com/",
    }
    params = {
        "reportName": "RPT_EXECUTIVE_HOLD_DETAILS",
        "columns": "SECURITY_CODE,CHANGE_DATE,CHANGE_SHARES,CHANGE_AMOUNT,PERSON_DSE_RELATION",
        "filter": f"(CHANGE_DATE='{trade_date}')(CHANGE_SHARES>0)",
        "sortColumns": "CHANGE_DATE", "sortTypes": "-1",
        "pageNumber": 1, "pageSize": 500,
    }
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=20)
        res = (resp.json() or {}).get("result")
        rows = (res or {}).get("data") or []
        hits = {}
        for x in rows:
            code = str(x.get("SECURITY_CODE") or "")
            if code not in codes:
                continue
            rel = x.get("PERSON_DSE_RELATION") or ""
            amt = float(x.get("CHANGE_AMOUNT") or 0)
            h = hits.setdefault(code, {"self": False, "amount": 0.0})
            if "本人" in rel:
                h["self"] = True
            h["amount"] += amt
        return {
            "count": len(hits),
            "count_self": sum(1 for h in hits.values() if h["self"]),
            "amount": round(sum(h["amount"] for h in hits.values()) / 1e8, 2),
        }
    except Exception as e:
        print(f"微盘高管增持：取数失败 {trade_date}: {e}")
        return None


def update_micro_exec_inc(data_obj, trade_date, max_catchup=15):
    """把当日（及漏跑的最近交易日）微盘成分股高管增持家数写入 exec_inc_daily。"""
    ed = data_obj.get("exec_inc_daily")
    if ed is None:
        ed = data_obj["exec_inc_daily"] = {"dates": [], "count": [], "count_self": [], "amount": []}
    for k in ("dates", "count", "count_self", "amount"):
        ed.setdefault(k, [])
    last = ed["dates"][-1] if ed["dates"] else ""
    # 用指数交易日历补齐漏跑的交易日（手动触发 Action 常见间隔几天）
    cand = [d for d in (data_obj.get("dates") or []) if d > last and d <= trade_date]
    if trade_date not in cand:
        cand.append(trade_date)
    cand = sorted(set(cand))[-max_catchup:]
    changed = False
    for d in cand:
        r = fetch_micro_exec_increase(d)
        if r is None:
            print(f"微盘高管增持：{d} 取数失败，跳过")
            continue
        if ed["dates"] and d == ed["dates"][-1]:
            # 同日重跑：覆盖（数据可能从 0 家补成最终值）
            if (ed["count"][-1] != r["count"] or ed["count_self"][-1] != r["count_self"]
                    or abs(ed["amount"][-1] - r["amount"]) > 0.005):
                ed["count"][-1] = r["count"]
                ed["count_self"][-1] = r["count_self"]
                ed["amount"][-1] = r["amount"]
                changed = True
                print(f"微盘高管增持 {d}：{r['count']} 家（本人 {r['count_self']} 家，{r['amount']} 亿元，更新）")
            continue
        if not ed["dates"] or d > ed["dates"][-1]:
            ed["dates"].append(d)
            ed["count"].append(r["count"])
            ed["count_self"].append(r["count_self"])
            ed["amount"].append(r["amount"])
            changed = True
            print(f"微盘高管增持 {d}：{r['count']} 家（本人 {r['count_self']} 家，{r['amount']} 亿元）")
    return changed


def fetch_micro_valuation_snapshot():
    """全市场快照 -> 万得微盘股口径的 (PB, 市值中位数, 平均市值)。

    PB 用法：Σ总市值 / Σ(总市值/市净率)，即整体法；再乘校准系数对齐万得加权 PB。
    返回 {"pb": float, "mcap": float, "mcap_avg": float, "n": int}，抓取不足时返回 None。
    """
    codes = []
    for lo, hi in ((600000, 604000), (605000, 606000), (688000, 689000)):
        codes += [f"sh{i}" for i in range(lo, hi)]
    codes += [f"sz{i:06d}" for i in range(1, 4000)]
    codes += [f"sz{i}" for i in range(300000, 303000)]
    batches = [codes[i:i + 60] for i in range(0, len(codes), 60)]

    rows = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for part in pool.map(_tencent_batch, batches):
            rows.extend(part)
    if len(rows) < 3000:
        print(f"微盘估值自算：仅取到 {len(rows)} 只，疑似行情源异常，跳过本次更新。")
        return None

    rows.sort(key=lambda x: x[1])
    top = rows[:MICRO_TOP_N]
    mcap_med = float(np.median([r[1] for r in top]))
    mcap_avg = float(np.mean([r[1] for r in top]))
    pb_agg = sum(r[1] for r in top) / sum(r[1] / r[2] for r in top)
    print(f"微盘估值自算：{len(rows)} 只中取最小 {len(top)} 只，"
          f"整体PB {pb_agg:.4f}（校准后 {pb_agg * MICRO_PB_CALIB:.4f}），"
          f"市值中位 {mcap_med:.2f} 亿元，均值 {mcap_avg:.2f} 亿元")
    return {"pb": round(pb_agg * MICRO_PB_CALIB, 4), "mcap": round(mcap_med, 2),
            "mcap_avg": round(mcap_avg, 2), "n": len(top)}


def _backfill_micro_days(data_obj, trade_date, max_days=15):
    """补齐 pb_daily / mcap_avg_daily 里漏跑的交易日（点位日历已有、估值缺失）。

    手动触发 Action 或数据源停更几天后，只写最新一天会在曲线上留下空档；
    这里按指数交易日历把中间日期逐日用东财历史快照自算补齐（最多 max_days 天）。
    """
    cal = data_obj.get("dates") or []
    pbd = data_obj.get("pb_daily")
    if not cal or not pbd or not pbd.get("dates"):
        return False
    last = pbd["dates"][-1]
    have = set(pbd["dates"])
    miss = [d for d in cal if last < d < trade_date and d not in have][-max_days:]
    if not miss:
        return False
    val_idx = {d: i for i, d in enumerate(cal)}
    rows = []
    for d in miss:
        em = fetch_micro_selfcalc_eastmoney(d)
        if not em:
            print(f"微盘估值补数：{d} 东财快照缺失，跳过")
            continue
        rows.append((d, em))
    if not rows:
        return False
    ma = data_obj.get("mcap_avg_daily")
    if ma is None:
        ma = data_obj["mcap_avg_daily"] = {"dates": [], "value": [], "point": []}
    have_ma = set(ma["dates"])
    for d, em in rows:
        idx = val_idx.get(d)
        pt = data_obj["values"][idx] if idx is not None else None
        pbd["dates"].append(d)
        pbd["pb"].append(em["pb"])
        pbd["point"].append(pt)
        if d not in have_ma:
            ma["dates"].append(d)
            ma["value"].append(em["mcap_avg"])
            ma["point"].append(pt)
            have_ma.add(d)
    for _s, _cols in ((pbd, ("dates", "pb", "point")), (ma, ("dates", "value", "point"))):
        order = sorted(range(len(_s["dates"])), key=lambda i: _s["dates"][i])
        for c in _cols:
            _s[c] = [_s[c][i] for i in order]
    print(f"微盘估值补数：补齐 {len(rows)} 个漏跑交易日（{rows[0][0]} ~ {rows[-1][0]}）")
    return True


def _apply_micro_daily(data_obj, trade_date):
    """写入当日 PB / 市值中位数到 pb_daily、mcap_daily（同日覆盖），并同步估值表。

    首选 Wind 官方加权 PB 与成份股总市值中位数；
    Wind 不可用时回退：官方区间内跳过，之后用全市场市值最小 400 只自算。

    PB 与市值中位数**解耦**：2026-11-13 实测 Wind 的 `get_index_fundamentals`
    对指定日期只回「市净率 / 市盈率」，不再返回「成份股总市值中位数」。
    原先两者必须同时具备才写库，结果 PB 永久停在上一交易日（点位照常更新）。
    现在 PB 拿到就写，市值缺失时沿用上一次的值。
    """
    snap = None
    source = ""
    wv = None
    # 官方 PB / 市值中位数只覆盖到 MICRO_OFFICIAL_END；此后 Wind 的自然语言取数
    # 接口对 868008 返回的 PB 口径已与万得终端加权 PB 不一致（2026-11-16 起持续
    # 偏低、且与中证2000 返回值重合），因此官方区间之外不再调用 Wind，直接自算。
    if wind_configured() and trade_date <= MICRO_OFFICIAL_END:
        try:
            wv = wind_index_valuation("868008.WI", trade_date)
            if wv and wv.get("pb"):
                # 接口未按指定日期返回（拿到的是上一交易日）时不予采信，避免把旧值当当日值
                if wv.get("date") and wv["date"] != trade_date:
                    print(f"微盘估值：Wind 返回日期 {wv['date']} 与目标 {trade_date} 不符，本次不采用。")
                else:
                    mcap = wv.get("mcap")
                    pb = wv["pb"]
                    source = "Wind 官方（868008.WI 加权PB）"
                    if mcap is None:
                        # Wind 自 2026-11-13 起不再返回「成份股总市值中位数」。
                        # 不能一味沿用上一次的值——那会让市值中位数曲线永久假平。
                        prev = (data_obj.get("mcap_daily") or {}).get("value") or []
                        mcap = prev[-1] if prev else None
                        if mcap is None:
                            print(f"微盘估值：{trade_date} 无市值中位数可用，只写 PB。")
                        else:
                            print(f"微盘估值：{trade_date} 市值沿用上一次 {mcap} 亿元（PB 照常更新）。")
                    snap = {"pb": pb, "mcap": mcap, "pe": wv.get("pe")}
        except Exception as e:
            print(f"⚠️ 微盘估值：Wind 官方接口失败，改走自算: {e}")

    if snap is None:
        if trade_date <= MICRO_OFFICIAL_END:
            print(f"微盘估值：{trade_date} 仍在官方数据区间（≤{MICRO_OFFICIAL_END}），跳过。")
            return False
        # 优先用东财历史快照自算（整体法 PB 与平均市值同一口径，能按历史日期任意回补）；
        # 取不到时退回腾讯实时快照（只能用当日），避免行情源单点故障导致停更。
        em = fetch_micro_selfcalc_eastmoney(trade_date)
        if em:
            prev_mc = (data_obj.get("mcap_daily") or {}).get("value") or []
            snap = {"pb": em["pb"], "mcap": (prev_mc[-1] if prev_mc else None),
                    "mcap_avg": em["mcap_avg"]}
        else:
            snap = fetch_micro_valuation_snapshot()
            if snap:
                em_avg = fetch_micro_avg_mcap_eastmoney(trade_date)
                if em_avg is not None:
                    snap["mcap_avg"] = em_avg
        if not snap:
            return False
        source = "脚本自算·全市场市值最小400只"

    changed = False

    # 防御：剔除 pb_daily / mcap_daily 里晚于 trade_date 的脏点。
    # 点位（get_index_kline）T+1 滞后、而估值日可能因探测回退（如 15:00 前把
    # 「未收盘的今天」退回上一交易日），旧数据里可能残留未来日期的占位点；
    # 这里统一裁掉，保证序列最末日不越过本次估值目标日。
    for _skey in ("pb_daily", "mcap_daily", "mcap_avg_daily"):
        _s = data_obj.get(_skey)
        if not _s or not _s.get("dates"):
            continue
        _keep = [i for i, d in enumerate(_s["dates"]) if d <= trade_date]
        if len(_keep) != len(_s["dates"]):
            _n_drop = len(_s["dates"]) - len(_keep)
            _cols = ("dates", "pb", "point") if _skey == "pb_daily" else ("dates", "value", "point")
            for _c in _cols:
                if _c in _s:
                    _s[_c] = [_s[_c][i] for i in _keep]
            changed = True
            print(f"微盘估值：{_skey} 剔除 {_n_drop} 个晚于 {trade_date} 的脏点")

    # 当日指数点位（用于图右侧点位线）
    point = None
    if trade_date in data_obj.get("dates", []):
        point = data_obj["values"][data_obj["dates"].index(trade_date)]

    # 补齐上次更新到本次之间漏跑的交易日（避免只写最新一天、曲线中间留空档）
    if _backfill_micro_days(data_obj, trade_date):
        changed = True

    pbd = data_obj.get("pb_daily")
    # 用 Wind 的日频序列校正最近 12 天的历史值：单日快照查询会滞后一日，
    # 早期版本曾把「前一日 PB」写进当日（如 11-06 写成 11-05 的 2.0873），
    # 这里顺手改回序列值，不再需要手工修数据。
    series = (wv or {}).get("series") or {}
    if pbd is not None and series and pbd.get("dates"):
        # 1) 校正已有日期的滞后值
        for i, d in enumerate(pbd["dates"]):
            v = series.get(d)
            if v and i < len(pbd["pb"]) and abs(pbd["pb"][i] - v) > 0.0005:
                pbd["pb"][i] = v
                changed = True
        # 2) 补齐漏跑的交易日：序列有值、pb_daily 里没有、且不晚于 trade_date。
        #    手动触发的 Action 常常隔几天才跑一次（11-09/11-10/11-12 这种缺口），
        #    若只写「当前这一天」，中间的日子就永久缺失，图上也连不起来。
        have = set(pbd["dates"])
        extra = sorted((d, v) for d, v in series.items()
                       if d not in have and d <= trade_date and v)
        if extra:
            _dates_idx = {d: i for i, d in enumerate(data_obj.get("dates") or [])}
            for d, v in extra:
                pt = None
                if d in _dates_idx:
                    pt = data_obj["values"][_dates_idx[d]]
                pbd["dates"].append(d)
                pbd["pb"].append(v)
                pbd["point"].append(pt)
            order = sorted(range(len(pbd["dates"])), key=lambda i: pbd["dates"][i])
            pbd["dates"] = [pbd["dates"][i] for i in order]
            pbd["pb"] = [pbd["pb"][i] for i in order]
            pbd["point"] = [pbd["point"][i] for i in order]
            changed = True
            print(f"微盘估值：用逐日序列补齐 {len(extra)} 个漏跑交易日"
                  f"（{extra[0][0]} ~ {extra[-1][0]}）")
    if pbd is not None:
        if pbd["dates"] and pbd["dates"][-1] == trade_date:
            if abs(pbd["pb"][-1] - snap["pb"]) > 0.0005:
                pbd["pb"][-1] = snap["pb"]
                pbd["point"][-1] = point
                changed = True
        elif not pbd["dates"] or trade_date > pbd["dates"][-1]:
            pbd["dates"].append(trade_date)
            pbd["pb"].append(snap["pb"])
            pbd["point"].append(point)
            changed = True

    md = data_obj.get("mcap_daily")
    if md is None:
        md = data_obj["mcap_daily"] = {"dates": [], "value": [], "point": []}
    # 市值缺失（Wind 不再返回）时不写空值，保留已有序列的最后一天
    if snap["mcap"] is not None:
        if md["dates"] and md["dates"][-1] == trade_date:
            if abs(md["value"][-1] - snap["mcap"]) > 0.005:
                md["value"][-1] = snap["mcap"]
                md["point"][-1] = point
                changed = True
        elif not md["dates"] or trade_date > md["dates"][-1]:
            md["dates"].append(trade_date)
            md["value"].append(snap["mcap"])
            md["point"].append(point)
            changed = True

    # 平均市值（全市场市值最小 400 只的算术平均）——全区间自算：2016-12 起的历史已在
    # HTML 中预置（2018-01 起日频、此前周频），此后每个交易日在此追加。
    # 当日优先取东财历史快照口径（见 fetch_micro_avg_mcap_eastmoney），取不到退回腾讯快照。
    ma = data_obj.get("mcap_avg_daily")
    if ma is None:
        ma = data_obj["mcap_avg_daily"] = {"dates": [], "value": [], "point": []}
    if snap.get("mcap_avg") is not None:
        if ma["dates"] and ma["dates"][-1] == trade_date:
            if abs(ma["value"][-1] - snap["mcap_avg"]) > 0.005:
                ma["value"][-1] = snap["mcap_avg"]
                ma["point"][-1] = point
                changed = True
        elif not ma["dates"] or trade_date > ma["dates"][-1]:
            ma["dates"].append(trade_date)
            ma["value"].append(snap["mcap_avg"])
            ma["point"].append(point)
            changed = True

    val = data_obj.setdefault("valuation", {})
    # 分位样本一律取「近 10 年」。pb_daily 已覆盖 2016-11 起的日频，直接用；
    # 若历史尚未补齐（点数过少），回退到「周频历史 + 近年日频」拼接，避免口径缩水。
    daily_pb = list(pbd.get("pb") or []) if pbd else []
    if len(daily_pb) >= 1500:
        base = daily_pb
    else:
        base = [p for d, p in zip((data_obj.get("pb_weekly") or {}).get("dates", []),
                                  (data_obj.get("pb_weekly") or {}).get("pb", []))
                if d <= "2024-12-31"]
        base += [p for d, p in zip(pbd["dates"], pbd["pb"]) if d >= "2025-01-01"] if pbd else []
    pct = None
    if len(base) >= 2:
        cur = snap["pb"]
        # 与 percentile_in_10y 统一口径：100 × 严格小于当前值的个数 ÷ (样本数 − 1)
        below = sum(1 for v in base if v < cur)
        pct = round(below / (len(base) - 1) * 100, 1)
    if (val.get("pb") != snap["pb"] or val.get("data_date") != trade_date
            or val.get("source") != source):
        val["pb"] = snap["pb"]
        val["pb_percentile_10y"] = pct
        val["data_date"] = trade_date
        val["weight_date"] = trade_date.replace("-", "")
        val["source"] = source
        val["updated_at"] = now_cn().strftime("%Y-%m-%d %H:%M:%S")
        changed = True
    print(f"微盘估值已写入 {trade_date}：PB {snap['pb']}（分位 {pct}%），"
          f"市值中位 {snap['mcap']} 亿元（均值 {snap.get('mcap_avg')} 亿元），来源 {source}")
    return changed


# 滚动分位线规格：字段名 -> (窗口年数, 分位 q)。
# Excel 口径：实际分位参数 p = (100-q)/100（如「50%分位」用 p=0.25），
# 窗口 5年=1218 天、10年=2431 天。update_index_calculations 与
# build_etf_block（ETF 价格分位线只需末值）共用此规格。
PERCENTILE_SPECS = {
    "滚动五年50%分位": (5, 50),
    "滚动五年70%分位": (5, 70),
    "滚动五年90%分位": (5, 90),
    "滚动十年50%分位": (10, 50),
    "滚动十年70%分位": (10, 70),
    "滚动十年90%分位": (10, 90),
}


def _calc_drawdowns(values):
    """由点位序列计算回撤百分比序列（与 numpy 口径一致，供脚本内部使用）。

    序列 drawdowns/percentiles/reg_high/reg_low 等不再内嵌进 HTML
    （体积优化，前端由 values 实时重建），脚本仅在内部计算标量时使用。
    """
    peak = float("-inf")
    out = []
    for v in values:
        if v > peak:
            peak = v
        out.append((v / peak - 1) * 100)
    return out


def calculate_rolling_quantiles(drawdowns, window_years, quantile_levels):
    """
    对齐 Excel 的滚动分位线计算:
    1. 窗口大小: 5年=1218天, 10年=2431天 (参考 Excel 选区)
    2. 分位逻辑: Excel 的 70%分位线使用 PERCENTILE.INC(..., 0.3), 即 (100-q)/100
    3. 显示逻辑: 前面不足窗口期的数据设为 null (不显示)
    """
    window_size = 1218 if window_years == 5 else 2431
    s = pd.Series(drawdowns)
    results = {}
    for q in quantile_levels:
        p = (100 - q) / 100.0
        # 使用 pandas 的 rolling().quantile，默认插值方式为 linear，等同于 Excel 的 PERCENTILE.INC
        # min_periods=window_size 确保前期数据不足时不显示
        rolling_q = s.rolling(window=window_size, min_periods=window_size).quantile(p)
        # 将 NaN 转换为 None，以便 JSON 序列化为 null
        results[q] = [round(float(v), 2) if not np.isnan(v) else None for v in rolling_q]
    return results

def find_points(prices, is_high=True, window=120):
    points = []
    n = len(prices)
    for i in range(0, n, window):
        segment = prices[i:i+window]
        if not segment: continue
        val = max(segment) if is_high else min(segment)
        idx = i + segment.index(val)
        points.append((idx, np.log(val)))
    return points

# 统计历次回撤时长时的最小跌幅门槛：峰→谷跌幅不足该值的回调视为噪音，不计入样本
MIN_DD_PCT = 5.0


def update_index_calculations(data_obj):
    values = data_obj["values"]
    prices = np.array(values)
    n_total = len(prices)
    
    # 1. 计算回撤（drawdowns 序列仅内部使用，不写入 HTML，前端实时重建）
    max_prices = np.maximum.accumulate(prices)
    drawdowns = (prices / max_prices - 1) * 100
    data_obj["max_drawdown"] = round(float(np.min(drawdowns)), 2)

    # 1.1 回撤时长（单位：交易日）
    # 回撤/修复天数中位数：近 10 年内所有「已完成的回撤轮次」的峰→谷、谷→峰时长。
    # 轮次口径：谷底后成功突破前高，且峰→谷跌幅 ≥ MIN_DD_PCT（过滤 1-3 天的噪音波动，
    # 否则大量微型回调会把中位数拉到无参考价值的 2 天左右）。
    # 用中位数而非极值/均值：时长分布右偏严重（个别轮回拖数年），中位数更稳健，
    # 代表"一轮回撤通常多久见底、多久修复"的常态水平；进行中的轮回不计入
    #（其峰谷时长已单独展示在「已回撤天数 / 已回撤修复天数」卡片）。
    date_series = pd.to_datetime(data_obj["dates"])
    win_cutoff = date_series[-1] - pd.DateOffset(years=10)
    win_start = int(np.flatnonzero(date_series >= win_cutoff)[0]) if len(date_series) else 0
    win_prices = prices[win_start:]
    dd_spans, repair_spans = [], []
    repair_peak = 0
    for i in range(1, len(win_prices)):
        if win_prices[i] >= win_prices[repair_peak]:
            if i - repair_peak > 1:            # 中间确有回撤才算一轮轮回
                segment = win_prices[repair_peak + 1: i]
                trough_i = repair_peak + 1 + int(np.argmin(segment))
                if (1 - win_prices[trough_i] / win_prices[repair_peak]) * 100 >= MIN_DD_PCT:
                    dd_spans.append(trough_i - repair_peak)
                    repair_spans.append(i - trough_i)
            repair_peak = i
    data_obj["median_drawdown_days"] = int(np.median(dd_spans)) if dd_spans else 0
    data_obj["median_repair_days"] = int(np.median(repair_spans)) if repair_spans else 0

    data_obj.pop("max_recovery_days", None)   # 旧口径字段已废弃
    data_obj.pop("avg_recovery_days", None)
    # 已回撤天数 / 已回撤修复天数：当前这轮回撤的两段时长（交易日）。
    # 峰 = 最近一次刷新历史新高的交易日；谷 = 峰后至今的最低点。
    # 已回撤天数 = 峰→谷；已回撤修复天数 = 谷→最新交易日（尚未突破前高）。
    # 最新点位已创新高（不在回撤中）时，两段均为 0。
    running_max = np.maximum.accumulate(prices)
    # 浮点精度保护：用微小容差避免漏判新高
    fresh_highs = np.flatnonzero(prices + 1e-6 >= running_max)
    last_peak_idx = int(fresh_highs[-1]) if len(fresh_highs) else 0
    if n_total - 1 > last_peak_idx:
        cur_trough_idx = last_peak_idx + 1 + int(np.argmin(prices[last_peak_idx + 1:]))
        data_obj["current_drawdown_days"] = int(cur_trough_idx - last_peak_idx)   # 峰→谷
        data_obj["current_repair_days"] = int(n_total - 1 - cur_trough_idx)       # 谷→最新
    else:
        data_obj["current_drawdown_days"] = 0
        data_obj["current_repair_days"] = 0
    
    # 2. 滚动分位线已不再写入 HTML（前端由 values 实时重建，见 rebuildDerivedSeries），
    #    仅清理历史遗留序列字段（见下方 pop）。

    # 序列字段（percentiles / reg_high / reg_low / regression / drawdowns /
    # quantile_lines / log_values / top_line / bottom_line / high/low_points）
    # 已不再内嵌 HTML——体积优化，前端由 values 实时重建（见 HTML 内
    # rebuildDerivedSeries()）。这里仅清理历史 HTML 中遗留的序列字段，
    # 避免旧文件跑脚本时残留（单指数约省 270KB）。
    for legacy_key in ("percentiles", "reg_high", "reg_low", "regression",
                       "drawdowns", "quantile_lines", "log_values",
                       "top_line", "bottom_line", "high_points", "low_points"):
        data_obj.pop(legacy_key, None)
    
    # 3. 对数回归通道：严格使用“最新交易日向前滚动10个日历年”的样本。
    # 这样每次新增交易日后，拟合窗口会同步向前滚动，而非固定使用2520个交易日。
    # 通道序列本身不写入 HTML（前端实时重建），这里只保留年化收益标量。
    date_index = pd.to_datetime(data_obj["dates"])
    cutoff_date = date_index[-1] - pd.DateOffset(years=10)
    valid_indices = np.flatnonzero(date_index >= cutoff_date)
    start_idx = int(valid_indices[0]) if len(valid_indices) else 0
    prices_10y = values[start_idx:]

    def get_annual_return(pts):
        x = np.array([p[0] for p in pts])
        y = np.array([p[1] for p in pts])
        slope, _, _, _, _ = stats.linregress(x, y)
        return round(float((np.exp(slope * 252) - 1) * 100), 2)

    data_obj["annual_return_high"] = get_annual_return(find_points(prices_10y, is_high=True))
    data_obj["annual_return_low"] = get_annual_return(find_points(prices_10y, is_high=False))
    data_obj["regression_start_index"] = start_idx
    data_obj["regression_start_date"] = data_obj["dates"][start_idx]
    data_obj["regression_window_years"] = 10

    # 序列字段（percentiles / reg_high / reg_low / regression / drawdowns /
    # quantile_lines / log_values / top_line / bottom_line / high/low_points）
    # 已不再内嵌 HTML——体积优化，前端由 values 实时重建（见 HTML 内
    # rebuildDerivedSeries()）。这里清理历史 HTML 中遗留的序列字段，
    # 避免旧文件跑脚本时残留（单指数约省 330KB）。
    for legacy_key in ("percentiles", "reg_high", "reg_low", "regression",
                       "drawdowns", "quantile_lines", "log_values",
                       "top_line", "bottom_line", "high_points", "low_points"):
        data_obj.pop(legacy_key, None)

def _normalize_date(raw):
    """把 20260930 / 2026-09-30 统一成 YYYY-MM-DD。"""
    text = str(raw).strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _to_positive_float(raw):
    """把行情字段转成正浮点数，无效值（空、横杠、负值）返回 None。"""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _to_float(raw):
    """把行情字段转成浮点数（允许负值，如亏损股的负市盈率），无效值返回 None。"""
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _find_column(columns, *candidates):
    """按候选子串依次查找列名，找不到时抛出清晰的 ValueError。"""
    for pat in candidates:
        for col in columns:
            if pat in col:
                return col
    raise ValueError(f"未在列 {columns} 中找到匹配 {candidates} 的列")


def fetch_csi_weights(code):
    """下载并解析中证指数成分股权重，返回 ([(symbol, 名称, 权重%)], 权重日期)。"""
    response = _request_with_retry(
        CSI_WEIGHT_URL.format(code=code), headers=TENCENT_HEADERS, timeout=60)
    tmp_path = os.path.join(tempfile.gettempdir(), f"closeweight_{code}.xls")
    with open(tmp_path, "wb") as handle:
        handle.write(response.content)

    frame = pd.read_excel(tmp_path, header=0)
    columns = list(frame.columns)
    col_code = _find_column(columns, "成份券代码", "代码")
    col_exchange = _find_column(columns, "交易所")
    col_weight = _find_column(columns, "权重")
    col_name = _find_column(columns, "成份券名称", "名称")
    col_date = _find_column(columns, "日期")

    rows = []
    for _, row in frame.iterrows():
        raw_code = str(row[col_code]).split(".")[0].zfill(6)
        if "上海" in str(row[col_exchange]):
            exchange = "sh"
        elif "深圳" in str(row[col_exchange]):
            exchange = "sz"
        else:
            exchange = "bj"
        # 第 4 位留给行业：中证指数用官网 CICS 接口取，此处不填
        rows.append((
            exchange + raw_code,
            str(row[col_name]),
            float(row[col_weight]),
            None,
        ))
    return rows, _normalize_date(str(frame.iloc[0][col_date]))


def _guess_market(code):
    """国证的样本代码不带交易所前缀，按代码段推断所属市场。

    北交所常见代码段：43xxxx / 83xxxx / 87xxxx / 920xxx。
    """
    if code[0] in "69" or code.startswith("920"):
        return "sh" if code[0] in "69" else "bj"
    if code[0] in "023":
        return "sz"
    if code[0] in "438":
        return "bj"
    return "sh"


def fetch_cni_weights(code):
    """下载国证指数成分股权重（样本权重 Excel），返回 ([(symbol, 名称, 权重%)], 权重日期)。"""
    response = _request_with_retry(
        CNI_WEIGHT_URL.format(code=code), headers=CNI_HEADERS, timeout=30)
    tmp_path = os.path.join(tempfile.gettempdir(), f"cni_sample_{code}.xls")
    with open(tmp_path, "wb") as handle:
        handle.write(response.content)

    frame = pd.read_excel(tmp_path, header=0)
    columns = list(frame.columns)
    col_code = _find_column(columns, "样本代码", "代码")
    col_weight = _find_column(columns, "权重")
    col_name = _find_column(columns, "样本简称", "简称", "名称")
    col_date = _find_column(columns, "日期")
    # 国证样本权重文件自带行业列（国证行业分类），作为其行业分布来源
    col_industry = next((c for c in columns if "行业" in str(c)), None)

    rows = []
    for _, row in frame.iterrows():
        raw_code = str(row[col_code]).split(".")[0].strip().zfill(6)
        weight = _to_positive_float(row[col_weight])
        if not raw_code.strip("0") or weight is None:
            continue
        industry = str(row[col_industry]).strip() if col_industry else None
        rows.append((
            _guess_market(raw_code) + raw_code,
            str(row[col_name]),
            weight,
            industry or None,
        ))
    return rows, _normalize_date(str(frame.iloc[0][col_date]))


def fetch_stock_quotes(symbols, batch_size=50):
    """批量抓取个股行情（腾讯），返回 {symbol: 字段列表}。"""
    quotes = {}
    for start in range(0, len(symbols), batch_size):
        batch = symbols[start:start + batch_size]
        response = _request_with_retry(
            TENCENT_QUOTE_URL.format(symbols=",".join(batch)),
            headers=TENCENT_HEADERS, timeout=25)
        response.encoding = "gbk"
        for line in response.text.strip().split("\n"):
            matched = re.match(r'v_([a-z]{2}\d{6})="', line)
            if not matched:
                continue
            fields = line.split('="', 1)[1].rsplit('"', 1)[0].split("~")
            if len(fields) > TENCENT_FIELD_DY:
                quotes[matched.group(1)] = fields
        time.sleep(0.3)
    return quotes


def _parse_industry_rows(data, name_key):
    """把接口返回的行业权重列表整理成 [{name, weight}]（降序）。"""
    items = []
    for row in (data or {}).get("industryWeightList") or []:
        weight = _to_positive_float(row.get("weightPct"))
        name = str(row.get(name_key, "")).strip()
        if weight is None or not name:
            continue
        items.append({"name": name, "weight": round(weight, 2)})
    items.sort(key=lambda x: -x["weight"])
    return items


def fetch_csi_industry(code, level=INDUSTRY_LEVEL):
    """抓取中证指数行业权重，返回 (items, 日期, 分类名称)。

    优先取配置的层级（默认二级）；部分较新的指数只发布一级行业
    （二级接口返回 null），此时自动回退到一级，避免该指数行业分布空白。
    """
    payload = _request_with_retry(
        CSI_INDUSTRY_URL.format(code=code, level=level),
        headers=CSI_HEADERS, timeout=25).json()
    data = (payload.get("data") or {}) if payload.get("success") else {}
    items = _parse_industry_rows(data, "csiType")
    if items:
        level_name = INDUSTRY_LEVEL_NAME.get(level, "")
        return (items, _normalize_date(data.get("updateDate") or ""),
                f"中证行业分类(CICS){level_name}级")

    # 回退：一级行业
    payload = _request_with_retry(
        CSI_INDUSTRY_L1_URL.format(code=code),
        headers=CSI_HEADERS, timeout=25).json()
    data = (payload.get("data") or {}) if payload.get("success") else {}
    items = _parse_industry_rows(data, "csiTypeL1")
    if items:
        return items, _normalize_date(data.get("updateDate") or ""), "中证行业分类(CICS)一级"
    return [], "", ""


def build_industry_block(rows, code, source, weight_date, name=None):
    """行业权重分布。

    申万一级/二级统一取 Wind（2026-11-13 起；原来用红色火箭，已下线）：
    Wind 一次问答直接给「按申万一级/二级行业的权重分布」，口径与指数公司一致，
    且按 ISO 周缓存（`refreshed_week`），每周只花 2 次调用、不会天天刷。
    取不到时才回退到指数公司官网分类（中证 CICS / 国证行业分类）。
    """
    if name and wind_configured() and name in WIND_CODES:
        try:
            wind_industry = wind_index_industry(name, weight_date)
        except Exception as e:
            print(f"⚠️ {name}：Wind 申万行业获取失败（{str(e)[:60]}），回退官网分类")
            wind_industry = {}
        if wind_industry:
            return wind_industry
    if source == "CSI":
        items, date, standard = fetch_csi_industry(code)
        if not items:
            return {}
        return {
            "items": items,
            "date": date or weight_date,
            "standard": standard,
            "source": "中证指数官网",
        }
    # 国证：按权重文件里的行业列聚合权重
    agg = {}
    for row in rows:
        industry = row[3] if len(row) > 3 else None
        if not industry:
            continue
        agg[industry] = agg.get(industry, 0.0) + row[2]
    if not agg:
        return {}
    items = [{"name": k, "weight": round(v, 2)} for k, v in agg.items()]
    items.sort(key=lambda x: -x["weight"])
    return {
        "items": items,
        "date": weight_date,
        "standard": "国证行业分类",
        "source": "国证指数官网",
    }


def _to_tencent_symbol(symbol):
    """把 Wind 代码（600000.SH / 000001.SZ / 830799.BJ）转成腾讯行情代码（sh600000）。

    已经是腾讯格式（sh600000）的原样返回；无法识别的（如美股代码）返回空串。
    """
    raw = str(symbol).strip()
    if re.match(r"^(sh|sz|bj)\d{6}$", raw):
        return raw
    matched = re.match(r"^(\d{6})\.(SH|SZ|BJ)$", raw.upper())
    if not matched:
        return ""
    return matched.group(2).lower() + matched.group(1)


def fetch_quotes_for_rows(rows):
    """为成份股批量抓个股行情，返回 {原始代码: 腾讯字段列表}（保持 rows 里的代码格式）。"""
    mapping = {}
    for row in rows:
        converted = _to_tencent_symbol(row[0])
        if converted:
            mapping[converted] = str(row[0])
    if not mapping:
        return {}
    quotes = fetch_stock_quotes(list(mapping.keys()))
    return {mapping[k]: v for k, v in quotes.items() if k in mapping}


def compute_weighted_dividend_yield(rows, quotes, denominator="valid",
                                    require_pe_pb=True):
    """加权股息率＝成分股股息率按「指数权重」算术加权。

    与 PE/PB 的整体法不同，股息率走的是「指数权重 × 个股股息率」求和：
    指数自己用什么规则加权（红利类按股息率、红利低波按波动率、国信价值按等权），
    官网权重文件给的就是这套规则落地的实时权重，直接拿来加权即等价于复现指数。
    例如国信价值是等权编制（权重因子令样本等权、每只约 1%、半年调样一次），
    官方权重文件实测均值 1.000%、区间 0.41%~1.39%（调样间隔内的价格漂移），
    按它加权就等于等权加权，不需要再人为摊成 1/N。

    require_pe_pb=True（默认）：个股需 PE>0、PB 与股息率同时有效才计入，剔除
    亏损/缺数据的个股。只算股息率的指数（红利类、国信价值）应传
    False——它们的 PE/PB 根本不出现在页面上，用 PE>0 当门槛会把「亏损但仍在
    分红」的个股错误剔除。实测各指数影响在 0.03 个百分点以内（国信价值本次
    100 只全部计入即 4.29%，与官网单张 4.45% 的差异来自估值日不同），但口径上
    不该有这层无谓耦合。
    返回 (股息率%, 计入只数)。

    denominator="valid"（默认）把权重归一化到「计入个股」上；成分股多达 2000 只、
    亏损或数据缺失个股占比很高时（如中证2000，只有 6 成个股三项齐全），归一化会
    把股息率系统性放大（实测 1.42% vs 官网 0.90%），此时应传 "total"：
    分母用全部成分股权重，缺失个股按 0 计（实测 0.85%，与官网 0.90% 接近）。
    """
    total_weight = 0.0
    all_weight = 0.0
    sum_dividend = 0.0
    valid = 0
    for row in rows:
        symbol, weight = row[0], row[2]
        all_weight += weight
        fields = quotes.get(symbol)
        if not fields or len(fields) <= TENCENT_FIELD_DY:
            continue
        dividend = _to_positive_float(fields[TENCENT_FIELD_DY])
        if dividend is None:
            continue
        if require_pe_pb:
            pe = _to_float(fields[TENCENT_FIELD_PE])
            pb = _to_positive_float(fields[TENCENT_FIELD_PB])
            if pe is None or pe <= 0 or pb is None:
                continue
        total_weight += weight
        sum_dividend += weight * dividend
        valid += 1
    base = all_weight if denominator == "total" else total_weight
    if not base:
        return None, 0
    return round(sum_dividend / base, 2), valid


def build_market_cap_block(rows, quotes):
    """按成分股总市值分档统计（大盘/中盘/小盘），复用已抓取的行情。

    除算术平均外还算「加权市值」= Σ(指数权重 × 总市值) ÷ Σ权重：
    它才是指数真实的市值暴露——等权指数两者相等，市值/股息率加权的指数会明显
    偏向大市值（红利类尤其明显），用来看「整体偏大盘还是偏小盘」比算术平均准。
    """
    caps = []
    for row in rows:
        symbol, weight = row[0], row[2]
        fields = quotes.get(symbol)
        if not fields or len(fields) <= TENCENT_FIELD_MARKET_CAP:
            continue
        cap = _to_positive_float(fields[TENCENT_FIELD_MARKET_CAP])
        if cap is None:
            continue
        caps.append((cap, _to_positive_float(weight) or 0.0))
    if not caps:
        return {}
    return _summarize_market_cap(caps)


def _wind_code_value_map(doc, key_hint="市值"):
    """从 Wind 自然语言结果里抽出 {股票代码: 数值}，列名含 key_hint 的取数值。"""
    out = {}
    for blk in (doc.get("data") or {}).get("data") or []:
        names = [c.get("name", "") for c in blk.get("columns") or []]
        for row in blk.get("rows") or []:
            sym, val = None, None
            for col, v in zip(names, row):
                if isinstance(v, str) and re.match(r"^\d{6}\.(SZ|SH|BJ)$", v.strip()):
                    sym = v.strip()
                elif key_hint in str(col):
                    try:
                        val = float(v)
                    except (TypeError, ValueError):
                        pass
            if sym and val is not None:
                out[sym] = val
    return out


def _components_cache_ok(cached, week_key):
    """本周缓存能否直接复用：必须是 Wind 取的权重，且刷新周是本周。

    ETF 回退结果（source=etf）即使标了本周也不能复用——否则一次 Wind 失败
    会把 515450 的滞后持仓锁死一整周，下周之前都不会再尝试 Wind。
    """
    return bool(cached.get("rows")
                and cached.get("refreshed_week") == week_key
                and (cached.get("source") or "wind") == "wind")


def wind_index_components(name):
    """取指数成份股（代码 / 简称 / 权重）与各股总市值，返回 (rows, mcap, weight_date)。

    rows 形如 [(代码, 简称, 权重%)]，与中证/国证权重文件的解析结果同构，
    可直接喂给原有市值分档逻辑；mcap 为 {代码: 总市值(亿元)}。
    部分指数一次问「权重 + 市值」只会返回权重，此时单独补一次市值查询。
    """
    code = WIND_CODES.get(name)
    if not code:
        return [], {}, None
    question = (f"查询{code}的成分股，逐只列出股票代码、简称、"
                f"指数权重(%)、总市值(亿元)")
    doc = json.loads(_wind_call("get_financial_data", {"question": question}, timeout=180))
    rows, mcap, weight_date = [], {}, None
    dropped = 0
    for blk in (doc.get("data") or {}).get("data") or []:
        names = [c.get("name", "") for c in blk.get("columns") or []]
        for row in blk.get("rows") or []:
            rec = dict(zip(names, row))
            sym = rec.get("指数成份代码")
            if not sym:
                continue
            try:
                weight = float(rec.get("指数成份权重"))
            except (TypeError, ValueError):
                continue
            # 剔除零权重/负权重：Wind 会把调样过渡期已摘出、或曾属成分的个股一并列出
            # （实测 2026-11 标普列表尾部挂着一只权重 0.00% 的贵州茅台）。
            # 这类行没有权重贡献，却会把总市值和成分股只数算大 8%。
            if weight <= 0:
                dropped += 1
                continue
            rows.append((str(sym), str(rec.get("指数成份简称") or ""), weight))
            try:
                mcap[str(sym)] = float(rec.get("总市值"))
            except (TypeError, ValueError):
                pass
            if not weight_date and rec.get("日期"):
                weight_date = _norm_wind_date(rec["日期"])
    if rows and len(mcap) < len(rows) // 2:
        try:
            doc2 = json.loads(_wind_call(
                "get_financial_data",
                {"question": f"查询{code}成分股的总市值（亿元），逐只列出股票代码与总市值"},
                timeout=180))
            mcap = {**mcap, **_wind_code_value_map(doc2, "市值")}
        except Exception as e:
            print(f"⚠️ {name}：成分股总市值补充查询失败（{str(e)[:60]}）")
    if rows:
        wsum = sum(w for _, _, w in rows)
        print(f"{name}：Wind 成份股 {len(rows)} 只，权重合计 {wsum:.2f}%，"
              f"总市值覆盖 {len(mcap)}/{len(rows)}（权重日 {weight_date or '—'}）"
              + (f"，剔除零权重 {dropped} 只" if dropped else ""))
        # 自检：指数权重合计应接近 100。明显偏离说明 Wind 回的是「ETF 占净值比」
        # 或只回了部分成份，此时代码不能当指数权重用，交由上层回退免费源。
        if not (90 <= wsum <= 110):
            raise ValueError(f"Wind 权重合计 {wsum:.2f}% 异常（应接近 100%），疑似非指数权重")
    return rows, mcap, weight_date


def wind_index_industry(name, weight_date=None):
    """取指数按申万一级/二级行业的权重分布，返回与 build_industry_block 同构的字典。

    这是 2026-11-13 起行业分布的唯一来源（原来走红色火箭，已下线），调用方按 ISO 周
    缓存，所以每指数每周只花 2 次 get_financial_data。
    接口是自然语言解析：`查询{code}按{label}行业的权重分布`。实测同一问法对不同指数
    返回的列名措辞会漂（甚至写成别的指数名），但行数据本身与官网一致；为防解析错实体，
    这里用「权重合计应接近 100%」做自检，明显偏离就丢弃该层级、由调用方回退官网分类。
    """
    code = WIND_CODES.get(name)
    if not code:
        return {}
    levels = {}
    for key, label in (("L1", "申万一级"), ("L2", "申万二级")):
        try:
            doc = json.loads(_wind_call(
                "get_financial_data",
                {"question": f"查询{code}按{label}行业的权重分布"}, timeout=180))
        except Exception:
            continue
        items = []
        for blk in (doc.get("data") or {}).get("data") or []:
            for row in blk.get("rows") or []:
                if len(row) < 2:
                    continue
                try:
                    items.append({"name": str(row[0]), "weight": round(float(row[1]), 2)})
                except (TypeError, ValueError):
                    continue
        if items:
            total = sum(i["weight"] for i in items)
            if not (85 <= total <= 115):
                print(f"⚠️ {name}：Wind {label}权重合计 {total:.1f}%（应接近 100%），本次不采用")
                continue
            items.sort(key=lambda x: -x["weight"])
            levels[key] = {"label": label, "items": items}
    if not levels:
        return {}
    default_level = "L2" if "L2" in levels else next(iter(levels))
    return {
        "items": levels[default_level]["items"],
        "levels": levels,
        "default_level": default_level,
        "standard": levels[default_level]["label"],
        "date": weight_date,
        "source": "Wind（申万行业分类）",
    }


def build_market_cap_from_map(rows, mcap):
    """用 {代码: 总市值(亿元)} 与成份股权重做市值分档，口径同 build_market_cap_block。"""
    pairs = [(mcap[s], _to_positive_float(w) or 0.0) for s, _, w in rows if s in mcap]
    if not pairs:
        return {}
    return _summarize_market_cap(pairs)


def _summarize_market_cap(pairs):
    """把 [(总市值亿元, 权重%)] 汇总成 {total, average, weighted, weight_sum, count, buckets}。

    weighted = Σ(权重 × 市值) ÷ Σ权重，即指数按自身权重配置后的「每单位权重的平均市值」；
    weight_sum 是参与计算的权重合计，<100 说明部分样本缺市值（页面据此标注覆盖率）。

    零权重行（调样过渡期残留）在这里统一剔除：它们对加权市值没有贡献，
    却会把总市值和成分股只数算大（标普曾因此把总市值多算 1.8 万亿）。
    """
    pairs = [(c, w) for c, w in pairs if w > 0]
    if not pairs:
        return {}
    total = sum(c for c, _ in pairs)
    weight_sum = sum(w for _, w in pairs)
    weighted = (sum(c * w for c, w in pairs) / weight_sum) if weight_sum else None
    buckets = []
    for label, low, high in MARKET_CAP_BUCKETS:
        picked = [
            (c, w) for c, w in pairs
            if (low is None or c >= low) and (high is None or c < high)
        ]
        buckets.append({
            "name": label,
            "count": len(picked),
            "weight": round(sum(w for _, w in picked), 2),
        })
    return {
        "total": round(total, 2),                 # 成分股合计总市值（亿元）
        "average": round(total / len(pairs), 2),   # 算术平均市值（亿元）
        "weighted": round(weighted, 2) if weighted is not None else None,  # 加权平均市值（亿元）
        "weight_sum": round(weight_sum, 2),        # 参与计算的权重合计（%）
        "count": len(pairs),
        "buckets": buckets,
    }


def build_valuation_block(rows, quotes, weight_date, source="CSI",
                          exclude_losses=False, dy_total_weight=False,
                          want_pb=True, want_dy=True):
    """按成分股整体法计算指数的 PE-TTM / PB，股息率沿用指数权重算术加权。

    PE / PB 口径与中证/国证指数官网及主流第三方平台一致（成分股加权平均）：
        PE-TTM = Σ总市值 / Σ净利润TTM = Σ总市值 / Σ(总市值/PE)
        PB     = Σ总市值 / Σ净资产    = Σ总市值 / Σ(总市值/PB)
    二者等价于按总市值加权的调和平均。

    注意：不能用指数权重加权——红利类指数按股息率加权、红利低波按
    波动率加权，指数权重 ≠ 总市值权重，用指数权重做调和/算术平均会
    系统性偏离官网整体法口径（实测中证红利 PE 10.73 vs 官网 9.01）。

    细节：
    - 亏损股（PE-TTM 为负）的负盈利计入分母，与官网口径一致；
    - PE / PB 各自独立取有效样本，个股任一项缺失不影响另一项；
    - 股息率口径：指数权重算术加权（见 compute_weighted_dividend_yield）。
      只展示股息率的指数（want_pb=False）不设 PE/PB 门槛，避免把亏损但仍分红
      的个股漏掉；同时需要 PE/PB 的指数仍按三者齐全计入，与历史口径一致。

    want_pb / want_dy 控制「只算页面要展示的指标」：只展示 PB 的指数不再白算
    股息率，红利/高股息类（只展示股息率）则完全不算 PE/PB，结果里也不会出现
    这两个字段（页面对应单元格直接留空）。
    """
    caps_pe, earnings = [], []      # (总市值, 净利润TTM=市值/PE)
    caps_pb, book_values = [], []   # (总市值, 净资产=市值/PB)
    quote_dates = []
    for symbol, _name, weight, *_rest in rows:
        fields = quotes.get(symbol)
        if not fields:
            continue
        # 记录行情所属交易日（各成分股取最新），即估值数据的实际日期
        raw_time = fields[TENCENT_FIELD_TIME] if len(fields) > TENCENT_FIELD_TIME else ""
        if len(raw_time) >= 8 and raw_time[:8].isdigit():
            quote_dates.append(raw_time[:8])
        pe = _to_float(fields[TENCENT_FIELD_PE])            # 允许负值（亏损股）
        cap = _to_positive_float(fields[TENCENT_FIELD_MARKET_CAP])
        pb = _to_positive_float(fields[TENCENT_FIELD_PB])

        # PE / PB：整体法，独立取有效样本（含亏损股负盈利）；不需要 PB 时不取这两项
        if want_pb and cap is not None:
            if pe and (pe > 0 or not exclude_losses):
                caps_pe.append(cap)
                earnings.append(cap / pe)
            if pb:
                caps_pb.append(cap)
                book_values.append(cap / pb)

    # 股息率：指数权重算术加权（亏损股、PE/PB 缺失不影响——只算股息率时不设 PE/PB 门槛）
    dy_value, valid_dy = ((None, 0) if not want_dy else
                          compute_weighted_dividend_yield(
                              rows, quotes, "total" if dy_total_weight else "valid",
                              require_pe_pb=want_pb))

    if not (earnings or book_values or dy_value is not None):
        return {}

    block = {
        "weight_date": weight_date,
        # 个股行情所属交易日：估值数据本身的日期
        "data_date": _normalize_date(max(quote_dates)) if quote_dates else weight_date,
        "source": {"CSI": "中证指数官网", "CNI": "国证指数官网",
                   "WIND": "Wind 官方成份股"}.get(source, "天天基金·ETF全持仓"),
        "component_count": len(rows),
    }
    # 只展示股息率的指数（红利/高股息类）不落库 PE/PB
    if want_pb:
        block["pe_ttm"] = round(sum(caps_pe) / sum(earnings), 2) if earnings else None
        block["pb"] = round(sum(caps_pb) / sum(book_values), 2) if book_values else None
    if want_dy:
        block["dividend_yield"] = dy_value
        block["valid_count"] = valid_dy
    block["updated_at"] = now_cn().strftime("%Y-%m-%d %H:%M:%S")
    return block


def _history_sheet_name(index_name):
    """指数名 → 历史数据键名（去掉「全收益」后缀）。"""
    return index_name[:-3] if index_name.endswith("全收益") else index_name


def load_pepb_history(content):
    """从 HTML 文本中解析内嵌的 pepbHistory 历史序列。

    返回 {指数名: {"dates": [...], "pe": [...], "pb": [...]}}，日期升序。
    找不到内嵌块时返回空字典。
    """
    match = re.search(r'const pepbHistory = (\{.*?\});', content, re.DOTALL)
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except (ValueError, TypeError):
        return {}


def dump_pepb_history(history):
    """把历史序列序列化成 HTML 内嵌的 JS 常量文本。"""
    body = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    return f"const pepbHistory = {body};"


def append_history_entry(history, index_name, trade_date, pe, pb):
    """把最新估值追加进内存中的历史序列（日期升序），返回是否写入。

    幂等但可纠正：同日期若已有记录，数值一致则跳过；数值不同则用本次结果覆盖。
    早期版本写的是「同日期一律跳过」，导致当天第一次抓到的临时值（如 Wind 盘中口径）
    永久留在序列里，与估值表展示的收盘口径对不上（分位也会跟着偏）。
    """
    key = _history_sheet_name(index_name)
    entry = history.setdefault(key, {"dates": [], "pe": [], "pb": []})
    entry.pop("dy", None)   # 清理旧版遗留在数据块里的股息率通道

    def _same(a, b):
        if a == b:
            return True
        return a is not None and b is not None and abs(a - b) < 1e-9

    if trade_date in entry["dates"]:
        i = entry["dates"].index(trade_date)
        if _same(entry["pe"][i], pe) and _same(entry["pb"][i], pb):
            return False
        entry["pe"][i] = pe if pe is not None else entry["pe"][i]
        entry["pb"][i] = pb if pb is not None else entry["pb"][i]
        return True
    entry["dates"].append(trade_date)
    entry["pe"].append(pe)
    entry["pb"].append(pb)
    # 保持日期升序
    order = sorted(range(len(entry["dates"])), key=lambda i: entry["dates"][i])
    for k in ("dates", "pe", "pb"):
        entry[k] = [entry[k][i] for i in order]
    return True


def _drop_spike_outliers(series, max_pct_change=0.25):
    """剔除日频序列里的孤立突变点（相对前后邻值均值的偏差都超过阈值）。

    Wind 的 get_index_fundamentals 偶发返回单日坏点（如 2026-11-13 中证2000
    PB 从 2.30 掉到 1.64、次日又回 2.16）。这种点只有一两天、前后都正常，
    用「相对前后邻值均值的偏差」即可识别并剔除，避免写进历史序列把比值图
    顶出假尖峰、也避免「纠正滞后脏点」把本地正确值覆盖成坏点。
    """
    if not series:
        return series
    dates = sorted(series)
    vals = [series[d] for d in dates]
    out = {}
    n = len(dates)
    for i, d in enumerate(dates):
        v = vals[i]
        if v is None or v <= 0:
            continue
        prev_v = next((vals[j] for j in range(i - 1, -1, -1) if vals[j] and vals[j] > 0), None)
        next_v = next((vals[j] for j in range(i + 1, n) if vals[j] and vals[j] > 0), None)
        if prev_v is not None and next_v is not None:
            avg = (prev_v + next_v) / 2
            if abs(v - avg) / avg > max_pct_change:
                continue  # 孤立突变点，剔除
        out[d] = v
    return out


def backfill_free_only_pepb(history, index_name, end_date, lookback_days=24):
    """用 Wind 逐日序列补齐「只写当天」的指数最近缺失交易日，返回是否改动。

    中证2000 这类免费源指数每天只由 append_history_entry 写「运行当天」一行。
    Action 是手动触发、常隔几天才跑一次，中间的日子就永久缺失：「微盘 PB /
    中证2000 PB」比值图是两条序列的日期交集，缺一天就断一个点。这里拉最近
    一段时间（自然日 24 天 ≈ 16 个交易日）的 PE/PB 序列，只补本地没有的日期，
    已有自算值不动，顺带纠正与 Wind 偏差过大的滞后脏点。
    """
    key = _history_sheet_name(index_name)
    code = WIND_CODES.get(index_name)
    if not code or not wind_configured():
        return False
    begin = (datetime.strptime(end_date, "%Y-%m-%d")
             - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    try:
        pe_map, pb_map = wind_index_pepb_series(code, begin, end_date)
    except Exception as e:
        print(f"⚠️ {index_name}：PE/PB 序列补齐失败（{str(e)[:60]}）")
        return False
    if not pe_map and not pb_map:
        return False
    # 剔除 Wind 偶发的孤立突变坏点，防止把本地正确值覆盖成坏值。
    pb_map = _drop_spike_outliers(pb_map)
    pe_map = _drop_spike_outliers(pe_map)
    if not pb_map and not pe_map:
        return False

    cur = history.get(key) or {}
    pe = dict(zip(cur.get("dates") or [], cur.get("pe") or []))
    pb = dict(zip(cur.get("dates") or [], cur.get("pb") or []))
    # 防护：Wind 偶发返回持续性坏段（如 2026-11-16 起中证2000 PB 从 2.2 错到 1.6，
    # PE 从 36 错到 15.5）。这种「整段错」不像孤立突变，_drop_spike_outliers 拦不住；
    # 用「与本地已有正常值在重叠日期上普遍偏差>25%」识别坏段，直接放弃本次补齐。
    def _series_diverged(store, series):
        common = [d for d in series if d in store and store[d] and store[d] > 0]
        if len(common) < 3:
            return False
        bad = sum(1 for d in common if abs(series[d] - store[d]) / store[d] > 0.25)
        return bad / len(common) > 0.5
    if _series_diverged(pb, pb_map) or _series_diverged(pe, pe_map):
        print(f"⚠️ {index_name}：Wind PE/PB 序列与本地值普遍偏差>25%，判定为坏段，放弃补齐")
        return False
    added = corrected = 0
    for store, series in ((pb, pb_map), (pe, pe_map)):
        for d, v in series.items():
            if d > end_date:
                continue
            if d not in store:
                store[d] = v
                added += 1
            elif store[d] and abs(store[d] - v) > 0.0005:
                # 纠正已有值前做突变保护：单日偏差>25%不覆盖，避免坏值洗掉正确值
                if store[d] > 0 and abs(store[d] - v) / store[d] <= 0.25:
                    store[d] = v
                    corrected += 1
                else:
                    print(f"⚠️ {index_name}：{d} Wind 值 {v} 与本地 {store[d]} 偏差>25%，保留本地")
    if not added and not corrected:
        return False
    alld = sorted(set(pe) | set(pb))
    history[key] = {"dates": alld,
                    "pe": [pe.get(d) for d in alld],
                    "pb": [pb.get(d) for d in alld]}
    print(f"{index_name}：PE/PB 序列补齐 {added} 个日期、纠正 {corrected} 个（至 {end_date}）")
    return True


def percentile_in_10y(dates, values, current):
    """current 在近10年历史序列中的分位%（0~100，越高代表当前估值越贵）。

    与工作簿内 F/G 列公式口径一致：100 × 小于当前值的个数 ÷ (有效值个数 − 1)。
    """
    if not dates or len(values) < 2 or current is None:
        return None
    latest = dates[-1]
    try:
        year, month, day = (int(x) for x in latest.split("-"))
        cutoff = date(year - 10, month, day).isoformat()
    except ValueError:  # 2月29日往前推10年不是闰日 → 回退 2月28日
        y10 = int(latest[:4]) - 10
        cutoff = f"{y10}-02-28" if latest[5:10] == "02-29" else f"{y10}-{latest[5:10]}"
    window = [v for dt, v in zip(dates, values) if dt >= cutoff]
    if len(window) < 2:
        return None
    below = sum(1 for v in window if v < current)
    return round(below / (len(window) - 1) * 100, 1)


def fetch_index_metrics(all_data=None):
    """计算全部已配置指数的估值 / 市值分布 / 行业分布，返回 {指数名: {...}}。

    数据源：成份股权重、个股行情取自中证/国证官网权重文件 + 腾讯个股行情（免费）；
    申万一级/二级行业自 2026-11-13 起统一取 Wind，按 ISO 周缓存（每周 2 次调用/指数）。
    Wind 只用四处：
      1) 中证2000 的官方加权 PB（其余指标仍走中证官网免费接口，不按成份股自算 PB）；
      2) 中证2000 首次补齐历史 PE/PB 序列（中证官网不提供历史）；
      3) 标普系指数（红利低波50）的实时成份股与申万行业（跟踪 ETF 持仓滞后一个报告期）；
      4) 所有指数的申万行业分布（每周一次）。
    万得微盘股指数不在此循环，其 PB 由 update_html 里的 _apply_micro_daily 单独处理。
    各指数只算自己展示的那一项指标（valuation_metrics），不需要的指标不取数、不落库。
    任一环节失败自动回退成份股自算，不中断更新。
    """
    result = {}
    week_key = "%d-W%02d" % now_cn().isocalendar()[:2]
    for name, (code, source) in VALUATION_CONFIG.items():
        trade_date = None
        if all_data and name in all_data:
            ds = all_data[name].get("dates") or []
            trade_date = ds[-1] if ds else None

        # 这只指数要算哪一项：pb=只算 PB（含 PE 内部续算）、dy=只算股息率、空集=不展示
        metrics = valuation_metrics(name)
        want_pb, want_dy = "pb" in metrics, "dy" in metrics

        wind_val, rows, mcap, industry = None, [], {}, {}
        # 行业分布（Wind 申万权重）一周才变一次，按 ISO 周缓存：
        # 同一周内重复运行直接沿用上次结果，每指数每周只花 2 次 get_financial_data。
        cached_industry = {}
        if all_data:
            cached_industry = (((all_data.get(name) or {}).get("profile") or {})
                               .get("industry") or {})
        # 命中条件只看刷新周，不要求 items 非空：取数失败时也会写入一条带
        # refreshed_week 的空记录，本周内不再反复重试（下周自动重试），省积分。
        # 2026-11-13 起行业来源从红色火箭换成 Wind：旧缓存（source=申万宏源·红色火箭）
        # 即使还在本周也视为过期，重取一次；之后按新来源正常按周缓存，不会反复重试。
        legacy_industry = str(cached_industry.get("source") or "").startswith("申万宏源")
        if cached_industry.get("refreshed_week") == week_key and not legacy_industry:
            industry = cached_industry
            if cached_industry.get("items"):
                print(f"{name}：行业分布本周已刷新（{cached_industry.get('refreshed_at') or '—'}），"
                      f"沿用上次结果")
            else:
                print(f"{name}：行业分布本周已尝试但未取到，本周跳过（下周自动重试）")
        weight_date = trade_date
        # 只有需要「官方加权 PB」的指数才调用 Wind 估值接口（目前仅中证2000），
        # 其余指数一律用中证/国证官网权重 + 个股行情自算，不耗积分。
        if want_pb and name in WIND_PB_INDICES and wind_configured() and name in WIND_CODES:
            try:
                wind_val = wind_index_valuation_full(name, trade_date)
            except Exception as e:
                print(f"⚠️ {name}：Wind 官方 PB 获取失败（{str(e)[:70]}），回退成份股自算。")
            # 单日快照没给 PB 时，用逐日序列兜底（与微盘同源的 get_index_fundamentals
            # 「逐行列出每日市净率」问法，比单日快照稳），否则中证2000 PB 会跟着停更。
            if (wind_val is None or wind_val.get("pb") is None) and trade_date:
                try:
                    _code = WIND_CODES.get(name)
                    _b = (datetime.strptime(trade_date, "%Y-%m-%d")
                          - timedelta(days=12)).strftime("%Y-%m-%d")
                    _s = wind_index_pb_series(_code, _b, trade_date)
                    if _s.get(trade_date):
                        wind_val = dict(wind_val or {})
                        wind_val.update({"pb": _s[trade_date],
                                         "date": wind_val.get("date") or trade_date})
                        print(f"{name}：单日快照未给 PB，改用逐日序列值 {_s[trade_date]}")
                except Exception as e:
                    print(f"⚠️ {name}：PB 逐日序列兜底失败（{str(e)[:70]}）")
        elif name in FREE_ONLY_INDICES:
            print(f"{name}：成份股/估值用中证官网免费数据（点位已改 Wind）")

        # 成份股：默认走中证/国证官网权重文件（免费）；标普官方不公开权重文件、
        # 跟踪 ETF 的持仓又滞后一个报告期且是「占净值比」而非指数权重，因此改用 Wind
        # 的实时指数成份股。标普半年才调样一次，成份股/市值/行业一律按 ISO 周缓存：
        # 同一周内重复运行（哪怕一天跑好几次）不再调用 Wind，一周固定只花
        # 1 次 get_financial_data（权重+市值）+ 2 次（申万一级/二级行业）。
        cached_components = {}
        if all_data:
            cached_components = (((all_data.get(name) or {}).get("profile") or {})
                                 .get("components") or {})
        components_reused = False
        components_from_wind = False
        if name in WIND_COMPONENT_INDICES and wind_configured() and name in WIND_CODES:
            # 只有「Wind 取的、且是本周的」缓存才复用。回退到 515450 的那次结果
            # 也存进 components（前端据此标注口径），但 source=etf，下次运行必须
            # 重新尝试 Wind——否则一次失败会把 ETF 权重锁死一整周。
            cache_ok = _components_cache_ok(cached_components, week_key)
            if cache_ok:
                rows = cached_components["rows"]
                mcap = cached_components.get("mcap") or {}
                weight_date = cached_components.get("weight_date") or trade_date
                components_reused = True
                components_from_wind = True
                print(f"{name}：Wind 成份股本周已刷新（{cached_components.get('refreshed_at') or '—'}），"
                      f"沿用上次结果（本周不再调用 Wind）")
                # 权重命中缓存但行业没取到（上次行业调用失败）时补一次：否则会掉到
                # 「免费行业源」分支——标普没有免费源，画像行业分布会一直空白。
                if not industry:
                    try:
                        industry = wind_index_industry(name, weight_date) or {
                            "items": [], "levels": {}, "date": weight_date,
                            "source": "Wind（申万行业分类）· 本周取数失败"}
                    except Exception as e:
                        print(f"⚠️ {name}：行业分布补取失败（{str(e)[:60]}），本周跳过。")
                        industry = {"items": [], "levels": {}, "date": weight_date,
                                    "source": "Wind（申万行业分类）· 本周取数失败"}
            else:
                try:
                    rows, mcap, wd = wind_index_components(name)
                    weight_date = wd or trade_date
                    components_from_wind = bool(rows)
                    if not industry:
                        industry = wind_index_industry(name, weight_date)
                except Exception as e:
                    print(f"⚠️ {name}：Wind 成份股/行业获取失败（{str(e)[:70]}），回退免费权重文件。")
                    rows, mcap = [], {}

        quotes = {}
        market_cap = {}
        val_source = source
        if not rows:
            try:
                if source == "SP":
                    rows, weight_date = fetch_sp_weights(code)
                else:
                    rows, weight_date = (
                        fetch_csi_weights(code)
                    )
                quotes = fetch_stock_quotes([row[0] for row in rows])
            except Exception as e:  # 第三方文件结构变化不应中断整体更新
                print(f"⚠️ {name} 成分股数据抓取失败: {e}")
                if not wind_val:
                    continue
            market_cap = build_market_cap_block(rows, quotes) if quotes else {}
        else:
            # 成份股来自 Wind（目前只有标普走这条）：估值来源标签随之改为 Wind 成份股
            val_source = "WIND"

        # 股息率沿用原口径：按成分股（指数权重）算术加权，不用 Wind 直接给的加权值。
        # Wind 成份股代码是 600000.SH 形式，需转成腾讯行情代码再抓个股行情。
        if rows and not quotes:
            try:
                quotes = fetch_quotes_for_rows(rows)
            except Exception as e:
                print(f"⚠️ {name}：成份股行情抓取失败，股息率留空: {str(e)[:60]}")
                quotes = {}
        # 市值口径统一用腾讯行情，与其它指数保持一致；Wind 的 mcap 只在行情缺失时兜底。
        # 不能直接用 Wind 的「总市值」：它是 A 股股本口径，A+H 公司会明显偏小
        # （如中国移动 Wind 1.54 万亿 vs 腾讯 2.3 万亿），混用后加权市值与其他指数不可比。
        if rows and not market_cap:
            market_cap = (build_market_cap_block(rows, quotes) if quotes
                          else (build_market_cap_from_map(rows, mcap) if mcap else {}))
        # 只算页面要展示的那一项：只展示 PB 的指数不再白算股息率，红利类不再算 PE/PB
        dy_calc, dy_valid = ((None, 0) if not want_dy or not quotes
                             else compute_weighted_dividend_yield(rows, quotes))

        block = None
        # 整块估值都取 Wind 官方加权的指数：中证2000 只覆盖 PB，其余走免费源
        # （见上方 FREE_ONLY_PB_OVERRIDE）。
        if wind_val and name not in FREE_ONLY_PB_OVERRIDE:
            vdate = wind_val.get("date") or trade_date
            # 部分指数（如标普红利低波50）单日快照不给 PE，日频序列里却有值，
            # 此时沿用上一交易日的 PE，避免每天把 PE 写成空
            pe_val = wind_val["pe"]
            if pe_val is None:
                prev_valuation = (all_data.get(name) or {}).get("valuation") or {}
                pe_val = prev_valuation.get("pe_ttm")
            block = {
                "pe_ttm": round(pe_val, 4) if pe_val else None,
                "pb": round(wind_val["pb"], 4) if wind_val["pb"] is not None else None,
                "weight_date": (vdate or "").replace("-", ""),
                "data_date": vdate,
                "component_count": len(rows) or None,
                "source": "Wind 官方加权",
            }
            if want_dy:
                # 个股行情全拿不到时（如美股成份股）才退回 Wind 的官方加权值
                block["dividend_yield"] = dy_calc if dy_calc is not None else (
                    round(wind_val["dy"], 4) if wind_val["dy"] is not None else None)
                block["valid_count"] = dy_valid or len(rows) or None
        if not block:
            block = build_valuation_block(
                rows, quotes, weight_date, val_source,
                exclude_losses=name in PE_EXCLUDE_LOSSES,
                dy_total_weight=name in DY_TOTAL_WEIGHT,
                want_pb=want_pb, want_dy=want_dy)
            if not block:
                continue
            # 中证2000：PB 优先用 Wind 官方加权值覆盖自算值，但要做「点位-PB 一致性」
            # 校验——Wind 接口 2026-11-16 起偶发把 PB 返回成约 1.6 的持续性坏值
            # （正确约 2.2：点位仅跌 3% 而 PB 跌 27%），此时不覆盖、保留自算值。
            if (name in FREE_ONLY_PB_OVERRIDE and want_pb and wind_val
                    and wind_val.get("pb") is not None):
                _wpb = round(wind_val["pb"], 4)
                _use_wind_pb = True
                _obj = all_data.get(name) or {}
                _vals = _obj.get("values") or []
                _dates = _obj.get("dates") or []
                _prev_pb = (_obj.get("valuation") or {}).get("pb")
                if trade_date in _dates and len(_vals) >= 2:
                    _i = _dates.index(trade_date)
                    if _i >= 1 and _vals[_i - 1] and _vals[_i]:
                        _pt_chg = _vals[_i] / _vals[_i - 1] - 1
                        if _prev_pb and _prev_pb > 0:
                            _pb_chg = _wpb / _prev_pb - 1
                            # PB 跌幅比点位跌幅多出 15 个百分点以上 → 判坏值
                            if (_pb_chg - _pt_chg) < -0.15:
                                _use_wind_pb = False
                                print(f"⚠️ {name}：Wind PB {_wpb} 与点位涨跌幅"
                                      f"（{_pt_chg:+.1%}）背离（PB {_pb_chg:+.1%}），"
                                      f"判定坏值，保留自算 {block.get('pb')}")
                if _use_wind_pb:
                    block["pb"] = _wpb
                    block["pb_source"] = "Wind 官方加权"
                    print(f"{name}：PB 改用 Wind 官方加权值 {block['pb']}")

        if not industry:
            try:
                industry = build_industry_block(rows, code, source, weight_date, name)
            except Exception as e:
                print(f"⚠️ {name} 行业分布计算失败: {e}")
                # 写一条本周内的「失败占位」，避免同一天重复跑时反复抓同一个坏接口
                industry = {"items": [], "levels": {}, "date": weight_date,
                            "source": "行业分类取数失败"}

        # 本次新取的行业分布打上刷新周，下周同一周内直接复用
        if industry and industry is not cached_industry:
            industry["refreshed_week"] = week_key
            industry["refreshed_at"] = now_cn().strftime("%Y-%m-%d")

        # 标普本次新取的成份股/市值打上刷新周，同一周内复用（省 Wind 调用）。
        # source 记录这份权重的真实出处：wind=Wind 实时指数权重（可整周复用）；
        # etf=515450 全持仓占比（滞后一个报告期，仅当周展示，下次仍要重试 Wind）。
        components = {}
        if name in WIND_COMPONENT_INDICES and rows:
            components = cached_components if components_reused else {
                "rows": rows,
                "mcap": mcap,
                "weight_date": weight_date,
                "source": "wind" if components_from_wind else "etf",
                "refreshed_week": week_key,
                "refreshed_at": now_cn().strftime("%Y-%m-%d"),
            }

        # 估值反映的是「该指数最新收盘日」的值，但 Wind/官网有时把日期标成当天
        # （当天尚未收盘时更明显，会出现 11-06 对应 11-05 收盘值的情况）。
        # 统一截到点位最后交易日：pepbHistory 是只追加不覆盖的，这类假点一旦写进去
        # 就永久留在历史序列里，稀释估值分位。
        if trade_date and block.get("data_date") and block["data_date"] > trade_date:
            block["data_date"] = trade_date

        result[name] = {"valuation": block, "market_cap": market_cap,
                        "industry": industry, "components": components}
        shown = ([f"PB {block['pb']}"] if "pb" in block else []) + (
            [f"加权股息率 {block['dividend_yield']}%"] if "dividend_yield" in block else [])
        print(
            f"{name} 估值：" + ("｜".join(shown) if shown else "不展示估值指标")
            + f"（{block['source']}，权重日 {block['weight_date']}）"
        )
        if market_cap:
            bucket_text = " / ".join(
                f"{b['name']} {b['count']}只" for b in market_cap["buckets"]
            )
            weighted_text = (f"｜加权 {market_cap['weighted']:.2f} 亿"
                             if market_cap.get("weighted") is not None else "")
            print(f"    市值分布：合计 {market_cap['total']/10000:.2f} 万亿｜"
                  f"算术平均 {market_cap['average']:.2f} 亿{weighted_text}｜{bucket_text}")
        if industry:
            level_keys = list((industry.get("levels") or {}).keys())
            extra = ""
            if level_keys:
                counts = " / ".join(
                    f"{industry['levels'][k]['label']} {len(industry['levels'][k]['items'])} 个"
                    for k in level_keys)
                extra = f"［{counts}］"
            print(f"    行业分布：{industry['standard']}{extra}，"
                  f"共 {len(industry['items'])} 个行业"
                  f"（{industry['items'][0]['name']} {industry['items'][0]['weight']}% 居首）")
    return result


def update_html(file_path):
    print(f"正在处理文件: {file_path}")
    # 文件缺失必须显式报错：以前这里静默 return，会让 Action 显示「成功」但页面
    # 一个字都没更新（例如把网页改过名、却没同步改脚本里的文件名）。
    if not os.path.exists(file_path):
        siblings = sorted(p for p in os.listdir(".") if p.lower().endswith((".html", ".htm")))
        hint = (f"同目录下现有的网页文件：{'、'.join(siblings)}" if siblings
                else "当前目录下没有任何 .html 文件")
        raise FileNotFoundError(
            f"未找到网页文件「{file_path}」（当前目录 {os.getcwd()}；{hint}）。"
            f"请确认仓库里的文件名与 update_html() 的参数一致。")

    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()

    match = re.search(r'let allData = (\{.*?\});', content, re.DOTALL)
    if not match:
        raise ValueError(f"网页「{file_path}」中找不到内嵌数据块 let allData = {{...}};，"
                         f"无法写回数据，请确认文件未被破坏。")
    all_data = json.loads(match.group(1))
    updated_any = False

    # 更新回测「无风险利率」默认值：中债10年期国债最新到期收益率
    # 数据源是中债官网免费接口（不耗 Wind 积分）；该值月度变化极小，
    # 仍按「自然月」缓存：同一月份内重复运行直接沿用上次结果。
    cur_month = now_cn().strftime("%Y-%m")
    rf_matched = re.search(r"let RF_DATE = '([^']*)';", content)
    last_rf_date = rf_matched.group(1) if rf_matched else ""
    if last_rf_date[:7] == cur_month:
        print(f"无风险利率：本月已取值（{last_rf_date}），跳过中债官网查询")
    else:
        rf_val, rf_date = fetch_risk_free_rate()
        if rf_val:
            new_content = re.sub(r'let RF_DEFAULT = [\d.]+;', f'let RF_DEFAULT = {rf_val};', content)
            if new_content != content:
                print(f"回测无风险利率默认值更新为 {rf_val}%（中债国债收益率曲线 {rf_date}）")
                content = new_content
                # allData 替换基于 match 坐标，RF 替换不改变其位置（等宽文本），此处直接重定位更稳妥
                match = re.search(r'let allData = (\{.*?\});', content, re.DOTALL)
                updated_any = True
            else:
                print(f"回测无风险利率默认值保持 {rf_val}%（中债 {rf_date}）")
            # 记录取值日期，供下个月判断是否需要刷新
            stamp = rf_date or now_cn().strftime("%Y-%m-%d")
            before_rf = content
            if rf_matched:  # 已有该行（可能是空值），原位替换
                content = re.sub(r"let RF_DATE = '[^']*';",
                                 lambda _m: f"let RF_DATE = '{stamp}';", content, count=1)
            else:  # 老版本 HTML 没有 RF_DATE，补一行
                content = re.sub(
                    r"let RF_DEFAULT = [\d.]+;",
                    lambda m: f"{m.group(0)}\n        let RF_DATE = '{stamp}';",
                    content, count=1)
            if content != before_rf:
                updated_any = True

    # 先批量取一次全部 ETF 行情，避免逐只请求被限流
    batch_quotes = fetch_etf_quotes_batch_sina()
    etf_missing = []   # 本轮未取到有效价的 ETF，循环结束后合并成一条提示

    for item in INDEX_CONFIG:
        code, name, source = item["code"], item["name"], item["source"]
        if name not in all_data: continue
            
        dates, values = all_data[name]["dates"], all_data[name]["values"]
        last_saved_date = max(dates) if dates else None
        recent_data = {}
        sp_corrected = False  # 标普 Wind 末点/失效标记是否改动（改动则必须写回）
        # 点位来源：配了 wind_code 的指数（中证系）全部走 Wind 官方日线。
        # 中证官网 index-perf 要 T+1 上午才补前一日，Wind 收盘当晚就有；两边数值一致
        # （实测 H00922 2026-11-11：Wind 12046.6777 / 官网 12046.68），所以统一点位居 Wind，
        # 页面不会再出现「一半 D 日、一半 D-1 日」。取不到就保留旧值，等下次运行补齐。
        wind_point_code = item.get("wind_code")
        try:
            if wind_point_code:
                # 首跑（本地还没有该指数序列）时的起点：中证/国证指数从 2015-01-01 起
                # 全量；Wind 独有指数按各自 first_date / WINDIDX_FIRST_DATE。
                first_date = item.get("first_date") or (
                    "2015-01-01" if source in ("CSI", "CNI") else WINDIDX_FIRST_DATE)
                begin = ((datetime.strptime(last_saved_date, "%Y-%m-%d")
                          - timedelta(days=10)).strftime("%Y-%m-%d")
                         if last_saved_date else first_date)
                data = wind_index_kline(wind_point_code, begin, now_cn().strftime("%Y-%m-%d"))
                recent_data = {d: round(float(v), 2) for d, v in data.items()
                               if not last_saved_date or d >= last_saved_date}
                if recent_data:
                    print(f"{name}：Wind 日线取到 {len(recent_data)} 个交易日，"
                          f"最新 {max(recent_data)} / {recent_data[max(recent_data)]:.2f}")
            elif source == "SP":
                # 只认 Wind 官方日频（标普红利低波50 → SPCLLHCT.SPI，从 WIND_CODES 取）。
                # 早先版本在 Wind 不可用时用跟踪 ETF 累计净值推算点位、再靠 ypingcn 的
                # 周频官方点位校正漂移；推算误差随交易日累积，已按要求移除：
                # 取不到就保留上一交易日收盘，等下次运行补齐。
                # 失败信息写进 sp_official_error，前端在指数页顶部提示「本轮未更新」。
                try:
                    if not wind_configured():
                        raise RuntimeError("未配置 WIND_API_KEY")
                    begin = ((datetime.strptime(last_saved_date, "%Y-%m-%d")
                              - timedelta(days=5)).strftime("%Y-%m-%d")
                             if last_saved_date else "2015-01-01")
                    data = wind_index_kline(WIND_CODES.get(name), begin, now_cn().strftime("%Y-%m-%d"))
                except Exception as e:
                    data = {}
                    err_today = now_cn().strftime("%Y-%m-%d")
                    prev_err = all_data[name].get("sp_official_error")
                    if not prev_err or prev_err.get("date") != err_today:
                        all_data[name]["sp_official_error"] = {"date": err_today,
                                                               "msg": str(e)[:200]}
                        updated_any = True
                    print(f"⚠️ 标普指数 Wind 官方接口失败，保留本地数据: {e}")
                if data:
                    recent_data = {d: round(v, 2) for d, v in data.items()
                                   if not last_saved_date or d >= last_saved_date}
                    newest = max(data)
                    print(f"标普指数：Wind 官方日频取到 {len(recent_data)} 个交易日，"
                          f"最新 {newest} / {data[newest]:.2f}")
                    if all_data[name].get("sp_official_end") != newest:
                        all_data[name]["sp_official_end"] = newest
                        sp_corrected = True
                    # 恢复后自动清除失效标记
                    if all_data[name].pop("sp_official_error", None) is not None:
                        sp_corrected = True
                        print("标普指数：Wind 官方接口已恢复，失效标记已清除。")
                else:
                    print("标普指数：Wind 官方接口未返回数据。")
            elif source == "US":
                # 美股指数（如纳斯达克100）：腾讯行情日 K（免费，隔夜就有收盘）
                recent_data = fetch_us_history(code, last_saved_date)
            elif source == "WINDIDX":
                # Wind 官方指数日线直取（如万得微盘股日频等权 8841431.WI）：只认 Wind，
                # 没有免费源也没有可推算的代理标的，取不到就保留旧数据等下次运行。
                # 回看 10 天而不是从末点开始：Wind 的收盘值偶有盘中未定稿、次日修正，
                # 这段重叠窗口会把最近几天重新覆盖一遍，避免把坏值永久留在文件里。
                first_date = item.get("first_date") or WINDIDX_FIRST_DATE
                begin = ((datetime.strptime(last_saved_date, "%Y-%m-%d")
                          - timedelta(days=10)).strftime("%Y-%m-%d")
                         if last_saved_date else first_date)
                data = wind_index_kline(code, begin, now_cn().strftime("%Y-%m-%d"))
                recent_data = {d: round(float(v), 2) for d, v in data.items()
                               if not last_saved_date or d >= last_saved_date}
            elif source == "WIND":  # 万得微盘股指数，只认 Wind 官方日频
                # 早先版本在 Wind 不可用时用同花顺 / 东财「微盘股」板块指数倒推点位
                # （以官方最后一天为固定锚点外推），误差随交易日累积，已按要求移除：
                # 取不到就保留上一交易日收盘。历史遗留的 wind_anchor 字段顺手清掉。
                all_data[name].pop("wind_anchor", None)
                recent_data = fetch_wind_history(code, last_saved_date)
        except Exception as e:
            print(f"⚠️ {name}（{code}）历史数据抓取失败，保留本地数据: {e}")
        if not recent_data:
            # 抓取失败或数据源尚未发布最新数据：明示保留旧数据，下次运行会自动补齐
            #（增量窗口为已保存日期前 14 天，缺的日子下次成功抓取时自动回补）
            print(f"⚠️ {name}（{code}）本次未获取到任何新数据，点位仍停留在 {last_saved_date}。")
        index_updated = False
        if source == "SP":
            # 标普即使没带来新点位（如周末运行），只要末点或失效标记变了
            # （Wind 末点前移、失败标记写入/清除），就必须写回，
            # 否则会被「无变化不写回」机制丢弃，导致末点或告警永久不同步
            index_updated = sp_corrected
        
        if recent_data:
            for d_str, price in sorted(recent_data.items(), key=lambda x: x[0]):
                if d_str in dates:
                    idx = dates.index(d_str)
                    if abs(values[idx] - price) > 0.001:
                        values[idx] = price
                        index_updated = True
                else:
                    dates.append(d_str)
                    values.append(price)
                    index_updated = True
        
        # 强制检查：如果派生数据长度与日期长度不符，或者字段缺失，触发重新计算
        # 强制检查：如果标量派生数据缺失，触发重新计算
        #（序列字段已不内嵌 HTML，无需再检查其长度）
        if (
            index_updated
            or "regression_start_index" not in all_data[name]
            or all_data[name].get("regression_window_years") != 10
            or "median_drawdown_days" not in all_data[name]
            or "median_repair_days" not in all_data[name]
            or "current_drawdown_days" not in all_data[name]
            or "current_repair_days" not in all_data[name]
        ):
            combined = sorted(zip(dates, values), key=lambda x: x[0])
            all_data[name]["dates"] = [x[0] for x in combined]
            all_data[name]["values"] = [x[1] for x in combined]
            
            print(f"正在为 {name} 重新计算所有图表指标...")
            update_index_calculations(all_data[name])
            updated_any = True

        # 价格指数（不含股息）历史数据：画像「各年度收益」图的新增系列。
        # Wind 优先（与全收益点位同源、同时点），取不到回退免费源；标普只 Wind、
        # 智选高股息只免费源（Wind 无价格 K 线）。首跑回填全历史；之后增量覆盖最近 10 天。
        if name in PRICE_INDEX_CONFIG:
            cur_dates = all_data[name].get("dates") or []
            old_prices = all_data[name].get(PRICE_FIELD)
            merged = {}
            price_last = None
            if isinstance(old_prices, list):
                for i, d in enumerate(cur_dates):
                    if i < len(old_prices) and old_prices[i] is not None:
                        merged[d] = old_prices[i]
                        price_last = d
            try:
                price_map = fetch_price_index_history(name, price_last)
            except Exception as e:
                price_map = {}
                print(f"⚠️ {name} 价格指数历史抓取失败，保留本地数据: {e}")
            if price_map:
                for d, v in price_map.items():
                    merged[d] = round(float(v), 2)
                new_prices = [merged.get(d) for d in cur_dates]
                # 前向填充：个别免费源缺值（如 932305 的年末日、Wind 与官网交易日历
                # 差异）用前一日收盘补齐，避免「各年度收益」里对应年份被跳过。
                last_p = None
                for _i, _v in enumerate(new_prices):
                    if _v is not None:
                        last_p = _v
                    new_prices[_i] = last_p
                if new_prices != old_prices:
                    all_data[name][PRICE_FIELD] = new_prices
                    updated_any = True
                    non_null = [v for v in new_prices if v is not None]
                    print(f"{name}：价格指数序列已同步（{len(non_null)} 个交易日，"
                          f"末点 {cur_dates[-1] if non_null else '—'}）")

        # 万得微盘股指数：每日同步 PB 与市值中位数（同日覆盖）
        if source == "WIND":
            # Wind 可用时取官方加权 PB 与成份股总市值中位数；不可用时回退
            # 全市场「市值最小 400 只」自算（官方值截至 2026-11-05，之后为自算口径）。
            # 868008 的点位（get_index_kline）T+1 滞后发布，但官方 PB 当日收盘就有：
            # 估值目标日取「点位末日」与「Wind 最新 PB 日」的较晚者，避免 PB /
            # 拥挤度 / 估值水位被点位滞后拖累晚一天（点位本身仍按 Wind 发布时点补）。
            micro_last = all_data[name]["dates"][-1]
            micro_trade_date = wind_latest_pb_date("868008.WI", micro_last)
            if micro_trade_date != micro_last:
                print(f"微盘估值：点位末日在 {micro_last}，PB 已更新至 {micro_trade_date}，"
                      f"估值按 {micro_trade_date} 写入（点位稍后由 Wind 补齐）")
            if _apply_micro_daily(all_data[name], micro_trade_date):
                updated_any = True
            try:
                if update_micro_exec_inc(all_data[name], micro_trade_date):
                    updated_any = True
            except Exception as e:
                print(f"⚠️ 微盘高管增持统计失败: {e}")


        # 同步对应 ETF 的最新收盘价，并重算「各回撤分位线 -> ETF 价格」的换算结果
        etf_cfg = ETF_CONFIG.get(name)
        if etf_cfg:
            etf_metas = etf_metas_of(etf_cfg)
            prev_etfs = all_data[name].get("etfs") or []
            if not prev_etfs and all_data[name].get("etf"):
                prev_etfs = [all_data[name]["etf"]]
            prev_by_code = {str(b.get("code")): b for b in prev_etfs if b}
            prev_trs = all_data[name].get("trackings") or {}
            if not prev_trs and all_data[name].get("tracking"):
                prev_trs = {str(all_data[name]["tracking"].get("fund_code")): all_data[name]["tracking"]}

            new_blocks = []
            new_trackings = {}
            for etf_meta in etf_metas:
                code = etf_meta["code"]
                prev_b = prev_by_code.get(code)
                quote = fetch_etf_quote(etf_meta, batch_quotes)
                block = build_etf_block(all_data[name], etf_meta, quote) if quote.get("price") else {}
                if block and not _etf_block_same(block, prev_b):
                    new_blocks.append(block)
                    updated_any = True
                    print(
                        f"{name} ↔ {code} 现价 {block['price']}"
                        f"（{block.get('price_date')}）：分位线对应价格已同步"
                    )
                else:
                    if block or prev_b:
                        new_blocks.append(prev_b or block)
                    if not block:
                        etf_missing.append(f"{name}({code})")

                # 同步「ETF 收益 vs 全收益指数收益」的跟踪对比数据（来源：天天基金）
                prev_tr = prev_trs.get(code) or {}
                try:
                    tr_src = dict(all_data[name])
                    tr_src["tracking"] = prev_tr
                    tracking = build_tracking_block(tr_src, etf_meta)
                except Exception as e:  # 第三方页面结构变化不应中断整体更新
                    print(f"⚠️ {name} 跟踪对比数据计算失败: {e}")
                    tracking = {}
                if tracking and _tracking_changed(prev_tr, tracking):
                    new_trackings[code] = tracking
                    updated_any = True
                    hit = [p for p in tracking["periods"] if p["diff"] is not None]
                    latest_year = tracking["years"][0] if tracking["years"] else None
                    extra = (
                        f"｜{latest_year['year']}年 基金 {latest_year['fund']}% vs 指数 {latest_year['index']}%"
                        if latest_year and latest_year["fund"] is not None
                        else ""
                    )
                    print(f"{name}[{code}] 跟踪数据已同步（{len(hit)} 个阶段 / {len(tracking['years'])} 个年度）{extra}")
                elif prev_tr:
                    new_trackings[code] = prev_tr

            if new_blocks:
                if "etfs" not in all_data[name]:
                    updated_any = True  # 首次迁移到多 ETF 结构时需落盘
                all_data[name]["etfs"] = new_blocks
                all_data[name]["etf"] = new_blocks[0]
            if new_trackings:
                if "trackings" not in all_data[name]:
                    updated_any = True
                all_data[name]["trackings"] = new_trackings
                primary_code = etf_metas[0]["code"]
                if primary_code in new_trackings:
                    all_data[name]["tracking"] = new_trackings[primary_code]

    if etf_missing:
        print(f"⚠️ 本轮有 {len(etf_missing)} 只 ETF 未取到有效报价（盘前运行或接口异常），"
              f"已保留上一次价格：{'、'.join(etf_missing)}")

    # 指数估值（成分股权重加权）：PE-TTM / PB / 加权股息率，以及市值分布 / 行业分布
    pepb_history = load_pepb_history(content)  # 从 HTML 内嵌块加载历史序列
    history_changed = False

    # 瘦身：pepbHistory 只服务于「中证2000 PB 历史」（微盘拥挤度比值图）及其估值分位。
    # 其余红利类指数已改为「仅股息率」，不再产生 PE/PB，历史键属遗留冗余，清理后不再维护。
    _pepb_keep = {_history_sheet_name(n) for n in FREE_ONLY_INDICES}
    _pepb_dropped = [k for k in pepb_history if k not in _pepb_keep]
    if _pepb_dropped:
        pepb_history = {k: v for k, v in pepb_history.items() if k in _pepb_keep}
        history_changed = True
        print(f"pepbHistory 清理冗余键：{'、'.join(sorted(_pepb_dropped))}")

    # 自愈：剔除历史序列里晚于「该指数最新点位日」的脏点。当天尚未收盘时，Wind 会把
    # 上一笔成交标成当天日期；pepbHistory 只追加不覆盖，不清掉就会永久留着一个与
    # 前一日完全相同的平点，稀释估值分位（比价图也会多算一天）。
    for _name, _obj in all_data.items():
        _h = pepb_history.get(_history_sheet_name(_name))
        _last_pt = (_obj.get("dates") or [""])[-1]
        if not _h or not _h.get("dates") or not _last_pt:
            continue
        if len(_h.get("pe") or []) != len(_h["dates"]) or len(_h.get("pb") or []) != len(_h["dates"]):
            continue   # 序列长度不一致说明数据已损坏，跳过而不是继续裁
        _keep = [i for i, d in enumerate(_h["dates"]) if d <= _last_pt]
        if len(_keep) != len(_h["dates"]) and _keep:
            _n = len(_h["dates"]) - len(_keep)
            _h["dates"] = [_h["dates"][i] for i in _keep]
            _h["pe"] = [_h["pe"][i] for i in _keep]
            _h["pb"] = [_h["pb"][i] for i in _keep]
            history_changed = True
            print(f"{_name}：历史序列剔除 {_n} 个晚于点位末日的脏点（> {_last_pt}）")

    # 免费数据源指数（中证2000）：中证官网没有历史 PE/PB，估值分位与微盘拥挤度比值
    # 都需要一段历史。首次纳入工具时用 Wind 一次性补齐为「日频」（约 780 个交易日，
    # 约 8 次调用），之后每天追加，日常运行不再调用 Wind。
    # 阈值取 600：中证2000 2023-08 发布至今约 780 个交易日，补齐后必然超过它；
    # 只有历史被清空、或首次运行时 Wind 不可用导致没补成功，才会再次触发。
    FREE_ONLY_HISTORY_MIN = 600
    for _name in FREE_ONLY_INDICES:
        _key = _history_sheet_name(_name)
        _cached = pepb_history.get(_key) or {}
        if len(_cached.get("dates") or []) >= FREE_ONLY_HISTORY_MIN:
            continue
        _seed = seed_pepb_history_from_wind(
            _name, ((all_data.get(_name) or {}).get("dates") or ["2015-01-01"])[0])
        if _seed:
            _pe = dict(zip(_seed["dates"], _seed["pe"]))
            _pb = dict(zip(_seed["dates"], _seed["pb"]))
            for _d, _pev, _pbv in zip(_cached.get("dates") or [],
                                      _cached.get("pe") or [],
                                      _cached.get("pb") or []):
                _pe[_d], _pb[_d] = _pev, _pbv      # 已有（较新）的自算值优先
            _alld = sorted(_pe)
            pepb_history[_key] = {"dates": _alld,
                                  "pe": [_pe[d] for d in _alld],
                                  "pb": [_pb[d] for d in _alld]}
            history_changed = True

    for name, blocks in fetch_index_metrics(all_data).items():
        if name not in all_data:
            continue
        block = blocks["valuation"]

        cur_pe, cur_pb = block.get("pe_ttm"), block.get("pb")

        # 先把当日估值写进内嵌历史序列（同日期数值有变则纠正），再算分位。
        # 顺序很重要：反过来的话，当天重复运行会拿「当天第一次抓到的旧值」当样本，
        # 分位与估值表展示的收盘口径就对不上。
        if block.get("data_date") and (cur_pe is not None or cur_pb is not None):
            _write_ok = True
            # 中证2000 的 PB/PE 走 Wind，偶发单日坏点（突变 >25%）跳过写入，
            # 避免历史序列被顶出假尖峰（比值图只依赖 PB，PE 坏点同样影响分位）。
            if name in FREE_ONLY_INDICES:
                _h = pepb_history.get(_history_sheet_name(name)) or {}
                _last_pb = (_h.get("pb") or [None])[-1] if _h.get("pb") else None
                _last_pe = (_h.get("pe") or [None])[-1] if _h.get("pe") else None
                _spike = (
                    (_last_pb and cur_pb and _last_pb > 0
                     and abs(cur_pb - _last_pb) / _last_pb > 0.25)
                    or (_last_pe and cur_pe and _last_pe > 0
                        and abs(cur_pe - _last_pe) / _last_pe > 0.25)
                )
                if _spike:
                    _write_ok = False
                    print(f"⚠️ {name}：PB/PE 相对上一交易日突变"
                          f"（PB {_last_pb} → {cur_pb}，PE {_last_pe} → {cur_pe}），"
                          f"判定为坏点，本次跳过写入")
            if _write_ok and append_history_entry(pepb_history, name, block["data_date"],
                                                  cur_pe, cur_pb):
                history_changed = True
                print(f"{name} 已写入/纠正 {block['data_date']} 估值至内嵌历史序列")
            # 免费源指数只写当天一行，手动触发的 Action 会漏掉中间交易日，
            # 让「微盘 PB / 中证2000 PB」比值图出现断点——用序列补齐最近一段。
            if name in FREE_ONLY_INDICES:
                if backfill_free_only_pepb(pepb_history, name, block["data_date"]):
                    history_changed = True

        # 近10年估值分位：当前整体法 PE/PB 在内嵌历史序列中的位置
        # （只对页面展示的指标算；红利类不再有 PE/PB，自然也不写分位）
        hist = pepb_history.get(_history_sheet_name(name)) or {}
        if hist.get("dates"):
            if cur_pe is not None:
                block["pe_percentile_10y"] = percentile_in_10y(
                    hist["dates"], hist["pe"], cur_pe)
            if cur_pb is not None:
                block["pb_percentile_10y"] = percentile_in_10y(
                    hist["dates"], hist["pb"], cur_pb)

        previous_valuation = all_data[name].get("valuation") or {}
        # 只比较实质字段，忽略每次都会变的 updated_at，避免无意义的提交
        if (
            previous_valuation.get("pe_ttm") != block.get("pe_ttm")
            or previous_valuation.get("pb") != block.get("pb")
            or previous_valuation.get("dividend_yield") != block.get("dividend_yield")
            or previous_valuation.get("weight_date") != block["weight_date"]
            or previous_valuation.get("source") != block["source"]
            or previous_valuation.get("data_date") != block["data_date"]
            or previous_valuation.get("pe_percentile_10y") != block.get("pe_percentile_10y")
            or previous_valuation.get("pb_percentile_10y") != block.get("pb_percentile_10y")
            or previous_valuation.get("valid_count") != block.get("valid_count")
        ):
            all_data[name]["valuation"] = block
            updated_any = True

        # 成分股画像：市值分布 + 行业分布 + 标普成份股周缓存
        profile = {
            "market_cap": blocks.get("market_cap") or {},
            "industry": blocks.get("industry") or {},
        }
        if blocks.get("components"):
            profile["components"] = blocks["components"]
        if blocks.get("market_cap") or blocks.get("industry") or blocks.get("components"):
            previous_profile = all_data[name].get("profile") or {}
            if (
                previous_profile.get("market_cap") != profile["market_cap"]
                or previous_profile.get("industry") != profile["industry"]
                or previous_profile.get("components") != profile.get("components")
            ):
                all_data[name]["profile"] = profile
                updated_any = True

    if updated_any or history_changed:
        if updated_any:
            new_json = json.dumps(all_data, ensure_ascii=False, separators=(",", ":"))
            # 用完整匹配段替换，避免 JSON 子串与正文其他文本重复时误替换
            content = content[:match.start()] + f"let allData = {new_json};" + content[match.end():]
        if history_changed:
            hist_match = re.search(r'const pepbHistory = \{.*?\};', content, re.DOTALL)
            if hist_match:
                content = (content[:hist_match.start()] + dump_pepb_history(pepb_history)
                           + content[hist_match.end():])
            else:
                print("⚠️ HTML 中未找到 pepbHistory 块，历史序列未写回")
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(content)
        # 数据时效汇总：比值图取「微盘 PB ∩ 中证2000 PB」的交集，
        # 任一序列停更图就停在较早那天。这里把四条末日期直接打出来便于比对。
        _md = all_data.get("万得微盘股指数") or {}
        _mb = (_md.get("pb_daily") or {}).get("dates") or []
        _mp = _md.get("dates") or []
        _c2 = all_data.get("中证2000全收益") or {}
        _c2p = _c2.get("dates") or []
        _c2h = (pepb_history.get("中证2000") or {}).get("dates") or []
        print("📅 数据时效汇总（排查「图停在某天」用）：")
        print(f"   微盘点位末日 {_mp[-1] if _mp else '—'} ｜ 微盘 PB 末日 {_mb[-1] if _mb else '—'}")
        print(f"   中证2000 点位末日 {_c2p[-1] if _c2p else '—'} ｜ 中证2000 PB 末日 {_c2h[-1] if _c2h else '—'}")
        print("   ↑ 比值图取两列 PB 的交集，任一停更，图就停在较早的那天")
        print("🎉 所有指数及图表指标已成功同步更新。")
    else:
        print("ℹ️ 所有数据及指标已是最新。")
    wind_usage_report()
    wind_failures_report()

def main(html_file="指数分析工具.html"):
    """跑一轮完整更新；若有 Wind 瞬时故障就等一会儿自动补抓一轮（最多一次）。"""
    if os.environ.get(WIND_AUTO_RETRY_ENV) == "1":
        print("\n" + "=" * 64)
        print("🔁 自动补抓轮：上一轮有 Wind 瞬时故障，本轮重新取一遍缺失数据")
        print("=" * 64)
    try:
        update_html(html_file)
    except Exception:
        # 任何未被兜住的异常：先把本轮已发生的 Wind 失败打出来（正常路径由
        # update_html 结尾统一打印），再原样抛出，保证 Actions 能正确标红。
        wind_failures_report()
        raise

    # 自动补抓：本轮存在「瞬时故障」导致的缺失、且 Wind 通道仍可用时，等一会儿再整体
    # 跑一轮（最多一次）。这样偶发抖动不用人工再点一次 Run workflow。
    # 写回逻辑是增量的，补抓只会把缺的那几天补上，不会重复拉历史。
    if (wind_has_retryable_failure() and wind_configured()
            and os.environ.get(WIND_AUTO_RETRY_ENV) != "1"):
        print(f"\n⏳ 本轮有 {len(_WIND_FAILURES)} 处 Wind 瞬时故障，"
              f"等 {WIND_AUTO_RETRY_DELAY}s 后自动补抓一轮（仅补一次）…")
        sys.stdout.flush()
        time.sleep(WIND_AUTO_RETRY_DELAY)
        env = dict(os.environ, **{WIND_AUTO_RETRY_ENV: "1"})
        os.execve(sys.executable,
                  [sys.executable, "-u", os.path.abspath(__file__)], env)


if __name__ == "__main__":
    main()
