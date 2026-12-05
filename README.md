# osu!stable 本地成绩同步工具（osu-stable-score-sync）

**离线 · 跨电脑 · 合并式**的 osu!stable 本地成绩同步工具。

把本机成绩导出成一个「成绩包」，拷到另一台电脑（U 盘 / 网盘都行），
安全地**合并**进那台机器的 `scores.db` —— 不是覆盖，是合并：
两边都有的自动去重，包里多出的新增，冲突由你决定，回放缺哪个补哪个。
纯 Python 标准库 + tkinter，**零第三方依赖，无需 pip install**。

[English](README.en.md) · [设计文档](docs/DESIGN.zh.md) · [v4 修复说明](docs/release-notes-v4.zh.md) · [历史版本存档](legacy/README.md)

> **与 ppy / osu! 官方无关。** "osu!" 是 ppy Pty Ltd 的商标，此处仅用于说明兼容对象。
> 本工具只读写**本地文件**：不登录、不上传、不与游戏服务器通信。
> 只面向 osu!stable（旧客户端）；osu!lazer 是完全不同的引擎与数据库，不支持。

## 它解决什么问题

osu!stable 的本地成绩存在 `scores.db` + `Data/r` 里的 `.osr` 回放中。
直接把文件拷到新电脑 = **覆盖**对方已有的成绩。本工具做的是融合：

| 情况 | 处理方式 |
|---|---|
| 两边都有同一条成绩（谱面 md5 + 游玩时间相同） | 只保留一条 —— 反复导入天然幂等 |
| 成绩只在包里 | 新增 |
| 同一条键、内容不同 | 你选：保留目标机 / 用包覆盖 / 只报告 |
| 目标机缺回放文件 | 复制过去；绝不覆盖已有文件（冲突时另存 `_sync1` 新名） |
| 本机没装某张谱面 | 显示「曲名 + 难度 + 模式 + 官网下载链接」，不再是一串 md5 |

## 主要特性

- **逐字节 round-trip**：`scores.db` 里每条成绩的每个字段原样解析、原样写回，
  包括 `mods` 之后那个字符串字段的两种空值编码（`0x00` 与 `0x0B 0x00`）。
  自测断言 `序列化(解析(文件)) == 文件` 逐字节成立。
- **写库前的完整安全链**：检测 osu!.exe 是否在运行 → 备份并用 md5 校验 →
  同目录临时文件 + fsync + 原子替换 → 写完重新解析并核对条数 →
  回放按「绝不覆盖」规则复制。写入前任何一步失败，原始文件一个字节都不会被动过；
  写入后的自检失败会明确告知用哪个备份还原。还原备份同样会先检查游戏是否在运行。
- **缺失谱面人话化**：导出包自带 `beatmaps.json`（曲名/难度/模式/谱面集编号）。
  界面有专门的「缺失谱面」页：按影响成绩数排序、双击直接打开官网下载页、
  一键复制全部链接、导出 CSV。
- **联网反查默认关闭**：只有旧版包（只有 md5）需要时才手动点按钮，
  通过社区镜像查询；只发送谱面 md5，不发账号、不发文件内容，结果本地缓存。
  网络失败只是「查不到」，融合写库完全不受影响。
- **可复制报错 + 只读诊断**：解析失败时 `diag.py` 输出完整诊断
  （版本分布、编码分布、十六进制上下文、启发式布局扫描），整段复制即可提 issue。
- **零依赖**：Python 3.9+ 标准库，tkinter 界面。

## 快速开始

```bat
python osu_score_sync.py                    :: 启动图形界面
python selftest.py                          :: 117 项断言，全部在临时目录里跑
python selftest.py --real "D:\Games\osu!"   :: 额外对真实库做只读校验
python diag.py "D:\Games\osu!"              :: 只读诊断（解析失败时把输出整段发 issue）
```

典型流程：

1. **导出**页 → 选 osu! 目录 → 勾选成绩（或全选）→ 生成成绩包 `.zip`
   （只含成绩约 150 KB，含回放约 10 MB）。
2. 把 zip 拷到另一台电脑（U 盘、网盘随意）。
3. **导入**页 → 选包 → **预演**（不写盘，先看完整计划）→ **执行融合**。
4. **缺失谱面**页 → 按影响面优先下载谱面；**备份与回滚**页可随时还原或删除旧备份。

## 离线声明

上述全部功能**断网也能用**：成绩包就是普通 zip，怎么搬运都行。
唯一的可选联网功能是针对旧包的「联网查询缺失谱面」按钮：
按下后向 catboy.best（osu! API v2 兼容的社区镜像）发送**仅谱面 md5**，
每次请求间隔 0.25 秒，结果缓存在本地 `cache/`。
镜像故障时只是退回显示 md5，其余功能不受任何影响。

**隐私提示：** 成绩包的 `manifest.json` 里记录了玩家名、机器名和 osu! 文件夹路径，
请只把成绩包分享给你信任的人。

## 成绩包格式（schema 2）

```
osu-scores-<玩家>-<机器名>-<时间>.zip
├── manifest.json    元信息（schema、条数、来源机器/玩家、scores.db sha256）
├── scores.jsonl     每条成绩一行 JSON（人类可读，便于人工核对）
├── scores.db        源端 scores.db 的子集副本（默认 v1 兼容编码）
├── beatmaps.json    每个谱面的 曲名/难度/模式/谱面集编号
└── replays/         可选，*.osr
```

导出默认勾选 **v1 兼容编码**，`legacy/` 里的历史版本工具也能读取新包。

## 环境要求

- Windows（osu!stable 本身是 Windows 软件；进程检测用 `tasklist`）
- Python 3.9+ **带 tkinter**（python.org 安装包自带）；实测 3.12 / 3.14 可用
- osu! **stable**（旧客户端）

## 自测

`python selftest.py` 跑 117 项断言，全部在临时目录进行：解析 round-trip、
混合编码、Target Practice extra、报错文本质量、回放命名规则、
融合/冲突/幂等、成绩包导出→导入端到端、三种冲突策略下的真实写盘、备份/还原。
加 `--real <osu目录>` 可额外对真实 `scores.db` 做只读 round-trip 校验。

## 目录结构

| 文件 | 作用 |
|---|---|
| `osu_score_sync.py` | 入口 —— tkinter 界面（导出 / 导入 / 缺失谱面 / 备份） |
| `osu_db.py` | `scores.db` 二进制读写，逐字节还原 |
| `merge.py` | 融合引擎（纯函数）：`build_plan` / `apply_plan` |
| `pack.py` | 成绩包导出 / 读取（zip，schema 2） |
| `beatmaps.py` | Songs 扫描：`.osu` md5 → 曲名/难度/模式（带磁盘缓存） |
| `beatmap_lookup.py` | 可选联网反查（默认关闭） |
| `core.py` | 业务编排 —— 唯一决定「写什么」的模块 |
| `safety.py` | 进程检测 / 校验备份 / 原子写 / 还原 |
| `diag.py` | `scores.db` 只读诊断 |
| `selftest.py` | 117 项断言，只用临时目录 |
| `legacy/v1`、`legacy/v2` | 发布前的历史版本存档（见 [legacy/README.md](legacy/README.md)） |
| `docs/` | 设计思路与发布说明（中文） |

## 已知限制

- 导入前必须**完全退出** osu!（游戏退出时会重写 `scores.db`）。
- 只支持 osu!stable，不支持 lazer。
- `BeatmapSetID` 读自 `.osu` 元数据：未提交官网的本地自制谱没有编号，
  链接会退化为按曲名搜索；`.osg` 等附属文件不同步。
- 联网反查依赖第三方镜像，且只能查到提交过官网的谱面。
- 界面文案目前只有中文，英文界面在计划中（欢迎 PR）。

## 许可证

[GPL-3.0](LICENSE) —— Copyright (C) 2026 osu-stable-score-sync contributors

"osu!" 名称仅用于说明兼容对象；本项目与 ppy Pty Ltd 无任何隶属或背书关系。

## 致谢

- [catboy.best](https://catboy.best) —— 可选联网反查使用的社区镜像
- ppy 官方 wiki 的 [Legacy database file structure](https://github.com/ppy/osu/wiki/Legacy-database-file-structure)
  —— `scores.db` 解析器的格式依据
