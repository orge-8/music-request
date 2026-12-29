# 更新日志

`music-request`（点歌插件）的版本变更记录。

- 版本号以 `_manifest.json` 的 `version` 字段为准，与代码里的
  `SUPPORTED_CONFIG_VERSION` 同步（有守卫测试强制一致）。
- 遵循语义化版本：`MAJOR.MINOR.PATCH`——新能力升 MINOR，行为修复升 PATCH，
  影响已部署实例行为的改动一律升 MINOR 并在条目标题里点明。
- 新条目加在文件顶部。日期为提交日期（Asia/Shanghai）。
- **本文件自 v1.8.0（2026-11-14）起建立**。此前版本（v1.0.0 ~ v1.7.7）无
  独立 CHANGELOG，行为变更按版本散记在 README 各节（如「原曲优先 v1.6.4」
  「时长闸 v1.7.1」「并发让路 v1.7.2」「卡片作用域隔离 v1.7.7」），回溯以
  README 为准。

---

## [1.9.0] - 2026-12-29

### 行为变更（点歌与自动解析防超时、防重复送达；区间放宽至 Host 1.5 / SDK 2.24）

> 说明：本版本号此前用于工作区未提交、未发布的「点歌意图闸门」草稿（2026-11-29）。
> 因本机真机已升级 MaiBot **1.5.0**、上游已提供 deferred 工具加载与文本调用能力，经用户裁决
> **不发布该意图闸门**（`search_and_play_music` 维持 `visibility="visible"`），1.9.0 版本号
> 直接用于本次稳定性改动；原草稿代码与测试已完整备份存档。

- **1. 全部 HTTP 客户端钉死直连（`trust_env=False`）**：
  借鉴 `pan-ice/maibot-music` PR #13 的真机事故结论。本插件 `music_api.py`（网易云 / QQ /
  NapCat）、`audio_cache.py`、`bilibili_api.py` 的 `httpx.AsyncClient` 原先均未显式关闭
  `trust_env`（默认 `True` 会读取 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`）。开启系统代理的
  机器上，国内音乐请求可能被带到境外出口导致 TLS 断开或返回加密响应。现统一 `trust_env=False`
  （含本机/内网 NapCat 直连），并附代理环境变量存在时仍不走 `_mounts` 的离线断言。
- **2. `search_and_play_music` 声明 `timeout_ms=180_000`**：
  原工具未声明超时元数据，落到宿主默认 **60s** RPC 预算，多平台换源 + 文件下载上传容易被中途
  掐断并留下「僵尸调用」。Host 1.5.0 `component_timeout.py` / `component_query.py` 实测该值直接
  传给 `supervisor.invoke_plugin` 且无上限截断；工具描述同步补充「投递未确认时不要重发」。
- **3. 自动解析 Hook 内部 20s 总预算 + 已发确认标记**：
  原 Hook 只靠宿主 `timeout_ms=20000` 硬超时（触发即 `ErrorPolicy.SKIP`），无内部收尾控制。
  现内部预算 20s，按宿主消息 `received_at`（本机接收时间，非转发时间戳）扣减排队耗时；
  超时后先取消并限时回收在途协程（杜绝后台晚到的补发任务），再按发送确认状态决定：
  已确认发送返回 `abort`，未确认返回 `continue`。Hook 声明硬超时放宽至 25s 容纳取消收尾。
  逻辑位于新模块 `mr_send_guard.py`（纯逻辑，7.9KB）。
- **4. 文件投递未确认时停止换源与降级补发（用户裁决：甲方案）**：
  `napcat_upload_file` 遇到 `httpx` 超时或传输层异常时返回带 `delivery_unconfirmed` 的标记并置
  实例属性（保持原二元组返回签名不变），`_send_file` 与 `_send_local` 据此不再降级补发卡片；
  `search_and_play_music` 的「本地歌曲库优先 → VCPedia 原曲 → 多平台循环」三道兜底链、
  `play_local_music`、`/点歌`、`/选歌` 与入站解析 Hook 全部识别该标记并立即停手，只给用户一句
  「请先核对聊天记录，确认没收到后再重试」。明确 HTTP 状态错误或业务拒绝仍走原有换源/降级。
- **manifest 区间按 `market` 通道规则放宽**：`host_application.max_version` `1.4.99 → 1.5.99`、
  `sdk.max_version` `2.23.0 → 2.24.99`（`min_version` 不变）。测试环境：devkit `.venv`
  SDK **2.24.0** + 官方 Host **1.5.0** 源码 `PluginLoader` 加载探针（`force=False`）；真机 OneKey
  环境已核实为 Host **1.5.0** / SDK **2.24.0**，部署后的真机表现另行观察。
- **许可证署名统一**：`LICENSE` 版权行由 `cateye` 统一为与 `_manifest.json` 一致的 `orge-8`。
  本次改动均为自己实现或参考公开原理重写，未成段复制上游源码；LICENSE 保持 MIT 单署名合规。

### 保留的非本版草稿改动

- 工作区原有的 `_resolve_platform` 平台别名表去重修复（改查 `_PLATFORM_ALIASES`）、
  `url_parser.py` 未使用导入清理与 `scripts/` 文件体积守卫均原样保留，未被回退误伤。

### 测试与体积

- 移除草稿专用 `tests/test_point_order_gate_v190.py`；`test_qa_boundary_v145.py` 恢复不含歌名的
  原三条否定句触发文本；新增 `tests/test_delivery_and_parse_guard.py`（18 例，覆盖直连代理隔离、
  180s 元数据、预算扣减/取消/已发拦截、上传超时/断连 vs HTTP/业务拒绝分类、三道兜底链停手与降级对照）。
- `plugin.py` 体积 **154,476B < 豁免基线 163,298B**，`music_api.py` 等存量豁免文件均未超原基线，
  新模块 `mr_send_guard.py` 与新测试均远低于 20,000B 红线（基线 JSON 未调高）。

---

## [1.8.1] - 2026-11-28

### 修复（工具对 Planner 不可调用，LLM 点歌永久空转）

- **`search_and_play_music` 声明 `visibility="visible"`**。MaiSaka 1.4.x 的
  Planner 在 `reasoning_engine._build_action_tool_definitions` 中只把
  `visibility == "visible"` 的工具序列化进请求的 `tools` 数组；插件工具默认
  落 `deferred`（`plugin_runtime/component_query._get_tool_visibility`），
  只经 `tool_search` 以**上下文文本**形式追加，请求里没有对应 function，
  模型无法发起合法 `tool_call`，只能反复 `tool_search` 或退回 `reply`。
  真机实锤（2026-11-28 14:41~14:57 同一会话）：连续 11 轮
  `工具=tool_search`、每轮 `status=loaded`、`newly_discovered` 首轮非空后
  恒空，全程 0 次实际调用；单轮空转约 12s（Planner 2~3s +
  visual_refresh 10s），上下文由 30 条涨至 81 条、单请求 12.6k→32.3k tokens。
- **连带症状：回复层编造成功**。`reply` 侧拿不到工具结果，仍按完成态生成
  「这次是真放上了」「行，这次我盯着后台放」；模型自身思考里写着「工具我
  实际无法调用？作为角色可以表示推荐」。工具真正可调用后该路径自然消失，
  但「无工具结果不得宣称完成」属 Reply 层约束，插件侧管不到，本版未处理。
- 仅提升 `search_and_play_music`；`play_local_music` 保持 `deferred`。
- **`host_application.max_version` 放宽至 `1.4.99`**：本插件未使用任何在 1.4.6~1.4.8
  之间变更的宿主接口，且本次修复已在真机 1.4.8 上验证通过；原 `1.4.5` 会让每个 1.4.6+
  实例在启动日志里被提示「以兼容模式加载」，属无谓噪音。
- 代价：该工具定义随每次 Planner 请求发送（约 700~900 tokens，估算），
  换取稳定前缀与更可预期的缓存命中。未压缩 description（单变量验证优先）。

### 待办（本版未修）

- `cv_lyric_context._probe_play_tool` 用 `ctx.api.list` 判定「点歌工具不在线」，
  与本插件的工具可调用性不是同一回事：故障期间它每 5 分钟报一次「不在线」，
  而 `tool_search` 每轮都能返回完整定义。疑似误报，本版改完后若仍复现需单查。
- 桌面 `_manifest.json` 与线上部署副本内容不同却共用 `1.8.0`：描述文本长短
  与 `host_application.max_version`（桌面 1.4.5 / 线上 1.4.4）均不一致。
  本版已 bump 至 1.8.1，但**同步到线上时仍需人工确认以哪份描述为准**。

---

## [1.8.0] - 2026-11-14

### 新增（点歌联动加固，与 cv_lyric_context v2.19.0 配套）

- **跨插件契约单一事实源（P0-A，治 G1/G4）**：`get_song_bilibili` 的键集、
  类型、`schema_version`、match 枚举固化到 devkit
  `tools/maibot-devkit/contracts/cv_music_v1.json`；本仓库
  `tests/contracts/cv_music_v1.json` 为镜像，`tests/contract_cv_music.py`
  提供加载器与 `sample_result` / `validate_result`。门禁新增 contracts 步骤
  校验镜像与事实源**逐字节一致**（漂移即 FAIL，已反向验证）。
  `tests/test_vcpedia_lookup.py` 的手写假字典全部改为契约构造 + 全量形状
  校验（故意保留两处契约外畸形输入测降级路径）；清理 1 处整段重复定义
  （「直连时长闸」5 个用例后定义覆盖前定义的死代码）。
- **契约版本协商（治 G4）**：`_vcpedia_lookup` 校验返回的 `schema_version`——
  缺失按 v1 宽容处理（兼容未升级提供方）；显式非 1 = 不兼容未来契约，
  归类 `schema_mismatch` 回退搜索，绝不按 v1 语义误读。
- **真实对端端到端测试**：`tests/test_e2e_cv_music.py`（6 项）经 fakehost
  包式加载**真实 cv_lyric_context 插件模块**，覆盖 `_search_ranked` 与
  `search_and_play_music` 工具路径（prefix 原曲歌手采纳、点名翻唱回退等）。
  对端目录不存在时 skip（单仓库可跑）。
- **失败七分类 + 内存计数 + `/点歌联动自检` 命令（P1-C，治 G3）**：
  `hit` / `not_found_or_no_bvid` / `timeout` / `not_installed` /
  `no_api_proxy`（老 Host）/ `schema_mismatch`（含缺 `found` 键的占位结构）/
  `error`。计数存内存、重启清零。自检命令三段输出：① `api.list` 可见性
  （含提供方声明的 `timeout_ms`）；② 真实探针（与点歌同链路，不计数）；
  ③ 七类运行计数。新增 `tests/test_vcpedia_diagnostics.py`（23 项）。

### 变更

- **跨插件调用 3 秒硬超时（P0-B，治 G2）**：`asyncio.wait_for(..., 3.0)`
  包住 `ctx.api.call`（提供方 `@API` 同步声明 `timeout_ms=3000`，双闸）。
  此前宿主默认等 60s，一次慢查询能拖满整条点歌工具链。超时静默回退平台搜索。
- `_manifest.json` capabilities 增加 `api.list`（自检可见性探测用）。
  **改动 capabilities 需完整重启 MaiBot**。
- **工具描述修复（SDK 2.22+ 生产回归）**：SDK 2.22 起
  `normalize_tool_description` 在 `description` 非空时**静默丢弃**
  `detailed_description`——两个 `@Tool` 的参数指导（含「可点播查询」联动
  提示）在新 SDK 下真的丢失。已把 `detailed_description` 内容并入
  `description`；测试改用 `getattr` 兼容新旧 SDK 字段。
- `SUPPORTED_CONFIG_VERSION` 同步 bump 至 `1.8.0`（守卫测试强制与 manifest 一致）。

### 修复

- 组件计数断言 9 → 10（新增「点歌联动自检」命令），smoke 同步。
- 新命令方法名对齐既有中文风格（`cmd_点歌联动自检`），消除门禁
  「装饰器-函数名无关」WARN，music 静态检查达到 **WARN 0**。
- README：新增「联动加固（v1.8.0）」节（契约位置互链、自检输出解读表）、
  capabilities 表补 `api.call` / `api.list`、故障排查行补分类提示。

### WebUI 显示优化（纯显示层，不改配置键与校验语义）

- **配置页分组页签（layout=tabs）**：8 个配置节由平铺改为三页签——
  「点歌行为」（plugin/music/qq）、「平台与登录」（netease/napcat/bilibili）、
  「本地与缓存」（cache/library）。未归类的新增节自动追加到最后一个页签，
  不会整块消失（前端 tabs 布局只渲染被引用的节）。
- **修复 7 处自动推导的半句话 label**：`uin——QQ音乐登录账` →「登录账号 uin」、
  `qqmusic_key—` →「登录凭证 qqmusic_key」、两处 `同一目录在` →
  「缓存目录（NapCat 侧）」/「歌曲库目录（NapCat 侧）」（按节区分，此前
  两节 label 完全相同）、`LLM 调用点歌工具但没` →「工具默认发送形态」、
  `超过这么久未使用的缓存会` →「缓存过期时间（小时）」、
  `LLM 点歌工具` →「工具优先查本地库」等；label 覆盖表改为 (节名, 字段名)
  键，手工 label 无条件优先。
- **13 个凭据/路径/格式敏感字段补 placeholder**（MUSIC_U、__csrf、uin、
  qqmusic_key、NapCat 地址/令牌、缓存与歌曲库双侧目录、SESSDATA、buvid3、
  命令前缀）；`relevance_floor` 补 step=0.05（不碰 ge/le 校验边界）。
- **可选节默认收起**：cache / library / bilibili 加入收起集合（netease /
  napcat 原已收起）；qq 保持展开——uin + qqmusic_key 是搜索必需项。
- **节内字段分组**：music 节「搜索与选歌 / 链接与卡片解析 / 发送形态」、
  cache 节「容量与清理」、library 节「目录 / 发送与检索」，主开关留在
  无标题首块。
- 回归：`test_webui_display.py` 6 → 13 项（label 断句、页签全覆盖、
  收起策略、placeholder、napcat_dir 区分、分组、step 与校验边界不变量）。
- **删除插件内过时的 `check_plugin.py` 副本**（规则基线还停在 Host 1.2.3 /
  SDK 2.8.0）：门禁改走 devkit 统一检查器（基线 1.4.3），静态检查
  PASS 45 → **PASS 47 / WARN 0**，消除「旧副本基线」WARN。
- **新增 `.gitattributes`**：`tests/contracts/*.json text eol=lf`，强制契约镜像
  以 LF 落盘——Windows `core.autocrlf=true` 会在 checkout 时把镜像转成 CRLF，
  与 devkit LF 事实源产生 54 字节假漂移、令 gate contracts 守卫 FAIL；
  入库 blob 本就是 LF，此规则杜绝工作树再次被转码。

### 验证

- devkit venv（SDK 2.22.1）全量 pytest：**575 passed / 2 skipped**
  （联动加固基线 568 + WebUI 显示回归 7 项；2 项 skip 为 devkit venv
  缺 cryptography 的 eapi 用例）；FakeHost 冒烟 **smoke: OK**。
- `gate.sh` **PASS 4 / SKIP 0 / FAIL 0**：check_plugin **PASS 47 / WARN 0 /
  FAIL 0**（devkit 统一检查器）；contracts PASS；smoke OK；
  pytest 575 passed / 2 skipped。
- **官方最新实测（2026-11-14，交付准入依据）**：
  - 官方渠道核对：MaiBot **v1.4.4**（2026-11-14 发布）、SDK **2.23.0**。
    v1.4.4 的 `plugin_runtime` 与 1.4.3 仅 9 文件实质差异，
    manifest_validator / plugin_loader 零变化。
  - 官方 v1.4.4 源码 PluginLoader 加载探针（`force_plugin_compatibility=False`）：
    **加载成功，10 组件 / 5 能力**；manifest 收紧后严格区间
    host 1.0.0~1.4.4 / sdk 2.5.0~2.23.0 无警告通过。
  - SDK 2.23.0 隔离 venv（含 cryptography 50.0.2）：
    pytest **577 passed / 0 skipped**（eapi 2 项转绿 + WebUI 回归 7 项）、
    smoke OK。
  - 据此放宽 `_manifest.json`：host max 1.3.99→**1.4.4**、
    sdk max 2.16.99→**2.23.0**（实测后才 bump，未写占位大数）。
  - WebUI 变更后复跑官方 v1.4.4 loader 探针：加载成功，10 组件 / 5 能力。
- **官方最新复验（2026-11-15，发布准入依据）**：官方渠道核对 MaiBot 已升至
  **v1.4.5**（2026-11-14 发布）、SDK 仍 **2.23.0**。
  - 官方 v1.4.5 源码 PluginLoader 加载探针：加载成功，**10 组件 / 5 能力**；
    host max 放宽到 1.4.5 后严格区间 host 1.0.0~1.4.5 / sdk 2.5.0~2.23.0
    **无兼容警告**通过（bump 前为兼容模式加载并告警）。
  - SDK 2.23.0 隔离 venv（含 cryptography 50.0.2）全量 pytest：
    **577 passed / 0 skipped**。
  - 据此放宽 `_manifest.json`：host max 1.4.4→**1.4.5**（实测后才 bump，
    未写占位大数）；sdk max 维持 2.23.0。
- **未真机验证**：超时收紧与自检命令需真机回归（部署指南随交付给出）。
