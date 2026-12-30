# 更新可分解白名单

Python 3.10+，无需安装第三方依赖。在项目根目录运行：

```powershell
python crawler/update.py
```

默认使用 3 个 Python 线程，并行处理类别/品质查询树，无需 Go 或第三方库。可调整为：

```powershell
python crawler/update.py --workers 3 --delay 1
```

如需通过 HTTP/HTTPS 代理访问，可使用 `--proxy` 指定代理地址（会覆盖环境变量与系统代理；未指定时默认兼容 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量及系统代理）：

```powershell
python crawler/update.py --proxy http://127.0.0.1:7890
```

`--proxy` 仅支持 `http://` 和 `https://` 协议（支持带认证的 `http://user:pass@host:port`）；终端输出与 `report.json` 会自动脱敏隐藏其中的用户名和密码。

`--workers` 范围 1–6，设为 1 可退回串行。`--delay` 是所有线程共享的请求启动间隔，默认 2 秒、最低 1 秒，不是每个线程各自的限速。线程数限制同时工作的查询树；实际请求并发可能更低。网络等待可重叠，但不会承诺按线程数等比例提速，解析、大页面、全局限速和查询树不均衡仍会影响耗时。遇到限流应增加间隔或减少线程，而不是继续提高并发。

正在运行的旧进程不会自动切换：先按 Ctrl+C 停止，等待进程退出，再使用原运行目录继续：

```powershell
python crawler/update.py --resume crawler/outputs/<run_id> --workers 3 --delay 1
```

不要让两个进程同时写入同一个运行目录或插件数据文件。单个查询失败后取消排队任务，其余线程停止继续发起查询；已发出的请求需要返回或超时，旧插件数据不会被失败结果覆盖。

脚本仅访问 Wowhead 正式服的武器和护甲列表，固定要求“玩家可用 + 可装备 + 可分解”，覆盖优秀、精良、史诗品质。使用此前爬虫确认过的筛选 ID：161、195、8，其中可分解为 `8=1`。这些 ID 和页面格式未来可能变化，需要维护；数据来源为第三方，并非游戏官方保证。

结果写入 `RapidDisenchant_Data/DisenchantData.lua`，作为按需加载数据子插件随主插件发布，不需要旧仓库或旧插件的全局变量。插件只显示白名单中收录的装备；未收录或数据未生成时不放行。

## 流程与失败恢复

- 按类别和品质开始查询；达到 1000 条或发现截断标记时，按类型、再按部位拆分，必要时继续二分物品等级区间（0–9999，使用页面确认的 `min-level` / `max-level` 字段）。
- 等级筛选可能展开同一物品的多条奖励变体，先按物品 ID 去重，再判断唯一 ID 数量是否达到保守上限。白名单以基础 ID 为粒度，不区分奖励变体。
- 单一物品等级仍截断，或拆分结果未包含父查询中已有的物品，则停止，避免发布已知不完整结果。不假定分页可以绕过上限。
- 不绕过验证码或访问限制；遇到永久 4xx、挑战页面、无法解析的数据会立即停止。对瞬态网络/SSL 断连及 HTTP 429/5xx 默认指数退避重试 3 次（可通过 `--retries` 调整，默认启用 gzip 压缩传输）。
- 成功解析的 HTML 缓存在 `crawler/outputs/<run_id>/`，报告为 `report.json`。
- 所有查询成功且结果非空后，才原子替换插件数据；此前失败不修改旧数据。
- 默认全局请求启动间隔 2 秒，可用 `--delay 3` 调整，不允许低于 1 秒；各线程共用限速器。

失败后按终端输出的运行目录继续，复用成功缓存：

```powershell
python crawler/update.py --resume crawler/outputs/<run_id>
```

恢复运行会混用上次缓存和本次结果，只适合短期失败重试。日常获取最新数据应不带 `--resume`，开启全新抓取。

## 更新已安装的插件

可直接指定游戏中的数据文件：

```powershell
python crawler/update.py --output "D:/World of Warcraft/_retail_/Interface/AddOns/RapidDisenchant_Data/DisenchantData.lua"
```

请先安装完整插件。更新后输入 `/reload`；首次安装新增文件后建议重启游戏。界面显示抓取开始时间（UTC），便于检查加载的数据版本。

## 限制

当前采用旧脚本中的类型、部位映射，不在每次更新时自动解析 `Filter.init`。父子查询包含校验可发现部分映射过期问题，但不能证明 Wowhead 没有未标记的遗漏。新的类型、页面格式、结果上限或筛选语义变化，需要维护脚本。绑定装备不额外排除，物品变体和角色技能限制仍由游戏最终判断。

实抓校验已补充旧映射未包含的武器类型 17（例如物品 280300，Phalanx Spear）。发生父子查询不一致时，错误信息会列出部分遗漏 ID，便于检查映射变化。

单元测试（不联网）：

```powershell
python -m unittest discover -s crawler -p "test_*.py" -v
```

实现参考了用户提供的 `ChenBonBon/bonbon-wow-interfaces/crawler` 的筛选字段和抓取流程；此处为独立实现，不依赖该仓库运行。
