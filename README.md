# resource-scheduler

单机重任务调度器。把"跑十几分钟、吃一两个 G 内存"的活儿从交互会话里搬出来：提交即返回任务号，跑完再取结果。

**它不判断产物对不对**，只决定什么时候跑、同时跑几个、跑了多久、吃了多少内存。

## 为什么需要它

长任务直接在调用方里跑，会稳定出现四种事故：

| 现象 | 原因 |
| --- | --- |
| 调用方超时，进程被收走 | 十几分钟的任务塞进一次工具调用 |
| 中断后从第一步重跑 | 没有断点，中间产物白做 |
| 多个任务并行，反而全部变慢 | 单机内存被打满，FOP 这类单线程引擎开始换页 |
| 谁都说自己跑完了 | 用"文件大小"判断成功，截断的报告当成品 |

## 它做什么

```
request ──► 队列 ──► 准入 ──► 阶段执行 ──► 校验 ──► 清单
                      ▲                                │
                      └──── 资源画像 / 内容缓存 ◄──────┘
```

- **队列**：持久化到 `.scheduler/state.json`，进程重启、会话关闭都不丢；提交即返回 `job_id`。
- **准入**：按资源档位限并发（默认 heavy 1 / light 2 / batch 2），并要求可用内存 ≥ 预期峰值 × 1.15 + 地板。不够就排队，并写明"需要 X / 当前 Y"。等太久自动把预期峰值降一档重试。
- **执行**：每阶段独立子进程，脱离调用方终端；中断后从已完成的阶段续跑。
- **监控**：每 5 秒采样子进程峰值内存与页数进度；页数长时间不涨只标记，不杀进程。
- **画像**：跑完把实测内存/耗时/页数入账，下次 `estimate` 直接给历史值，不再拍脑袋。
- **清单**：成功后在产物旁写 `<basename>.job.json`，含输入与产物 SHA256、实测资源、预期偏差。验收方可以据此判断"这份产物是不是排队跑出来的"。

## 快速开始

```bash
cp types.example.json types.json
echo hello > input.txt

python3 scheduler.py request --type example --name demo \
  --param input=input.txt --param out=out/demo
python3 scheduler.py status
python3 scheduler.py result <job-id>
python3 scheduler.py verify-manifest out/demo/demo.job.json
```

`request` 会自动拉起后台 worker（队列空后自行退出），不需要另开终端守着。

## 内存看板

队列卡在“内存不足”时，用来看清是谁占着内存、关掉谁：

```bash
pip install psutil
python dashboard.py            # http://127.0.0.1:8770/
```

![内存看板](assets/dashboard.png)

- **按应用聚合**：5 个 `chrome.exe` 只算一行，不按进程列。
- 直接读调度器的 `state.json`，显示队列在等什么、还差多少 MB。
- 结束一个应用后，worker 在下一轮轮询（5–10 秒）就会自动重试。
- 保护机制：系统进程（`svchost`、`lsass` 等）、调度器自己的 worker 与运行中的作业、看板自身的祖先链都不可结束；IDE、终端、浏览器内核标“谨慎”。
- 只监听 `127.0.0.1`；`--no-kill` 开只读模式。

内存条的语义是「总量 = 已用 + 保留地板 + 可分配」，地板是留给系统和你的，不是已用。

## 手动调整队列顺序

队列不一定按提交时间跑。看板的「队列」面板里可以直接拖，或者点每行的 ▲▼：

![队列顺序](assets/queue-order.png)

调整写进 `state.json` 的 `rank`，调度器派发时 `rank` 优先于 `--priority`；
新提交的任务没有 `rank`，排在已排过的后面，按优先级和创建时间。命令行里等价：

```bash
python scheduler.py reorder <id-1> <id-2> <id-3>
```

顺手关掉占内存的应用之后，下一条会按你排的顺序自动开跑。正在运行的任务不参与排序，
要换掉它只能先 `cancel`。

## 定义自己的任务类型

`types.json` 里一个类型就是"一条命令序列 + 怎么判成功"：

```json
{
  "render-report": {
    "slot": "heavy",
    "mem_mb": 2048,
    "shape": "report",
    "inputs": ["{source}"],
    "outputs": { "pdf": "{out}/report.pdf" },
    "stages": [
      { "name": "transform", "slot": "light", "mem_mb": 512,
        "command": ["xsltproc", "{source}", "{out}/report.fo"],
        "output": "{out}/report.fo", "verify": "exists" },
      { "name": "render", "slot": "heavy", "mem_mb": 2048,
        "command": ["fop", "{out}/report.fo", "{out}/report.pdf"],
        "output": "{out}/report.pdf", "verify": "pdf",
        "page_pattern": "Rendered page #(\\d+)" }
    ]
  }
}
```

| 字段 | 作用 |
| --- | --- |
| `slot` | `heavy` / `light` / `batch`，决定并发档位 |
| `mem_mb` | 该类型的预期峰值内存，用于准入 |
| `shape` | 画像分组键；不同体量的活儿应分到不同 shape |
| `inputs` | 参与内容哈希的文件，决定能不能命中缓存 |
| `outputs` | 清单里登记的产物 |
| `verify` | `exists` 或 `pdf`（校验头尾结构） |
| `page_pattern` | 从日志里抓进度的正则 |

`{param}` 占位符来自 `--param key=value`；未定义的占位符会直接报错，不会替换成空串。

## 命令

| 命令 | 说明 |
| --- | --- |
| `request --type T --param k=v` | 提交，立即返回 |
| `status [--json]` | 队列、阻塞原因、进度 |
| `result [id]` | 结果与清单 |
| `estimate --type T --param k=v` | 查历史实测，提交前先看一眼 |
| `profiles` | 全部画像 |
| `verify-manifest <path>` | 重算产物哈希 |
| `cancel <id>` | 取消并清理 |

## 已知限制

1. 单机单 worker；多机需要自己加队列后端。
2. 峰值内存靠采样，很短的阶段可能采不到（记 0，不参与估算）。
3. 缓存只按内容哈希判定，不感知外部依赖变化；依赖外部资源时把它加进 `inputs`。
4. 只在 Windows 和 Linux 上测过；进程/内存采样两套实现见 `available_mb` / `peak_mem_mb` / `pid_alive`。

## 与闭环工作流的关系

这个调度器只负责"重任务什么时候跑"。诊断、方案确认、修复、验证、人工验收与合入是另一套流程，
可以配合 [`closed-loop-skills`](https://github.com/dsjsunu/closed-loop-skills) 使用，但两者互不依赖：
调度器不知道你在修什么，闭环流程也不需要知道任务排了多久。

MIT License
