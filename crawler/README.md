# 更新可分解白名单

Python 3.10+，无需安装第三方依赖。在项目根目录运行：

```powershell
python crawler/update.py
```

脚本默认以 **预切桶全量模式（`full`）** 运行：读取现有 `RapidDisenchant_Data/DisenchantData.lua` 的物品 ID 密度，按每 800 条预切互不重叠的 ID 闭区间（约 **107 次轻量请求**，按默认 2 秒间隔约 **4 分钟**完成），**100% 精确、零漏检零误删**。

如果只想快速检查新补丁新增装备，可显式加上 `--incremental`（仅拉取新增 ID 并用计数 + 返回样本 ID 集合校验跳过未变动区间）：

```powershell
python crawler/update.py --incremental
```

如需通过 HTTP/HTTPS 代理访问，可使用 `--proxy` 指定代理地址（会覆盖环境变量与系统代理；未指定时默认兼容 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量及系统代理）：

```powershell
python crawler/update.py --proxy http://127.0.0.1:7890
```

`--proxy` 仅支持 `http://` 和 `https://` 协议（支持带认证的 `http://user:pass@host:port`）；终端输出与 `report.json` 会自动脱敏隐藏其中的用户名和密码。

常用调优参数：

```powershell
python crawler/update.py --workers 2 --delay 2 --retries 3
```

- `--workers`：范围 1–6，默认 2，设为 1 可退回串行。
- `--delay`：所有线程共享的全局请求启动基础间隔，默认 2 秒、最低 1 秒，并带轻量随机抖动；遇瞬态错误自动指数退避并临时拉长全局间隔，连续成功后缓慢恢复。
- `--retries`：瞬态网络/SSL 断连及 HTTP 429/5xx 的重试次数（默认 3）。

不要让两个进程同时写入同一个运行目录或插件数据文件。单个查询失败后会取消其余排队任务，旧插件数据不会被失败结果覆盖。

## 工作原理

脚本访问 Wowhead 正式服列表页 `https://www.wowhead.com/items/quality:2:3:4`，使用筛选 ID `161`（玩家可用）、`8`（可分解）以及 `151`（物品 ID 区间）分段抓取，涵盖武器、护甲与专业装备（工具/配饰，不加 `195` 以避免 Wowhead 将专业装备排除）：

- **Item ID 分段替代装等二分**：不再按 `type × slot × min-level/max-level` 拆分，既无需手工维护装备类型/部位映射表，也彻底避免了装等筛选触发的 40+ MB 奖励变体展开，单页 gzip 体积保持在 ~100–260 KB。
- **三种运行路径**：
  1. **有基线的全量校准（默认，存在现有 `.lua` 基线）**：按历史密度每 800 条预切互不重叠的闭区间（约 107 次请求，~4 分钟）并行校验，超限时单桶自动二分，100% 精确覆盖新增与移除。
  2. **快速增量模式（`--incremental` + 存在基线）**：先查 `ID > 上次最大ID` 拉取新增装备；再校验 `[1, 上次最大ID]` 的 `items found` 总数且确认截断页返回的 1,000 条 ID 全部命中本地基线——两者都满足则跳过该区间，否则按中位数二分定位并仅重抓有差异的小区间。
  3. **冷启动全量（无基线）**：从 ID 1 开始按自适应滑动窗口推进，尾部通过开放区间 `ID > cursor` 自动判终，无需写死最大 ID 上限。
- **极简 JSON 缓存与断点续传**：解析完 `listviewitems` 后立即丢弃原始 HTML，只将 `{url, ids, excludedIds, rawCount, totalFound, truncated}` 写入 `crawler/outputs/<run_id>/<hash>.json`（全量缓存仅几 MB）；仅在解析失败或遇 4xx 拒绝时保存 `last_error.html` 与诊断响应头（`server`、`cf-ray` 等）。
- **Keep-Alive 连接复用**：直连与 HTTP 代理均按线程复用 HTTPS/CONNECT 持久连接，减少重复 TLS 握手与瞬态断连。
- **严格不绕过限制**：遇到 `403` 或验证码/挑战页面立即停止，保留旧数据并在 `report.json` 记录诊断信息。

失败后按终端输出的运行目录继续，直接命中本地 JSON 缓存跳过已完成区间（日志明确区分 `[cache]`、`[fetch]`、`[skip]`）：

```powershell
python crawler/update.py --resume crawler/outputs/<run_id>
```

## 更新已安装的插件

可直接指定游戏中的数据文件：

```powershell
python crawler/update.py --output "D:/World of Warcraft/_retail_/Interface/AddOns/RapidDisenchant_Data/DisenchantData.lua"
```

请先安装完整插件。更新后输入 `/reload`；首次安装新增文件后建议重启游戏。界面显示抓取开始时间（UTC），便于检查加载的数据版本。

结果写入 `RapidDisenchant_Data/DisenchantData.lua`（仅存 `[itemId] = true` 白名单；游戏内图标、名称、装等和鼠标悬停提示全部由客户端原生 API 实时读取，不依赖爬虫保存 HTML 详情）。

## 单元测试（不联网）

```powershell
python -m unittest discover -s crawler -p "test_*.py" -v
```
