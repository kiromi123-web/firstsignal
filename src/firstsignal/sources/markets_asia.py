"""HK + A-share official disclosure feeds: HKEXnews and cninfo (巨潮资讯, CSRC-designated disclosure site).

Both are statutory public disclosures fetched from the endpoints their own websites use, at a polite
rate (a handful of requests per hour). No login, no anti-bot bypass.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..models import RawItem
from ._http import aware, make_client
from .base import Source, register

HKT = timezone(timedelta(hours=8))

# HKEX headline category (text inside [...]) → our category
HK_CATEGORY = [
    (r"Inside Information", "内幕消息"), (r"Profit Warning", "业绩预告"), (r"Positive Profit Alert", "业绩预告"),
    (r"Final Results|Interim Results|Quarterly Results|Annual Results", "业绩财报"),
    (r"Trading Halt|Suspension", "停复牌"), (r"Resumption", "停复牌"),
    (r"Very Substantial|Major Transaction|Reverse Takeover|Takeovers Code|Privati[sz]ation|Offer",
     "并购重组"),
    (r"Discloseable Transaction|Connected Transaction", "重大交易"),
    (r"Placing|Issue of Shares|Rights Issue|Open Offer|Subscription", "增发配售"),
    (r"Winding|Liquidation|Insolvency|Restructuring", "破产重整"),
    (r"Trading Update|Business Update", "经营更新"),
    (r"Change in Directors|Change in Chief Executive|Change of Auditor", "高管变动"),
    (r"New Listing|Formal Notice|Prospectus", "IPO"),
]
HK_SKIP = re.compile(r"Share Buyback|Next Day Disclosure|Monthly Return|Proxy Form|Documents on Display|"
                     r"Net Asset Value|List of Directors|Notice of (EGM|AGM|SGM)|Closure of Books|"
                     r"Overseas Regulatory Announcement|Results of (EGM|AGM|SGM)|Circulars?$|"
                     r"Dividend or Distribution|Share Scheme|dealing disclosures|Constitutional Documents", re.I)
HK_SKIP_TITLE = re.compile(r"Delay in (the )?Despatch|Further Delay|Postponement of (the )?Despatch|"
                           r"Supplemental Announcement|Clarification Announcement$|Change of Company Secretary", re.I)


def _hk_category(cat: str) -> str | None:
    for pat, label in HK_CATEGORY:
        if re.search(pat, cat, re.I):
            return label
    return None


@register
class HKEXNewsSource(Source):
    """港交所披露易 最新上市公司公告（已过滤回购日报等例行公告）"""

    name = "hkex_news"
    layer = "fact"
    board = "stocks"
    URL = "https://www1.hkexnews.hk/ncms/json/eds/lcisehk1relsde_1.json"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.only_categorized: bool = bool(cfg.get("only_categorized", True))
        self.client = make_client(client, timeout=30.0)

    def fetch(self, since: datetime) -> list[RawItem]:
        resp = self.client.get(self.URL)
        resp.raise_for_status()
        cutoff, out = aware(since), []
        for n in resp.json().get("newsInfoLst", []):
            cat = (n.get("lTxt") or "").split(" - ", 1)[-1].strip("[] ")
            if HK_SKIP.search(cat) or HK_SKIP_TITLE.search(n.get("title") or ""):
                continue  # procedural notices (circular delays, supplements) are not events
            label = _hk_category(cat)
            if self.only_categorized and not label:
                continue
            try:
                ts = datetime.strptime(n["relTime"], "%d/%m/%Y %H:%M").replace(tzinfo=HKT)
            except (KeyError, ValueError):
                continue
            if ts < cutoff:
                continue
            stocks = n.get("stock") or [{}]
            code, sname = stocks[0].get("sc", ""), stocks[0].get("sn", "")
            out.append(RawItem(
                source=self.name, layer=self.layer, external_id=str(n["newsId"]),
                url="https://www1.hkexnews.hk" + n.get("webPath", ""),
                title=f"{sname}（{code}.HK）{cat}：{(n.get('title') or '').strip().title()}"[:240],
                text=n.get("title") or "", author=sname, published_at=ts,
                metrics={"entity": f"HK:{code}", "ticker": code, "market": "HK", "hk_category": cat,
                         "category_hint": label or ""},
            ))
        return out


CN_IMPORTANT = re.compile(
    r"业绩预告|业绩预增|业绩预减|预亏|扭亏|业绩快报|重大资产重组|资产重组|重组|收购|并购|要约|停牌|复牌|"
    r"立案|行政处罚|处罚决定|问询函|监管函|警示函|纪律处分|中标|重大合同|战略合作|框架协议|回购|增持|减持|"
    r"股权激励|退市|风险警示|\*ST|破产|重整|重大诉讼|仲裁|向特定对象发行|非公开发行|定增|控制权|实际控制人|"
    r"控股股东变更|异常波动|严重异常|澄清|高级管理人员辞职|董事长辞职|总经理辞职|签订.*协议|投资.*项目")
CN_ROUTINE = re.compile(r"董事会决议|监事会决议|法律意见|独立董事|核查意见|保荐|审计报告|议事规则|管理制度|"
                        r"公司章程|股东大会(通知|决议)|会议资料|英文版|摘要$|更正|补充公告|进展公告|提示性公告|"
                        r"回购.*(进展|实施结果)|担保.*进展|自查报告|会计师|评估报告")
CN_CATEGORY = [
    (r"业绩预告|业绩预增|业绩预减|预亏|扭亏|业绩快报", "业绩预告"), (r"停牌|复牌", "停复牌"),
    (r"立案|处罚|问询函|监管函|警示函|纪律处分", "监管处罚"), (r"重组|收购|并购|要约|控制权|实际控制人|控股股东变更", "并购重组"),
    (r"中标|重大合同|战略合作|框架协议|签订.*协议|投资.*项目", "重大合同"), (r"退市|风险警示|\*ST|破产|重整", "退市风险"),
    (r"增持|回购", "增持回购"), (r"减持", "减持"), (r"异常波动|严重异常|澄清", "股价异动"),
    (r"向特定对象发行|非公开发行|定增", "增发配售"), (r"股权激励", "股权激励"), (r"辞职", "高管变动"),
    (r"诉讼|仲裁", "诉讼仲裁"),
]


@register
class CninfoSource(Source):
    """巨潮资讯 沪深 A 股最新公告（证监会指定披露网站，仅保留重大事项）"""

    name = "cninfo"
    layer = "fact"
    board = "stocks"
    URL = "http://www.cninfo.com.cn/new/hisAnnouncement/query"

    def __init__(self, config: dict[str, Any] | None = None, client: httpx.Client | None = None):
        cfg = config or {}
        self.columns: list[str] = cfg.get("columns", ["sse", "szse"])
        self.pages: int = int(cfg.get("pages", 4))
        self.client = make_client(client, timeout=30.0)

    def fetch(self, since: datetime) -> list[RawItem]:
        now = datetime.now(timezone.utc)
        out: list[RawItem] = []
        for col in self.columns:
            for page in range(1, self.pages + 1):
                resp = self.client.post(self.URL, data={"pageNum": page, "pageSize": 30, "column": col,
                                                        "tabName": "fulltext", "isHLtitle": "true"})
                resp.raise_for_status()
                anns = resp.json().get("announcements") or []
                for a in anns:
                    title = re.sub(r"<[^>]+>", "", a.get("announcementTitle") or "")
                    if not CN_IMPORTANT.search(title) or CN_ROUTINE.search(title):
                        continue
                    cat = next((lab for pat, lab in CN_CATEGORY if re.search(pat, title)), "")
                    # announcementTime is a date (midnight CST): use first-seen time instead (upsert keeps it).
                    ts = datetime.fromtimestamp(a["announcementTime"] / 1000, tz=timezone.utc)
                    if ts < aware(since) - timedelta(days=1):
                        continue
                    code = a.get("secCode", "")
                    out.append(RawItem(
                        source=self.name, layer=self.layer, external_id=str(a["announcementId"]),
                        url=f"http://www.cninfo.com.cn/new/disclosure/detail?stockCode={code}"
                            f"&announcementId={a['announcementId']}&orgId={a.get('orgId', '')}",
                        title=f"{a.get('secName', '')}（{code}）{title.split('：', 1)[-1]}"[:240],
                        text=title, author=a.get("secName"), published_at=min(now, max(ts, now - timedelta(hours=1))),
                        metrics={"entity": f"CN:{code}", "ticker": code, "market": "CN", "category_hint": cat,
                                 "pdf": "http://static.cninfo.com.cn/" + (a.get("adjunctUrl") or "")},
                    ))
                if len(anns) < 30:
                    break
        return out
