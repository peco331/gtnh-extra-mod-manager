<p align="center">
  <img src="gtnhmod/assets/icon.png" width="84" height="84" alt="GTNH Mod Manager" />
</p>

<h1 align="center">GTNH Mod Manager</h1>

<p align="center">
  <a href="https://github.com/peco331/gtnh-extra-mod-manager/releases/latest"><img src="https://img.shields.io/github/v/release/peco331/gtnh-extra-mod-manager?label=Release&color=2f81f7" alt="Release" /></a>
  <img src="https://img.shields.io/badge/Windows-10%20%2F%2011-0078d4" alt="Windows 10 / 11" />
</p>

<p align="center">
  <img src="docs/images/installed-dark.png" alt="GTNH Mod Manager 主界面" width="920" />
</p>

GTNH Mod Manager 用于管理 GTNH（GregTech: New Horizons，Minecraft 1.7.10）整合包之外自行添加的 MOD、资源包和光影，提供 Windows 图形界面与命令行工具。目录数据来自 GTNH 中文 Wiki 的[可添加 MOD](https://gtnh.huijiwiki.com/wiki/可添加MOD)与[资源包与光影](https://gtnh.huijiwiki.com/wiki/资源包与光影)，也支持登记自定义来源。

本工具只管理额外内容，不安装整合包，也不启动游戏。更新前应先关闭游戏或服务端；核心 MOD 变更需在游戏内实测。

## 快速开始

1. 从 [Releases](https://github.com/peco331/gtnh-extra-mod-manager/releases/latest) 下载 `GTNHModManager-v<版本>-win64.zip`（可对照同页 `SHA256SUMS.txt` 核对哈希），解压到可写目录。
2. 运行 `GTNHModManager.exe` 打开图形界面（命令行工具为 `gtnh-cli.exe`）。
3. 在「设置」中填写客户端或服务端的 `mods` 目录，也可点击「智能识别实例目录」查找 Prism、MultiMC 或 HMCL 实例路径。只使用单端时只需填写对应一端。
4. 在「可添加MOD」或「资源包与光影」中选择条目安装。目录内已有的文件会自动扫描；未受管文件可在「未受管MOD」页关联已有条目、登记为自定义源或忽略。

升级版本时保留程序同级的 `data/` 目录，直接替换 `GTNHModManager.exe` 与 `gtnh-cli.exe`。

## 界面

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/history-dark.png" alt="版本历史（暗色主题）" />
      <br />
      <sub>版本历史（暗色主题）</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/packs-light.png" alt="资源包与光影（浅色主题）" />
      <br />
      <sub>资源包与光影（浅色主题）</sub>
    </td>
  </tr>
</table>

## 功能

### 更新与选版

- **检查与计划**：「检查更新」只查询已安装、已启用且未锁定的条目，「可更新」标记跨重启保留。「全部更新」和「更新选中」会先列出更新计划表，确认后再下载替换。
- **状态区分**：查询失败、需手动处理、无法比较版本和未绑定下载源均单独标出，不归为「已最新」。上游版本低于本地时不会自动降级。
- **资产筛选**：GitHub 来源默认包含 Pre-release，排除明确标注其他 Minecraft 版本或 Fabric、NeoForge、Quilt 的构建。同一发布包含多个难以区分的 JAR 时会弹出选择窗。
- **备份与恢复**：更新、删除或卸载前自动将旧文件备份到 `data/backup/`（默认每条目保留 3 份），支持按单端或双端还原。

### Wiki 目录与自定义源

- 「可添加MOD」与「资源包与光影 → 可添加」默认内嵌 GTNH 中文 Wiki 原网页（需要本机已安装 Edge 或 Chrome），在条目上叠加双端安装状态。网页不可用时可切换到「离线目录」。
- 遇到 Cloudflare 人机验证时，在工具弹出的专用浏览器窗口内完成验证；工具不会读取个人浏览器的数据或 Cookie。
- 支持添加 GitHub 仓库、本地文件夹和手动维护三类自定义源；CurseForge 等无自动下载接口的来源保留原页面入口，下载放入目录后重新扫描。

### 资源包与光影

- 自动安装到 `resourcepacks/` 与 `shaderpacks/`，ZIP 保持压缩；游戏内是否启用由游戏设置控制。
- 自动下载支持 GitHub Releases 与 Modrinth。安装前校验压缩包结构（资源包顶层需含 `pack.mcmeta` 或 `assets/`，光影顶层需含 `shaders/`）。

### 版本历史与本地改动

- 「版本历史」页按文件 SHA-256 为受管 MOD、资源包和光影保存基准清单，记录每次受管变更的前后差异与逐项结果。
- 同一次批量更新或双端操作会归入同一条历史记录。
- 仅在操作完整成功且文件读取无缺损时生成新方案版本并推进基准。部分失败、文件被占用或无实际改动时如实留痕但不推进基准；目录暂不可用时不误判为本地删除。
- 本地目录发生外部文件变更时，可在「版本历史」页核对差异后点击「记录当前改动」更新基准。当前仅记录清单与操作历史，单文件恢复通过备份管理完成。

### 外观与列表

- 「设置」页可选「跟随系统」「浅色」「暗色」，标题栏与内嵌 Wiki 网页同步切换。
- 列表交互与 Windows 资源管理器「详细信息」视图一致：点击表头排序；包括最后一列在内的每列都可拖动调宽，超出时横向滚动；双击分隔线或右键表头适配完整内容；文字截断时悬停显示全文。手动调整过的列宽会自动保存。

## 命令行

`gtnh-cli.exe` 与图形界面共用同一套逻辑和操作历史，可用于终端操作或配合 Windows 任务计划程序运行。

| 命令 | 用途 |
| --- | --- |
| `gtnh-cli.exe` | 启动交互菜单（含版本历史与本地改动入口） |
| `gtnh-cli.exe --check` | 检查已安装 MOD 更新 |
| `gtnh-cli.exe --update-all` | 更新全部可更新 MOD（无确认，双端归入同一次历史） |
| `gtnh-cli.exe --packs-check` | 检查已安装资源包与光影更新 |
| `gtnh-cli.exe --packs-update` | 更新已安装资源包与光影（无确认，合并归入同一次历史） |
| `gtnh-cli.exe --status` | 查看当前受管摘要、本地改动差异与近期历史 |
| `gtnh-cli.exe --history` | 输出版本清单摘要与完整操作历史 |

批量更新只处理已安装条目；出现查询错误或更新失败时退出码为 `1`。

<p align="center">
  <img src="docs/images/cli-overview.png" alt="gtnh-cli.exe --history 输出示例" width="820" />
</p>

## 数据目录

默认位于程序同级的 `data/` 目录，可通过环境变量 `GTNHMOD_DATA_DIR` 指定路径；目标目录不可写时回退到 `%APPDATA%\GTNHModManager`。

| 路径 | 内容 |
| --- | --- |
| `config.json` | 程序设置（目录路径与外观）及凭据配置（GitHub Token、代理与 Cookie，请勿分享） |
| `mods_db.json` / `packs_db.json` | Wiki 目录缓存、自定义源与用户绑定 |
| `installed.json` | 安装记录、远端版本缓存与更新锁定状态 |
| `history/` | 基准清单与操作历史（不含凭据和本机路径） |
| `backup/` | 旧版本文件备份（默认每条目保留 3 份） |
| `logs/operations.log` | 操作日志 |

迁移环境时应保留整个 `data/` 目录；仅重新扫描游戏目录无法恢复自定义源、锁定状态和历史记录。

## 常见问题

### Wiki 刷新失败或遇到 Cloudflare 验证

打包版内置了 `curl_cffi` 与专用浏览器支持。被拦截时会在专用窗口中打开验证页面，完成验证并保持窗口打开等待同步完成；也可在「设置」中导入浏览器 DevTools 复制的 cURL Cookie，或离线导入本地 wikitext 文件。

### GitHub API 限流

匿名访问 GitHub API 的限额为 60 次/小时。在「设置」中填写个人 GitHub Token 并点击「保存并测试 GitHub API」可提高限额；检查结果默认缓存 6 小时。

### 已有文件未识别或版本显示未知

在「未受管MOD」或「资源包与光影 → 未受管」中，可将文件关联到已有条目（记住文件名前缀别名）、登记为自定义条目，或忽略整合包内置模组。

### 更新时提示文件被占用

先关闭 Minecraft 客户端或服务端后重试；已下载文件保留在 `data/cache/`，重试无需重新下载。若新旧 JAR 同时残留，右键该条目选择「清理重复jar」。

## 从源码运行

需要 Windows 10/11 与 Python 3.10+（含 Tkinter）。

```powershell
py -3.10 -m pip install --user curl_cffi websocket-client Pillow
py -3.10 -m gtnhmod gui
py -3.10 -m gtnhmod cli
```

版本改动记录见 [CHANGELOG.md](CHANGELOG.md)。
