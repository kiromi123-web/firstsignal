# FirstSignal

**谁先说的？传到哪了？这个差你能不能赚？**

[English](README.md)

FirstSignal 是一个带 Web 看板的开源情报雷达。它采集一手信息源（Hacker News、GitHub、官方政策页、
Product Hunt、Hugging Face、Reddit、X、RSS、国内热榜、美港 A 股公告、Polymarket、Telegram / YouTube 频道……），
把讨论同一件事的内容聚成一个 *事件*，记录 **谁最先说**、**传播到哪一层**，再用 *透镜（Lens）* 打分。
默认透镜 `barrier_gap` 专找：海外已经在赚钱或正在被热议、但国内用户难以直接触达的东西——可以被"搭桥"的信息差。

看板板块：科技应用、国内热点、股票、加密，以及按关键词自建的板块。另有：事件详情（打分明细、扩散时间线）、
政策页 diff、博主跟踪（X / Truth Social / Telegram / YouTube）、科技线索的本周精选和项目跟进、可选的「问问 AI」对话面板。

股票和加密板块只做事件情报，不构成任何投资建议。

## 本地运行

需要 Python 3.11+。

```bash
git clone <本仓库> firstsignal && cd firstsignal
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp firstsignal.example.yaml firstsignal.yaml     # 信源、阈值、推送
cp .env.example .env                             # 可选密钥，见下文
set -a; . ./.env; set +a                         # 或用别的方式导出环境变量
firstsignal serve --host 127.0.0.1 --port 8000 --config firstsignal.yaml --interval 3600
```

打开 http://127.0.0.1:8000，点 **立即扫描**（或等定时扫描）。一个 key 都不配也能启动，免 key 的信源会先把看板填起来
（Hacker News、GitHub、政策页、Hugging Face、Product Hunt 公开 feed、App Store、V2EX、RSS、国内热榜、公告、Polymarket、Google News……）。

不用 Web 界面时：

```bash
firstsignal sources                    # 哪些信源可用 / 已启用 / 被跳过及原因
firstsignal run --since 48h --dry-run  # 只打印卡片，不保存
firstsignal run --since 48h            # 保存并推送
firstsignal cards --today
firstsignal review                     # 到期需要复盘的卡片
```

Docker：`docker compose up -d`，8000 端口（`FS_PORT` 可改），挂载 `./firstsignal.yaml` 和 `./data`，有 `.env` 就读取，
每 `FS_INTERVAL` 秒扫描一次。

测试：`pytest`。前端模块检查（需要 Node）：
`node --experimental-vm-modules scripts/check_frontend.mjs src/firstsignal/web/static/js`。

## 环境变量

完整列表和说明见 [`.env.example`](.env.example)，全部可选。

| 变量 | 用途 |
| --- | --- |
| `FS_CONFIG`、`FS_DB`、`FS_INTERVAL`、`FS_SINCE` | 配置文件、SQLite 路径、扫描间隔、回看窗口 |
| `FS_AUTH_USER`、`FS_AUTH_PASS` | 整站 HTTP 基本认证——服务器能被外网访问时务必两个都设 |
| `FS_LLM_BASE_URL`、`FS_LLM_API_KEY`、`FS_LLM_MODEL`（`FS_LLM_FORMAT`） | LLM 研判、中文标题、卡片、简报、政策 diff 解读 |
| `FS_CHAT_TOKEN`、`OPENROUTER_API_KEY`、`FERRYAI_API_KEY`、`FS_CHAT_MODELS` | 「问问 AI」：口令 + 模型 key（不配则面板关闭） |
| `FS_TG_BOT_TOKEN`/`FS_TG_CHAT_ID`、`FS_FEISHU_WEBHOOK`、`FS_WEBHOOK_URL` | 推送渠道 |
| 下表的信源 key | 额外信源 |

### 需要自己申请的 key

| 信源 | 变量 | 不配时 | 申请地址 |
| --- | --- | --- | --- |
| X / Twitter（`x`、博主跟踪里的 X） | `X_BEARER_TOKEN` | 跳过 | developer.x.com（按读取量计费） |
| Reddit（`reddit`） | `REDDIT_CLIENT_ID`、`REDDIT_CLIENT_SECRET`、`REDDIT_USER_AGENT` | 跳过 | reddit.com/prefs/apps |
| Meta 广告库（`metaads`） | `META_ADS_TOKEN` | 跳过 | facebook.com/ads/library/api |
| Brave Search（`brave_search`、自建板块） | `BRAVE_API_KEY` | 跳过 | api-dashboard.search.brave.com |
| 美股异动（`polygon_movers`） | `POLYGON_API_KEY` | 跳过 | polygon.io |
| GitHub | `GITHUB_TOKEN` | 可用，限额低，无 star 激增 / README 检查 | github.com/settings/tokens |
| Product Hunt | `PRODUCTHUNT_TOKEN` | 只用公开 feed | producthunt.com/v2/oauth/applications |
| Hugging Face、V2EX | `HF_TOKEN`、`V2EX_TOKEN` | 可用，请求 / 节点更少 | 各自设置页 |
| 中文扩散检查 / 价格查询 / 趋势 | `BOCHA_API_KEY`、`SERPER_API_KEY`、`TAVILY_API_KEY`、`SERPAPI_API_KEY` | 对应检查跳过 | bochaai.com、serper.dev、tavily.com、serpapi.com |
| LLM | `FS_LLM_*` | 只有规则分，没有 AI 研判 / 简报 | 任意 OpenAI 兼容服务或 Anthropic |

也可以在看板「信源」页按信源保存 key：存在 SQLite 里，接口从不返回，同名环境变量优先。

## 自己的名单

部分信源读取你自己维护的名单。名单放在 `data/`（已被 git 忽略），**不在本仓库里**；格式见 `examples/`：

| 文件 | 使用者 |
| --- | --- |
| `data/x_watchlist.txt`（或 `FS_X_WATCHLIST`） | `x`：要读的账号 |
| `data/telegram_channels.txt` | `telegram`：公开频道 |
| `data/youtube_channels.txt` | `youtube`：频道 |
| `data/zhihu_columns.txt` | `zhihu_columns`：知乎专栏 |

```bash
mkdir -p data && cp examples/telegram_channels.example.txt data/telegram_channels.txt   # 然后编辑
```

## 不在开源范围内的部分

- **账号系统。** 托管版有用户账号、会话、套餐、邀请码和用户管理后台，这些都不开源。本版本是单用户模式：
  所有请求都视为本机唯一的管理员，所有板块可用，自建板块和博主跟踪不限套餐，没有登录页。
  需要限制访问时，设置 `FS_AUTH_USER` / `FS_AUTH_PASS`，或在前面加你自己的认证代理。
- **私有名单**（X 账号、Telegram / YouTube 频道、知乎专栏）——自己准备，见上文。
- 托管版的**数据库、已采集的数据、各种 key 和部署配置**。

因此本版本没有：注册 / 登录、按用户隔离的板块和项目（大家共用唯一用户的）、套餐与额度、邀请码、管理后台的用户管理。
「问问 AI」用共享口令（`FS_CHAT_TOKEN`）代替按用户计的额度。

## 配置

`firstsignal.yaml`（从 `firstsignal.example.yaml` 复制）：

- `sources`：`{name, enabled, params}` 列表，params 传给信源构造函数。
- `lens`：`lenses/` 下的名字或透镜 YAML 路径。
- `thresholds.min_score`（默认 60）、`thresholds.candidate_score`、`thresholds.max_cards`。
- `sinks`：`stdout`、`markdown`、`telegram`、`feishu`、`webhook`——缺环境变量的会被跳过。

某个信源失败（缺 key、网络错误、接口变化）只记录在运行统计里，不会中断整轮。

## 编写信源

见英文 README 的示例：在 `src/firstsignal/sources/` 下写一个 `@register` 的 `Source` 子类，实现 `fetch(since)`，
缺凭据时抛 `SourceSkipped("原因")`。

## 透镜

透镜 = YAML（权重、关键词组、风险词表）+ `lens.py` 的打分器（科技板块用 `lenses/barrier_gap.yaml`，
其他板块用 `lenses/cn.yaml`、`stocks.yaml`、`crypto.yaml`）。每一分都写在事件的 `reasons` 里。

## 合规

- 只用官方 API、公开 feed 和公开页面；不绕过反爬，不破解验证码，不轮换代理。
- 各平台服务条款、频率限制和你自己的 key 由使用者负责。
- 风险词表会丢弃涉及诈骗、盗刷、盗号、洗钱的事件。

## 许可证

Apache-2.0，见 [LICENSE](LICENSE)。
