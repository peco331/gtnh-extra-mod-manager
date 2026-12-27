<div align="center">

<img src="gtnhmod/assets/icon.png" width="96" height="96" alt="GTNH Mod Manager 图标" />

# GTNH Mod Manager

**适用于 Windows 的 GTNH（GregTech: New Horizons）额外 MOD、资源包与光影管理工具（图形界面 + 命令行）**

[![Latest Release](https://img.shields.io/github/v/release/peco331/gtnh-extra-mod-manager?label=Release&color=2f81f7)](https://github.com/peco331/gtnh-extra-mod-manager/releases/latest)
[![CI](https://github.com/peco331/gtnh-extra-mod-manager/actions/workflows/ci.yml/badge.svg)](https://github.com/peco331/gtnh-extra-mod-manager/actions/workflows/ci.yml)
[![Release Build](https://github.com/peco331/gtnh-extra-mod-manager/actions/workflows/release.yml/badge.svg)](https://github.com/peco331/gtnh-extra-mod-manager/actions/workflows/release.yml)
[![Secret Scan](https://github.com/peco331/gtnh-extra-mod-manager/actions/workflows/secret-scan.yml/badge.svg)](https://github.com/peco331/gtnh-extra-mod-manager/actions/workflows/secret-scan.yml)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078d4)](#快速开始)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab)](#从源码运行)

[快速开始](#快速开始) · [界面预览](#界面预览) · [功能说明](#功能说明) · [版本历史](#版本历史与本地改动) · [命令行](#命令行与计划任务) · [数据目录](#数据目录) · [常见问题](#常见问题)

<br />

<img src="docs/images/installed-dark.png" alt="GTNH Mod Manager 主界面（已安装 MOD，暗色主题）" width="960" />

</div>

---

## 概述

GTNH Mod Manager 用于统一管理 GTNH（Minecraft 1.7.10）整合包之外自行添加的 MOD、资源包与光影。目录数据同步自 GTNH 中文 Wiki 的[可添加 MOD](https://gtnh.huijiwiki.com/wiki/可添加MOD)与[资源包与光影](https://gtnh.huijiwiki.com/wiki/资源包与光影)，并支持登记自定义来源。

| 能力 | 说明 |
| --- | --- |
| **双端协同管理** | 分别追踪客户端与服务端目录的安装版本、启用状态、更新锁定与重复 JAR 清理 |
| **内嵌 Wiki 与离线目录** | 在工具内直接浏览中文 Wiki 原网页并安装，网络受限时保留上次同步目录供离线使用 |
| **资源包与光影** | 支持 GitHub Releases 与 Modrinth 自动下载更新，内置 ZIP 结构静态校验 |
| **版本历史与本地改动** | 按文件 SHA-256 记录基准清单与每次操作差异，支持跨端批量归组与显式确认新基准 |
| **安全选版与备份** | 严格筛选 1.7.10 / GTNH 资产、拒绝静默降级，替换前校验文件并自动备份旧版 |
| **原生外观与列表** | 跟随系统 / 浅色 / 暗色主题切换；资源管理器风格列宽拖动、双击适配与截断悬停 |

> [!NOTE]
> 本工具仅管理额外内容，不安装整合包、不启动游戏。更新前请先关闭游戏或服务端；静态校验不能替代游戏内测试，核心 MOD 变更请谨慎操作。

---

## 界面预览

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/history-dark.png" alt="版本历史页（暗色主题）" />
      <br />
      <sub><b>版本历史与逐项结果（暗色）</b>：按单次批次归组双端操作，展示前后 SHA-256 差异</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/packs-light.png" alt="资源包与光影页（浅色主题）" />
      <br />
      <sub><b>资源包与光影管理（浅色）</b>：区分已安装、可添加、未受管与自定义源四页</sub>
    </td>
  </tr>
</table>

---

## 快速开始

1. 前往 [Releases](https://github.com/peco331/gtnh-extra-mod-manager/releases/latest) 下载 `GTNHModManager-v<版本>-win64.zip`（可对照同页 `SHA256SUMS.txt` 校验完整性），解压到任意可写目录。
2. 双击运行 `GTNHModManager.exe` 打开图形界面（命令行版本为 `gtnh-cli.exe`）。
3. 进入「设置」页填写客户端或服务端 `mods` 目录，或点击「智能识别实例目录」自动探测 Prism / MultiMC / HMCL 实例路径（仅使用单端时只填一端）。
4. 在「可添加MOD」或「资源包与光影」中直接安装条目；已有文件会自动扫描识别，未受管文件可在「未受管MOD」页关联已有条目、登记为自定义源或忽略。

> [!TIP]
> 升级新版本时保留程序同级的 `data/` 目录，直接覆盖 `GTNHModManager.exe` 与 `gtnh-cli.exe`。

---

## 功能说明

### 更新流程与安全边界

```mermaid
flowchart LR
    A["扫描本地目录"] --> B["查询上游并过滤 1.7.10 资产"]
    B --> C["展示更新计划并确认"]
    C --> D["下载校验与备份旧文件"]
    D --> E["安全落盘并写入操作历史"]
```

- **检查与计划更新**：「检查更新」仅查询已安装、已启用且未锁定的条目，「可更新」标记跨重启保留。「全部更新」与「更新选中」先列出更新计划表，确认后再下载替换。
- **状态区分**：查询失败、需手动处理、无法比较版本与未绑定下载源均单独标出，不归类为「已最新」；上游版本低于本地时不会自动降级。
- **选版规则**：GitHub 来源默认包含 Pre-release，排除明确标注其他 Minecraft 版本或 Fabric / NeoForge / Quilt 的构建；多 JAR 发布弹出资产选择窗，不猜测目标文件。
- **备份与恢复**：更新、删除或卸载前自动将旧文件备份到 `data/backup/`（默认每条目保留 3 份），支持按端别或双端同步回滚。

### 内嵌 Wiki 与自定义源

- 「可添加MOD」与「资源包与光影 → 可添加」默认内嵌中文 Wiki 原网页（依赖本机 Edge 或 Chrome），条目上实时叠加双端安装状态；网页不可用时可切换「离线目录」。
- 若站点触发 Cloudflare 人机验证，在工具弹出的专用浏览器窗口内完成验证，工具不会读取个人浏览器的配置或 Cookie。
- 支持添加 GitHub 仓库、本地文件夹与手动维护三种自定义源；CurseForge 等无自动下载接口的来源提供直达页面入口。

### 资源包与光影

- 自动安装到 `resourcepacks/` 与 `shaderpacks/`，ZIP 保持压缩；是否在游戏内选用由游戏设置控制。
- 支持 GitHub Releases 与 Modrinth 自动下载更新，安装前检查包结构（资源包顶层 `pack.mcmeta` / `assets/`，光影顶层 `shaders/`）。

### 版本历史与本地改动

- 「版本历史」页为所有受管 MOD、资源包与光影建立基于 SHA-256 的不可变清单，并记录每次受管变更的前后差异与逐项结果。
- 同一次批量更新或双端操作跨客户端、服务端及多种资源归入同一条历史记录。
- 仅在操作完整成功且读取无缺损时产生新方案版本并推进基准；部分失败、文件占用、目录暂不可用或无实际改动均如实留痕但不推进基准，目录暂不可用不误判为本地删除。
- 本地目录发生外部文件改动时，可在「版本历史」页核对差异后点击「记录当前改动」显式确认新基准。当前版本仅保存清单与操作历史，单文件恢复通过备份管理完成。

### 外观与列表交互

- 「设置」页提供「跟随系统」「浅色」「暗色」三种外观，标题栏与内嵌 Wiki 网页同步切换。
- 所有列表采用资源管理器「详细信息」视图行为：点击表头排序；每列（含最后一列）均可拖动分隔线调宽，超出时横向滚动；双击分隔线或右键表头适配完整内容；文字被截断时悬停显示全文；手动拖过的列宽自动保存。

---

## 命令行与计划任务

`gtnh-cli.exe` 与图形界面共用同一套核心逻辑与操作历史，适合日常终端操作或配合 Windows 任务计划程序执行。

| 命令 | 用途 |
| --- | --- |
| `gtnh-cli.exe` | 启动交互式菜单（含版本历史与本地改动入口） |
| `gtnh-cli.exe --check` | 非交互检查已安装 MOD 更新 |
| `gtnh-cli.exe --update-all` | 非交互更新全部可更新 MOD（双端归入单次批次历史） |
| `gtnh-cli.exe --packs-check` | 非交互检查已安装资源包与光影更新 |
| `gtnh-cli.exe --packs-update` | 非交互更新已安装资源包与光影（合并归入单次批次历史） |
| `gtnh-cli.exe --status` | 查看当前受管摘要、本地改动差异与操作历史 |
| `gtnh-cli.exe --history` | 输出完整版本清单摘要与操作历史记录 |

批量更新仅处理已安装条目；出现查询错误或更新失败时进程退出码为 `1`。

<div align="center">
  <img src="docs/images/cli-overview.png" alt="gtnh-cli.exe --history 实时输出示例" width="820" />
</div>

---

## 数据目录

默认位于程序同级的 `data/` 目录，可通过环境变量 `GTNHMOD_DATA_DIR` 指定路径；目标目录不可写时自动回退到 `%APPDATA%\GTNHModManager`。

| 路径 | 内容 |
| --- | --- |
| `config.json` | 目录路径、外观、GitHub Token、代理与 Cookie 设置（含凭据，请勿分享） |
| `mods_db.json` / `packs_db.json` | Wiki 目录缓存、自定义来源与用户绑定 |
| `installed.json` | 安装记录、远端版本缓存与更新锁定状态 |
| `history/` | 按内容哈希保存的不可变基准清单与操作历史（不含凭据与本机路径） |
| `backup/` | 旧版本文件备份（默认每条目保留 3 份） |
| `logs/operations.log` | 文本操作日志 |

迁移环境时请保留整个 `data/` 目录；仅重新扫描游戏目录无法还原自定义来源、锁定状态与历史记录。

---

## 常见问题

<details>
<summary><b>Wiki 刷新失败或遇到 Cloudflare 人机验证</b></summary>

- 打包版已内置 `curl_cffi` 与专用浏览器支持；仍被拦截时会在专用窗口中弹出验证页面，完成验证并保持窗口打开等待同步完成。
- 也可在「设置」页导入浏览器 DevTools 复制的 cURL Cookie，或离线导入本地 wikitext 文件。

</details>

<details>
<summary><b>GitHub API 限流或检查更新较慢</b></summary>

- 匿名访问 GitHub API 限额为 60 次/小时。可在「设置」页填写个人 GitHub Token 并点击「保存并测试 GitHub API」；默认缓存检查结果 6 小时。

</details>

<details>
<summary><b>已有文件未识别或版本显示未知</b></summary>

- 在「未受管MOD」或「资源包与光影 → 未受管」页中，可将文件关联到已有条目（记住文件名前缀别名）、登记为自定义条目，或忽略整合包内置模组。

</details>

<details>
<summary><b>更新时提示文件被占用</b></summary>

- 请先关闭 Minecraft 客户端或服务端后重试；已下载的文件保留在 `data/cache/`，重试时无需重复下载。若新旧 JAR 同时残留，右键该条目选择「清理重复jar」。

</details>

---

## 从源码运行

环境要求：Windows 10/11 + Python 3.10+（含 Tkinter）。

```powershell
py -3.10 -m pip install --user curl_cffi websocket-client Pillow
py -3.10 -m gtnhmod gui
py -3.10 -m gtnhmod cli
py -3.10 -m unittest discover -s tests
```

### 本地打包与自动发布

- 本地构建双可执行文件需安装 `pyinstaller`，运行 `scripts\build_exe.bat` 生成 `dist\GTNHModManager.exe` 与 `dist\gtnh-cli.exe`。
- 版本号统一维护于 [gtnhmod/\_\_init\_\_.py](gtnhmod/__init__.py)，变更记录见 [CHANGELOG.md](CHANGELOG.md)。
- 仓库配置了 [CI](.github/workflows/ci.yml)（每次推送/PR 在 Windows 运行全量单测）、[Secret scan](.github/workflows/secret-scan.yml)（Gitleaks 凭据扫描）与 [Release](.github/workflows/release.yml)（推送 `v*` 标签后自动校验版本号、执行单测与打包验收、生成 ZIP 与 `SHA256SUMS.txt` 并发布 GitHub Release）。
