# 代码思路 v4

> 配套代码在本目录（发布包中文件名不带后缀）。
> 前 8 节是 v3 的设计（仍然有效：v4 没有改动架构），`§9` 是 v4 相对 v3 的修复清单。
> 基础架构与 legacy/v1、legacy/v2 完全一致（模块分层、融合引擎、安全链）。
> 整体架构文档见 `legacy/v1/代码思路_v1.md`，格式修复记录见 `legacy/v2/README_v2.md`。

---

## 1. v3 的目标

用户反馈：导入成绩包时，「本机缺失的谱面」显示为一串 md5，无法识别：

```
  ? 00648f663502215c0c56c3b321c999dd
```

需求：如果谱面存在就带上 osu! 官方的 beatmapset 编号，方便去官网下载。
用户同时给了两条路径（包里有就读、包里没有就导出时加），并授权按我的判断实现。

v3 的完整方案是**三层信息来源**：

1. **导出侧带上信息**（治本）：v3 导出的包新增 `beatmaps.json`，
   记录每个谱面的 `Artist / Title / Version / Creator / Mode / BeatmapID / BeatmapSetID`。
   对端拿到包就能看懂，**无需联网**。
2. **导入侧读信息**：旧包（v1/v2 导出）没有 `beatmaps.json`，缺失谱面只显示 md5，
   界面提供**联网反查**按钮按 md5 补全，结果落本地缓存。
3. **本机 Songs 也是一种信息来源**：修复了一个 v1 起就存在的误报 bug（见 §4.3）。

---

## 2. 关键决策：BeatmapSetID 从哪里读

osu! 客户端有两个可能的数据源：

| 来源 | 结论 |
|---|---|
| `osu!.db`（二进制数据库） | ❌ 不用。字段 20+ 个区段、随版本变化，解析风险高，只为一个编号不值 |
| `Songs/*/**.osu` 文本文件 `[Metadata]` 段 | ✅ 采用。官方明文写着 `BeatmapID` / `BeatmapSetID`，零解析风险 |

实测本机 1521 个 `.osu`：**1480 个有有效 `BeatmapSetID`**（其余 41 个是本地自制谱，
本来就没有官网编号）。`[General]` 段的 `Mode` 也一并读取。

`beatmaps.BeatmapInfo` 因此新增 `beatmap_id / beatmapset_id / mode` 字段，
以及 `set_url / best_url / search_url` 等链接属性
（无编号时退化为 `https://osu.ppy.sh/beatmapsets?q=<artist+title>` 搜索链接）。

---

## 3. 成绩包格式（schema 2）

```
osu-scores-<玩家>-<机器>-<时间>.zip
├── manifest.json      schema: 2, 新增 counts.beatmaps_with_set_id / has_beatmap_info
├── scores.db          不变
├── scores.jsonl       不变
├── beatmaps.json      ★ 新增：{"version":1, "beatmaps": {"<md5>": {...}}}
└── replays/           可选
```

`beatmaps.json` 里每个条目只留对端需要的东西（artist/title/version/creator/
mode/beatmap_id/beatmapset_id），508 个谱面只增加约 20 KB。

**兼容性矩阵（已实测）**：

| 方向 | 结果 |
|---|---|
| v3 读 v1/v2 包（schema 1，无 beatmaps.json） | 成绩完整；温和提示「旧包不含谱面信息」，不报错 |
| v2 读 v3 包（schema 2） | 成绩完整；提示「包格式比本工具新」（实测 `_compat` 验证） |
| v1 读 v3 包 | 同 v2（schema 1 时代就有版本检查） |

导出端 `export_pack(..., beatmap_index=None)` 仍可导出无谱面信息的包
（自测 [10] 覆盖），保证接口向后兼容。

---

## 4. 踩坑记录（三处真实 bug，全部被测试抓出）

### 4.1 缓存命中时 Mode 丢失

`_read_sections` 原本把 `Mode` 放在独立的 `general` dict 里返回，
但**缓存命中路径不读文件**，直接用缓存里的 meta —— 于是 Mode 永远是 -1。
表现为缺失谱面列表里「本机来源」的条目没有模式。

**修复**：把 `Mode` 并进 meta 一起缓存（`meta["Mode"] = general.get("Mode","")`），
并把缓存 `meta_v` 升到 3 触发增量刷新。

### 4.2 缓存版本升级的代价控制

v3 给 meta 加了新字段，如果简单粗暴「版本不同就丢弃缓存」，
用户要再等 45 秒重算全部 md5。**修复**：`Md5Cache._load` 接受版本 1/2 的旧缓存；
扫描时发现 `meta_v` 不匹配就**只重读文本**（毫秒级）补字段，md5 原样复用。
实测：1528 条缓存增量升级耗时 4.3 秒，`cache_misses == 0`（一个 md5 都没重算）。

### 4.3 「缺失谱面」的判定一直就是错的（v1 起就有）

v1/v2 的 `prepare_import` 判断谱面是否缺失用的是
「**目标 scores.db 里有成绩、且本机索引认识它**」的集合：

```python
known = {md5 for md5, _ in target.groups if beatmaps.get(md5)}
```

问题：「装了谱面但**还没打过**」的谱面不在目标库里，会被误判为缺失。
实测复现：同一份包，旧算法报 14 个缺失，正确答案只有 9 个 ——
多出的 5 个全是「已安装、未游玩」。

**修复**：`BeatmapIndex.md5_set()` 返回 Songs 里实际存在的全部 md5，
`prepare_import` 用它作为 known：

```python
known = beatmaps.md5_set()   # 装了就算认识，跟打没打过无关
```

修复后 GUI 冒烟里直接断言 `plan.missing_beatmaps == 包内谱面 - Songs 已装`，逐一对上。

### 4.4 回放补全的幂等（v1 遗留，v3 继承）

按内容 md5 判重的逻辑从 v1 修复版继承，v3 未改动，
selftest 与端到端测试继续覆盖（重复导入 `_sync` 文件不再增生）。

---

## 5. 联网反查（beatmap_lookup，全新模块）

**设计约束**：默认完全不联网。只有用户点按钮、确认弹窗后才发请求。
失败只是「查不到」，绝不影响主流程。

**端点选型**（实测过程）：

| 候选 | 实测结果 |
|---|---|
| `osu.ppy.sh/web/osu-getbeatmapinfo.php` | 200 但空响应，已废弃 |
| `osu.ppy.sh/api/v2/beatmaps/lookup` | 401/403，需 OAuth token；代码保留支持（用户自己配 token 才启用） |
| `catboy.best/api/v2/md5/<md5>` | ✅ **14/14 命中**，返回 beatmapset_id / set(artist/title) / version / mode_int |
| `api.nerinyan.moe` | 530（Cloudflare 拦截） |
| `beatconnect.io` | 401 需 key |

**实现要点**：

- `LookupCache`（`cache/beatmap_lookup.json`）：只缓存成功的查询，失败下次重试；
- `lookup_many` 带进度回调 / 取消检查 / 0.25s 请求间隔（避免打崩镜像）；
- 只发送谱面 md5，不发送任何账号信息或文件内容；
- 查询结果回填到 `MissingBeatmap` 后，`source` 标记为 `net`，界面可区分展示。

---

## 6. 缺失谱面的统一解析（core.resolve_missing_beatmaps）

把 `plan.missing_beatmaps`（md5 列表）解析成 `MissingBeatmap` 对象列表，
信息来源优先级：**包内 > 本机 > 联网缓存 > 无**。
`plan.missing_beatmap_scores`（v3 新增，merge 统计）记录每个缺失谱面影响多少条成绩，
列表按影响条数降序 —— 用户可以优先下载最值钱的谱面。

配套输出函数：

- `missing_beatmaps_text()` —— 人类可读清单（报告/剪贴板）
- `missing_beatmaps_csv()` —— Excel 友好 CSV（utf-8-sig 带 BOM，防中文乱码）

---

## 7. 界面增量（osu_score_sync）

新增**「缺失谱面」Tab**（插在导入和备份之间）：

- Treeview：# / 曲名 / 难度 / 模式 / 影响成绩 / 谱面集ID / 信息来源 / 官网链接；
  无名条目红字、有名字但无编号的橙字；
- **双击行** → `webbrowser.open(官网链接)`；
- 复制全部链接 / 复制清单 / 导出 CSV；
- 「联网查询缺失谱面」按钮：确认弹窗（说明发什么数据）→ 后台线程 → 进度条 → 完成后刷新；
- 预演完成时自动同步刷新该页；导入报告里的缺失段落也改为人话 + 链接。

预演报告（导入页）现在长这样：

```
── 本机缺失的谱面（成绩会写入，但需导入谱面后才显示） ──
 1. Silentroom vs. Frums - Aegleseeker [Flask's Normal]
     模式 osu! · 影响 3 条成绩
     https://osu.ppy.sh/beatmapsets/1458224
```

导出完成弹窗会额外报告：`谱面信息：N / M 个谱面带曲名，其中 K 个有官网编号`。

---

## 8. 测试与验证

**selftest**：117 项断言（v2 的 78 项全保留 + v3 新增 27 项 + v4 回归 12 项），v4 新增用例：

- `[11] v3 谱面信息`：导出附带 / schema 2 / manifest 统计 / 读取无警告 /
  缺失解析三来源优先级 / 链接生成 / 排序 / 文本与 CSV 输出 / 联网缓存回填；
- `[12] beatmapset 工具函数`：URL 生成边界（0、负数、空串）/ 模式名 / `md5_set` /
  `missing_md5s`；
- `[14] 执行融合（core.execute_import）`：三种冲突策略各做一次真实写盘，
  断言导入成功、条数不变、胜出分数正确 —— 专门盯「用包覆盖」策略的期望条数
  （覆盖是原地替换、不增加条数，这一点曾经算错导致该策略完全不可用）；
- `[15] 取消谱面扫描`：取消后缓存条目数不变、且抛 `InterruptedError`
  （防止半截索引被当成完整结果）。

**端到端（真实库副本 + 真实网络，开发期验证）**：

| 验证项 | 结果 |
|---|---|
| 真实库逐字节 round-trip | ✅ 147,770 字节一致 |
| v2 旧包（28 条）导入：缺失判定 | ✅ 9 个，与 Songs 安装情况逐一相符 |
| 联网反查 | ✅ 9/9 得到曲名 + 编号 + 链接 |
| v3 全量导出 → 空库导入 | ✅ scores.db 逐字节相同 |
| 空机器场景 | ✅ 508/508 显示曲名，505 个带编号 |
| 幂等复导入 | ✅ 零新增 |
| v2 工具读 v3 包 | ✅ 成绩完整 + 版本提示 |
| 缓存增量升级 | ✅ 4.3s，md5 零重算 |
| GUI 全流程 | ✅ 四 Tab / 勾选保持 / 缺失页 / 链接 |
| 全程未动真实 osu! 目录 | ✅ 前后一致 |

**给审查者的重点**（在 v1 清单基础上追加）：

1. `core.resolve_missing_beatmaps` —— 三来源优先级是否正确、
   `source` 标记是否会撒谎；
2. `merge.build_plan` 的 `missing_beatmap_scores` 统计 —— 口径是否与
   `to_write`（真正会写入的成绩）一致；
3. `beatmaps.scan_beatmaps` 的缓存增量路径 —— 旧缓存补字段时是否可能把
   `md5` 弄丢（测试覆盖了 `cache_misses == 0`）；
4. `beatmap_lookup._parse_payload` —— 镜像返回字段变化时的容错
   （所有字段取值都带默认值，不会抛）；
5. 确认联网只发生在 `lookup_missing_beatmaps` 一条路径上。

运行验证：`python selftest.py --real "<osu目录>"`（只读，不改任何文件）。

---

## 9. v4：发布前审查发现的 10 个缺陷及修复

v4 **没有新增功能**，只修复 v3 中继承自 v1/v2 的缺陷，并补齐测试与文档。
完整清单（含位置、复现步骤、修法）见 `release-notes-v4.zh.md`，这里只记录结论。

| 编号 | 缺陷 | 影响 | v4 修法 |
|---|---|---|---|
| P0-1 | 「用成绩包覆盖目标」冲突策略在写盘自检时必定中止 | 该功能完全不可用 | 期望条数不再加「覆盖数」（覆盖是原地替换、总条数不变） |
| P0-2 | 还原备份不检查 osu! 是否运行 | 游戏退出后还原被静默撤销 | `restore_backup()` 开头检查进程 |
| P1-1 | 取消按钮不生效 | 取消被无视；含回放时界面卡在「正在取消…」 | 导出增加 4 个取消检查点 + `on_cancel` 回调 |
| P1-2 | 换目录 / 换包 / 改勾选后旧计划仍可执行 | 可能按旧过滤条件写入 | 统一 `_invalidate_plan()` |
| P1-3 | 取消谱面扫描会 prune 掉未扫描文件的缓存 | 下次重扫 45 秒；半截索引误报缺失 | 取消时不 prune，并抛 `InterruptedError`（GUI 保留旧索引） |
| P1-4 | 注释 / README 声称能删除备份，实际没有 | 文档与功能不符 | 补「删除选中备份」按钮 |
| P2-1 | `cache/` 不可写时联网查询结果全丢 | 查询白做 | `makedirs` 移入 `try` |
| P2-2 | GUI 轮询遇到回调异常会永久停摆 | 界面收不到任何任务结果 | `try/except` + `finally` 保证重调度 |
| P2-3 | 自测段号重复（缺 9、12/13 各两次） | 输出误导 | 重排为 1..16 |
| P2-4 | 文档过度承诺（逐字节子集、安全链、断言数） | 误导用户 | 改为准确表述 |

**为什么 v3 的自测全过却没发现？** 因为 v3 的 105 项测试只覆盖「解析 / 合并」这类纯函数，
没有一项真正调用写盘入口 `core.execute_import`；取消、还原、扫描取消这几条路径也都没有测试。

**v4 补的回归用例**：`[14]` 三种冲突策略各写一次真库（P0-1）、
`[15]` 取消谱面扫描时缓存不丢且抛 `InterruptedError`（P1-3）。
现在 `python selftest.py` = **117 项断言，117 通过 / 0 失败**。

尚未修复、留待后续的项见 `TODO.zh.md`。
