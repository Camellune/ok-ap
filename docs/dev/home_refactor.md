# 家园操作与调度

任务继续在 [src/config.py](../../src/config.py) 注册，任务类和配置入口保留在 [src/tasks/onetime/](../../src/tasks/onetime/)。
[家园模块](../../src/home/)负责跨帧操作和业务调度，由当前运行的任务提供取帧、输入和计时能力。
队列和订单共用建筑导航、配方操作和开工确认，各自决定访问顺序、领取条件和重试方式。

## 调用关系

实线表示直接调用，虚线表示通过 `DailyFeature` 调用已注册任务。每次运行创建家园操作对象，任务结束后释放。

```mermaid
flowchart TD
    Daily[HomeDailyTask] --> Harvest[收菜]
    Order[HomeOrderTask] --> Harvest
    Order --> Board[看板与背包]
    Order --> Scheduler[订单调度]
    Scheduler --> Planner[整单规划]
    Scheduler --> Workshop[订单选料与领取]
    Queue[HomeProductionTask] --> Runner[队列排产]
    Daily -.-> Hatch[HomeHatchTask]
    Daily -.-> Incubate[HomeIncubateTask]
    Hatch --> Collector[孵化领取]
    Incubate --> Refill[逐桩补蛋]
    Refill --> Collector
    Workshop --> Panel[生产面板]
    Runner --> Panel
    Runner --> Nav[建筑导航]
    Scheduler --> Nav
    Collector --> Nav
    Panel --> Nav
```

## 模块分工

| 模块 | 负责的操作 |
|---|---|
| [buildings.py](../../src/home/buildings.py) | `BuildingNavigator` 进入列表、检查遮挡、识别可见建筑、双向翻页、打开和关闭详情 |
| [production.py](../../src/home/production.py) | `ProductionPanel` 绑定导航器与目标建筑，查找配方、切换页签和品质、读槽位、设置数量、核对开工结果 |
| [queue.py](../../src/home/queue.py) | `QueueRunner` 根据已解析的用户队列逐行排产、腾位、切换建筑和跨轮重试。通过回调通知任务更新进度 |
| [harvest.py](../../src/home/harvest.py) | `claim_home(task)` 退出建筑列表、关闭升级弹窗、收取建筑和牧场产物。家园每日和订单各调用一次 |
| [hatch.py](../../src/home/hatch.py) | `HatchCollector` 遍历孵化柱、避开通知遮挡、处理误入讨伐后的恢复。领取结果无法核实时抛出 `HatchClaimFailed` |
| [incubate.py](../../src/home/incubate.py) | `HatchIncubator` 复用领取流程，在离开每座桩之前按顺序补蛋，处理星结卡提示并核实入队 |
| [reading.py](../../src/home/reading.py) | 批量 OCR、简繁与空白归一化、比例解析、画面读取异常 `HomeReadError` |
| [inventory.py](../../src/home/inventory.py) | `HomeInventory.scan(items)` 只访问所需分类，跨页按物品 ID 去重，返回库存计数 |
| [orders/board.py](../../src/home/orders/board.py) | 读取订单、复核提交按钮，按看板剩余数量确认交单 |
| [orders/planner.py](../../src/home/orders/planner.py) | `inventory_items` 和 `plan_orders` 计算所需物品与完整可交订单，仅依赖标准库和静态数据 |
| [orders/scheduler.py](../../src/home/orders/scheduler.py) | `OrderProduction` 在本轮缓存建筑位置，按可用库存和建筑安排并行制作、估算领取时间 |
| [orders/workshop.py](../../src/home/orders/workshop.py) | `OrderWorkshop` 使用生产面板核对木材、微粒与本轮批次，确认完成后领取 |

### 与其他目录的边界

- `src/tasks/onetime/` 保留已注册的任务类、配置读取、进度展示和任务间编排。
  孵化任务直接继承 `BaseGameTask`。家园每日继续通过 `DailyFeature`
  选择只领取或领取后补蛋，再按需买种子，保留账号覆盖与恢复。
  一键日常仍只对 `HatchClaimFailed` 截图并尝试归位。
  买种子、地图传送和页面拓扑保持原位。
- `src/data/home_*.py` 保留建筑、配方、订单索引和队列格式。
  编辑器与任务直接调用 `parse_production_queue`，
  按 `InvalidProductionQueue.field/position` 展示现有译文。
  建筑或配方无效时提示具体行，读取损坏的方案时维持原队列。
  方案文件仍由 `src/core/queue_plans.py` 管理。
- `src/image/` 保留单帧识别。
  `home_items.py` 提供图标加载、纹理匹配和画面缩放，
  `home_recipes.py` 核对选料弹窗、选中边框和原料数量红字。
  等待、翻页和点击由 `src/home/` 完成。
- `tools/home/`、`assets/home/` 与模板保持原位。继续区分完整配方、队列可选配方和订单确定性配方。元素石炉可用背包图标核对订单配方，仍不出现在生产队列菜单。

## 关键接口与行为

### 建筑导航只负责到达和核验

`BuildingNavigator(task)` 提供进入列表、读取当前屏、单步滚动、打开指定候选格和关闭详情等动作。
候选格只代表位置，必须在详情页用同一帧确认建筑与队列。调用方决定访问顺序和结束页面。

| 调用方 | 遍历规则 | 退出或恢复 |
|---|---|---|
| 孵化 | 从当前屏向下，按行列倒序，最多三座，每座最多领取四次。启用自动孵蛋后在同一次访问中补满空位 | 误退到外层时丢弃旧坐标，只重扫一次。完成后回主界面 |
| 生产队列 | 先复用已打开的目标建筑，再查当前屏，必要时回顶向下找。返回列表后重新核对剩余格子 | 允许下一行复用详情。满槽时可以领取已完成的旧成品腾位 |
| 订单 | 按计划单向建立本轮位置索引，记录同类候选。回到前页时先回顶再定位 | 满槽换候选，不领取旧队列。生产结束回家园，再按计划数量交单 |

导航和面板持有同一个宿主任务，轮询使用 `task.loop(...)`，计时使用 `task.active_time()`。保留取消信号和暂停语义。
收菜进入家园时显式使用 1.5 秒导航间隔。订单其余页面使用 0.45 秒间隔，快速滚动仅在订单宿主上生效。

### 自动孵蛋

孵化桩按五列展示奇波蛋。`src/image/home_hatch.py` 通过巢右下角的麦秆定位，滚动后只读完整格子。
本桩的蛋会移到列表前部并出现状态条或完成标记。其他桩的蛋仍在原位置，列表上可能没有标记。
任务会跳过本轮已放入的蛋，遇到无法从列表判断的蛋时查看右页。只有选中光圈、特殊标志设置、星结卡用量、
「开始孵化」和空位数都符合预期，才点击一次开始。右页显示「取消孵化」时不会提交。

只有点击开始后，任务才检查弹窗的孵化和星结卡消耗文字。先勾选「本次登录不再提示」，在新帧看到已勾选才确认。
连续两帧确认空位恰好减少一格后，再从重排后的列表取下一颗。超时后保留现场，不重复提交。

### 生产面板统一确认开工，调用方分别记账

队列和订单先按各自规则选料。队列按剩余目标限制最大值，订单直接填写计划数量并允许游戏下调。
两者都调用 `ProductionPanel.start_batch`，传入配方 `recipe` 和计划数量 `requested`。
`quantity_mode` 分别使用 `"maximum"` 和 `"direct"`。`selection_ok` 只检查当前帧的额外选料条件。
订单传入选料前的空槽数 `expected_free`，队列省略该参数。

1. 点击前确认建筑、配方、所选品质或材料、数量稳定且无红字。队列要求至少一个空槽，订单还要求空槽数与选料前一致。短暂读数失败只允许重新核验同一预览。
2. 记录空槽数和预期新槽位置，点击一次。等空槽数稳定且恰好减少一格，再核对新槽的总量与实际预览数量相等。
3. 成功返回 `StartedBatch(slot, quantity, started)`。队列只按确认数量增加 `scheduled`。订单按确认数量扣料，剩余批量重新排队，只有本轮对应槽位全部完成并确认领取后才增加产物库存。

点击前发现缺料时抛出 `InsufficientMaterials`，队列据此决定是否刷新品质，订单停止这次排产。
点击后无法确认时抛出独立的 `BatchUnconfirmed`。队列将该行标为 `UNCONFIRMED` 并停止重试该行，订单中止本轮生产。两边都不重复点击。用户取消继续向上传播。

例如订单计划制作 5 次，游戏只允许开工 3 次。
确认新槽后只扣 3 次所需的原料，余下 2 次待排。
读到 `2/3` 时继续等待，确认领取后才按配方的单次产量乘以 3 计入可用库存。

### 订单库存以单次运行为界

订单看板的首次扫描返回 `BoardScan(orders, known_stock, submitted)`，分别表示缺料订单、仍有效的已知库存和本次提交数。任何交单都会使本次扫描的库存提示失效。
无缺料订单直接结束，否则只扫描缺失的背包物品。规划先整单预留，缺料回滚。仅在开启转换且确实缺矿时核对微粒并重算。
最后一轮只检查提交按钮和剩余单数，达到计划数量即停。库存、楼位、运行中批次和预计领取时间均限本轮使用。

## 扩展与回归

新增需要访问建筑的任务时，把遍历规则放在调用方。仅需开工时使用生产面板，避免依赖队列行或订单批次。
[依赖测试](../../tests/test_home_architecture.py)会检查模块导入方向。
共享组件不导入任务入口、GUI 或业务调度，订单与队列互不导入。
新增配置和识别资源时继续遵守[目录职责](development.md#目录职责)和[配方提取约定](development.md#家园配方和生产队列)。

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
uv run --locked python -m unittest discover -s tests -p "test_home*.py"
uv run --locked python -m unittest `
    tests.test_daily_feature tests.test_task_login_patch `
    tests.test_seed_shop_task tests.test_extract_home tests.test_extract_recipes
```

实机检查重点包括建筑翻页后定位、订单与队列的不同满槽行为、收菜弹窗和暂停恢复。
