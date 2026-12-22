from .base import REGISTRY, Source, SourceSkipped, get_source, register
from . import github, hackernews, policy_watch, reddit, rss, x  # noqa: F401  (register sources)
from . import appstore, huggingface, linuxdo, metaads, producthunt, v2ex  # noqa: F401
from . import brave, cn_hot, crypto, global_news, market_quotes, reddit_apify, reddit_arctic, markets_asia, markets_us, news_feeds, trustmrr, zhihu  # noqa: F401
from . import polymarket  # noqa: F401
from . import github_trending  # noqa: F401

__all__ = ["REGISTRY", "Source", "SourceSkipped", "get_source", "register"]
