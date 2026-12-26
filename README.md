# ttd-dian115 · 癫影 DIAN115 站点插件（TgtoDrive 第三方插件）

把 **癫影（MADREEL / dian115）** 门户里的分享接入 TgtoDrive「影视探索 → 资源发现」，
和内置的 RE0、观影并排出现：打开作品详情就能看到癫影的 115 分享、清晰度、字幕、大小和**解锁积分**；
点转存 / 复制并确认后才解锁扣分，转存由本体完成。

> **当前状态：v0.1.0，未实测。**
> 代码只做过静态检查（JSON 语法、`py_compile`），没有导入 TgtoDrive、没有调用过癫影接口。
> 字段映射来自癫影公开文档与文档示例，真实响应字段还没用脱敏样例核对，详见
> [`docs/字段待核对.md`](docs/字段待核对.md)。**在核对完成前不要用它做付费解锁。**

## 功能

| 能力 | 说明 |
| --- | --- |
| 影视探索检索 | `search_resources`：按 `tmdb_id + media_type (+season)` 调 `list-shares`，**只读查价，绝不扣分**；结果本地缓存，默认 5 分钟 |
| 按需解锁 | `resolve_resource`：解锁前先回查最新积分，超过本体给的上限就返回 `price_changed` 不扣分；解锁后按积分差算实际扣分，结果缓存保证幂等 |
| 机器人 / 频道转发识别 | `handle_message`：解析门户 `/r/{key}` 链接与正文里的 `share_id`，只识别查价；是否解锁由本体的单次 / 每日积分上限决定（默认关闭） |
| 每日签到 | 普通 / 幸运两种方式、时间可设、当天只签一次；可选 Telegram 机器人通知（复用本体通知机器人） |
| 账号信息 | 「测试连接」显示昵称、等级、VIP、积分、每日 API 与解锁剩余额度 |

不做的事：不上传分享、不订阅 RSS、不查分享码重复、不碰 SHA1 / FFP / 社区资料，也不做关键词搜索（癫影没有这个接口）。

## 目录结构

```text
ttd-dian115/
├── plugin.json            # 插件清单（参数、站点声明、界面布局）
├── plugin.py              # 全部逻辑：检索 / 解锁 / 消息识别 / 签到
├── README.md
├── docs/字段待核对.md      # 接入前必须用脱敏样例核对的字段清单
├── tools/check.py         # 静态检查清单与入口（不导入插件、不联网）
├── tools/pack.py          # 打包成可直接导入的 ZIP（可把 SDK 一起打进去）
├── releases/              # 打包好的 ZIP（市场可自动发现）
└── vendor/                # 癫影官方 SDK（不入库，见下）
```

## 前置条件

1. **TgtoDrive** 版本需支持插件扩展入口（`media_sources` 的 `resolve` / `message_patterns`，
   `resolve_resource` / `handle_message`）。本插件按 2026-12-26 镜像内置的《实用工具 · Python 插件开发》编写。
2. **癫影开发者应用已审批**，并下载了 **Python SDK**（`dian115_openapi`）。
   癫影 OpenAPI v2 只接受加密 envelope（`dian115-openapi-v2` codec、AES-GCM payload、HMAC proof、
   密封 SDK 身份 + 包指纹），**无法自行实现或伪造**；普通用户个人 SDK 不具备业务调用资格。
3. 自己的 **癫影 OpenAPI Key**（门户生成，明文只显示一次）。
4. 申请权限：`signin`、`list-shares`、`unlock`（以及基础的 `me`）。

## SDK 依赖（重要）

插件**不含** SDK，仓库也不提交 SDK（`vendor/` 在 `.gitignore` 里）。三种放法任选：

| 方式 | 做法 | 适用 |
| --- | --- | --- |
| 随插件包 | 把 SDK 放到 `vendor/dian115_openapi/`，再运行 `python tools/pack.py --vendor vendor` 打包，导入生成的 ZIP | 单实例自用（推荐） |
| 预装到容器 | 管理员把 SDK 装进 TgtoDrive 容器的 Python 环境（插件不能自己 `pip install`） | 多插件共用 |
| 直接放插件目录 | 把 `dian115_openapi/` 放到已安装插件的目录里 | 调试 |

缺 SDK 时所有动作都会直接报 `未找到癫影官方 SDK（dian115_openapi）`，不会静默失败。

## 安装

1. 打包：`python tools/pack.py --vendor <放 SDK 的目录>`（没有 SDK 就 `python tools/pack.py`，装上后只能看界面、不能调用）。
2. TgtoDrive →「实用工具 → 我的插件 → 导入插件」，选择 `releases/ttd-dian115-v0.1.0.zip`，勾选信任代码。
3. 打开插件卡片，填 **癫影 OpenAPI Key**，确认「门户地址」，点「保存设置」。
4. 点「测试连接」，看到账号与积分即接入完成。
5. 影视探索打开任意作品详情，「资源发现」里就会出现「癫影」来源。

也可以把仓库填进「我的插件 → 插件市场 → 来源设置」（`yetier55/ttd-dian115`，分支 `main`，路径 `plugins.json`）：
仓库没有 `plugins.json` 时，市场会扫描 `releases/` 里的 ZIP 自动生成条目。

## 配置项

| 参数 | 说明 |
| --- | --- |
| `api_key`（必填） | 癫影 OpenAPI Key，只保存在本机插件设置里 |
| `base_url` | 癫影门户地址，默认 `https://m.dian115.com`，必须 https |
| `action` | 运行动作：测试连接 / 立即签到 / 定时签到 / 签到通知测试 |
| `enable_115` | 是否返回 115 分享（默认开） |
| `enable_offline` | 是否返回离线分享（磁力 / ED2K），**默认关**，见「已知限制」 |
| `page_size` | 单次 `list-shares` 的 `size`，1–100，默认 30 |
| `search_cache_ttl` | 检索缓存秒数，0 关闭，默认 300 |
| `build_detail_url` | 是否按文档算法反推站内详情页链接（默认开，算法未实测） |
| `tmdb_fallback` | 无 TMDB ID 时用本体 `/api/media/search` 换 TMDB ID（实验性，默认关，需 `ttd_token`） |
| `auto_checkin` / `checkin_mode` / `checkin_time` | 自动签到开关、普通 / 幸运、签到时间（北京时间 HH:MM） |
| `notify_checkin` / `ttd_token` / `ttd_base` | 签到机器人通知开关、TTD OpenAPI 令牌、本体地址（默认 `http://127.0.0.1:12366`） |

### 定时签到

本体「定时执行」新增计划 → 选本插件 → cron `*/5 * * * *` → 勾选「复用插件已保存的设置」→
运行动作保持「定时签到」。实际签到时刻由「签到时间」决定，改时间保存即可，不用改计划。

### 转发识别（机器人 / 频道监控）

在「我的插件」的癫影站点开关处先填好**单次上限**和**每日上限**，再勾选机器人 / 频道监控并保存
（任一上限为 0 时本体只允许免费资源）。之后转发癫影资源链接给机器人或频道命中时，
本体查价、在限额内才解锁转存，超限只回执不扣分。

## 工作流程

```text
作品详情 → search_resources → list-shares（只读）→ resolve 条目（带积分报价）
用户点转存/复制 → 本体弹窗确认站名与价格 → resolve_resource
    ├─ 回查最新 unlock_cost（多一次 list-shares）
    ├─ 超过 max_points → {"error":"price_changed"}，不扣分
    └─ unlock(share_id[, resource_id]) → share_url / password / points_spent / balance
本体核对链接所属网盘并执行转存
```

slug 规则：`{resource_id}-{share_id}`（没有 `resource_id` 时就是 `share_id`），
解锁时用它在本地 `quote_index.json` 里找回资源定位，再回查最新价格。

本地文件（都在插件 `data_dir`，随 `/app/db` 持久化）：

| 文件 | 用途 |
| --- | --- |
| `search_cache.json` | 检索结果缓存（默认 5 分钟，失败时 10 分钟内兜底） |
| `quote_index.json` | slug → 资源定位，供解锁前回查价格 |
| `unlocked.json` | 已解锁结果缓存，保证重复点击不重复扣分 |
| `checkin.json` | 当天是否已签到 |

## 已知限制与风险

1. **扣分上限无法由站点强制。** 癫影 `unlock` 没有 `max_points` 参数，插件只能在解锁前查最新价、
   超限就拒绝，解锁后按积分差核对实际扣分。查价与扣分之间存在时间窗口，价格若在窗口内上涨，
   实际扣分可能超过本体给的上限。查不到价格时插件一律拒绝解锁。
2. **没有关键词搜索。** 癫影只支持 `resource_id` 或 `tmdb_id + media_type` 查询。
   本体没给 TMDB ID 时（手动测试检索、少数条目）返回空列表；`tmdb_fallback` 是实验性兜底，返回结构未核实。
3. **只有 115 分享 + 离线分享。** 频道目标网盘是 123 / 光鸭时插件只回执不认领。
   离线分享解锁后拿到的是磁力 / ED2K，本体对「按需解锁返回磁力」的处理未实测，所以默认关闭。
4. **无 OAuth。** 癫影用 OpenAPI Key 授权，插件不声明 `auth`，所以本体「基础配置」里没有癫影的登录按钮和账号卡，
   账号信息只在插件卡片里看。站点是否在未声明 `auth` 时直接可用，需要实测确认。
5. **额度与限流。** 癫影同时检查用户级分钟限流、SDK 下用户级分钟限流、SDK 每日总量和账号每日额度，
   调用与解锁分别计数；一个 Key 只保留最近 3 个 SDK 绑定。所有用户的调用都记在插件作者的开发者应用名下。
   检索缓存是省额度的关键，不建议把 `search_cache_ttl` 设成 0。
6. **解锁与回查会各花一次调用。** 解锁前为了核对价格必须再查一次 `list-shares`。
7. **消息识别依赖链接。** 只有 `share_id` 没有 `/r/{key}` 链接时无法核对价格，只回执不解锁；
   没有 `share_id` 时只有在候选唯一（或正文 TAG 精确命中唯一一条）才认领。
8. **详情页链接是反推的。** `/r/{key}` 的编码算法取自癫影文档示例，尚未用真实链接验证；打不开就关掉 `build_detail_url`。

## 接入前要做的核对

见 [`docs/字段待核对.md`](docs/字段待核对.md)。最少需要三份脱敏样例：
`me`、`list-shares`（有结果 + 空结果）、`unlock`（成功 / 已解锁 / 积分不足或限流），
外加一条真实的癫影频道消息原文。

改动代码后先跑一遍静态检查（只读，不导入插件、不发网络请求）：

```bash
python tools/check.py
```

它会校验 `plugin.json` 的字段限制（id / 站点 id / 输入类型 / 选项唯一 / ui 引用 /
`message_patterns` 写法）、`plugin.py` 能否编译、入口函数是否齐全。

## 验证顺序（拿到 SDK 与样例后）

1. 导入插件 → 保存 Key → 「测试连接」（只读，验证 SDK、`me` 字段、额度显示）。
2. 影视探索打开一部**有免费或已解锁分享**的作品 → 看「癫影」来源的条目、积分、备注、详情页链接。
3. 只对**免费 / 已解锁**资源点转存，走通「确认弹窗 → 解锁 → 本体转存」，确认 `points_spent` 为 0。
4. 再用一条低价资源验证付费解锁与 `price_changed`（先把本体单次上限设小）。
5. 「立即签到」→ 确认 `checkin.json` 与机器人通知；再建定时计划。
6. 消息识别先 dry-run：`POST /api/media/plugins/messages` 提交 `{"text":"https://m.dian115.com/r/xxx"}`，
   **不要**带 `confirmed=true`，确认只列匹配结果、不执行代码、不扣分。
7. 以上都通过后再考虑 `enable_offline`、`tmdb_fallback`，并发布市场条目。

## 参考

- 癫影 OpenAPI v2 使用文档：<https://m.dian115.com/openapiv2>
- TgtoDrive 插件协议（容器内《实用工具 · Python 插件开发》）：<https://wiki.tgtodrive.top/wiki/plugin-protocol>
- 结构与交互参考：<https://github.com/xcgtb/TgtoDrive-Plugins>（`ttd-hdhaven`）

## License

暂未指定。发布或接受外部贡献前请先确定许可证。
