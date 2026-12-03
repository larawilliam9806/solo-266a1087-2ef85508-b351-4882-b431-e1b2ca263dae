# 单进程缓冲池 API（FastAPI）

一个单进程、多线程的固定大小页缓冲池服务。写入先留在内存，显式刷盘才落盘；
读页同时返回**当前修订号**与**已落盘修订号**；缓存满时按 LRU 换页，换页所需
刷盘失败会保留原页修改并返回换页失败；重启后从磁盘读回各页最后一次落盘的版本。

此外提供**临时页工作区 API**：外部排序等场景把装不进内存的中间结果暂存到独立
工作区，每个工作区沿用同样的页大小、缓存上限与 LRU 换页规则，换出的页可从磁盘
读回；工作区关闭即清空缓存并删除全部暂存文件，重启时清理遗留的临时页。

## 目录结构

```
app/
  config.py     环境变量配置（页大小、缓存页数、数据目录、初始故障参数）
  faults.py     磁盘写/删除故障注入（可运行时调慢/调失败）
  storage.py    本地磁盘页存储（每页一个文件，临时文件 + fsync + 原子 rename；
                工作区使用独立 _ws_<id> 子目录，支持整体 destroy 与启动清扫）
  pool.py       缓冲池核心：逐页锁、刷盘锁、LRU 淘汰与失败保留
  workspaces.py 临时工作区注册表：独立 storage+pool、关闭态拒绝新 I/O、
                在途操作计数、关闭清理与失败重试、启动遗留清扫
  schemas.py    请求/响应模型
  main.py       FastAPI 应用（create_app 工厂 + uvicorn 入口 app）
  tests/        pytest：语义、并发、故障、重启恢复、工作区、随机压力
Dockerfile      python:3.11-slim，单进程 uvicorn
docker-compose.yml
demo.sh         curl+jq 端到端演示（含慢盘、失败盘、换页失败）
demo_workspaces.sh  工作区端到端演示（换出读回、慢盘关闭、清理失败重试、重启清扫）
demo_advanced.py  带真实后台线程的演示（可直接看到同页再写不被阻塞）
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000，交互式文档在 /docs
```

停止并保留数据卷：`docker compose down`；连数据一起清掉：`docker compose down -v`。

### 可配置环境变量（docker-compose.yml）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BP_PAGE_SIZE` | 4096 | 固定页大小（字节），短写零填充，超长写入被拒绝 |
| `BP_MAX_CACHED_PAGES` | 3 | 内存中最多缓存多少个**不同的页** |
| `BP_DATA_DIR` | /data | 页文件目录（compose 中为命名卷） |
| `BP_WRITE_DELAY_SECONDS` | 0 | 每次磁盘写注入的延迟（秒），模拟慢盘 |
| `BP_WRITE_FAIL` | false | 为 true 时每次磁盘写直接失败，模拟坏盘 |

故障参数也可以在**运行时**通过管理接口修改，无需重启：

```bash
# 让磁盘写入变慢（每次写 2 秒）
curl -s -X POST localhost:8000/admin/faults \
  -H 'Content-Type: application/json' -d '{"delay_seconds": 2}'
# 让磁盘写入失败
curl -s -X POST localhost:8000/admin/faults \
  -H 'Content-Type: application/json' -d '{"fail": true}'
# 让工作区清理时的文件删除失败（用于演练关闭重试）
curl -s -X POST localhost:8000/admin/faults \
  -H 'Content-Type: application/json' -d '{"unlink_fail": true}'
# 恢复
curl -s -X POST localhost:8000/admin/faults \
  -H 'Content-Type: application/json' -d '{"delay_seconds": 0, "fail": false, "unlink_fail": false}'
```

## HTTP 接口

| 方法/路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 |
| `GET /pages/{page_id}` | 读页：返回 `revision`（当前修订）、`flushed_revision`（已落盘修订）、`dirty`、数据 |
| `PUT /pages/{page_id}` | 写页（内存），body 为 `{"text": "..."}` 或 `{"data_b64": "..."}`，修订号 +1 |
| `POST /pages/{page_id}/flush` | 刷盘；只确认本次实际写入的修订（`newly_flushed_revision`，无新修订时为 null） |
| `GET /stats` | 缓存页数、脏页数、缓存页 id 列表、故障状态 |
| `GET/POST /admin/faults` | 查看/修改磁盘故障注入（含 `unlink_fail` 删除故障） |
| `POST /workspaces` | 申请一个临时工作区，返回工作区编号（HTTP 201） |
| `GET /workspaces` | 列出仍登记在册的工作区（含 `closing` 中、等待重试的） |
| `GET /workspaces/{ws_id}` | 工作区状态与它自己的缓存统计 |
| `GET/PUT /workspaces/{ws_id}/pages/{page_id}` | 在指定工作区内读/写页，语义与普通页一致 |
| `POST /workspaces/{ws_id}/pages/{page_id}/flush` | 工作区页显式刷盘 |
| `POST /workspaces/{ws_id}/close` | 关闭工作区：拒绝新 I/O、等待在途换页、清缓存、删全部暂存文件 |

页 id 限制为安全的文件名（不含路径分隔符、不以 `.` 开头、长度 ≤128）。

## 临时页工作区（外部排序暂存）

工作区给外部排序这类“中间结果装不进内存”的场景提供独立暂存区：

- **申请与编号**：`POST /workspaces` 返回 `workspace_id`，之后凭编号读写
  `.../workspaces/{ws_id}/pages/{page_id}`。编号在本进程内单调不复用；进程重启后
  旧编号一律失效。
- **独立沿用原有规则**：每个工作区拥有自己的 `PageStorage`（数据卷下的
  `_ws_<ws_id>` 子目录）和自己的 `BufferPool`，页大小、缓存页数上限、LRU 换页与
  “脏页先刷后淘汰、失败保留修改”的规则与普通缓冲池完全一致，故障注入开关也是同一套。
- **页号互不干扰**：同一个页号在不同工作区、以及普通缓冲池里各有独立内容与独立文件。
- **换出后可读回**：缓存写满后 LRU 脏页刷到工作区自己的暂存文件并移出缓存，再次
  读该页时从磁盘读回（修订号取最后落盘版本）。
- **关闭语义**：`POST /workspaces/{ws_id}/close` 一旦开始，工作区进入 `closing`，
  该工作区的新读/写/刷请求一律返回 **409**；已在途的操作（包括卡在慢盘上的换页写）
  通过在途操作计数等待结束后，才清空内存缓存并逐个删除暂存文件（含遗留 `.tmp`），
  最后删除工作区目录并注销编号。关闭成功后数据卷里不会再留下该工作区的任何文件，
  其他工作区与普通页全程照常读写。
- **清理失败可重试**：删除失败（可用 `unlink_fail` 注入）时接口返回 **507**，
  工作区保留在 `closing` 状态、编号仍登记、文件原样保留；排除故障后用**同一编号**
  再次调用 close 即可完成清理。
- **重启清扫**：用原数据卷重启时，启动阶段会删除所有遗留的 `_ws_*` 目录（包括
  崩溃残留的临时文件），旧工作区编号失效；普通页文件不受影响、照常恢复。

### 工作区演示请求

```bash
# 1) 申请工作区
WS=$(curl -s -X POST localhost:8000/workspaces | jq .workspace_id)

# 2) 写页并刷盘，然后写满缓存把 LRU 页换出，再从磁盘读回
curl -s -X PUT localhost:8000/workspaces/$WS/pages/a -H 'Content-Type: application/json' -d '{"text":"alpha"}'
curl -s -X POST localhost:8000/workspaces/$WS/pages/a/flush
curl -s -X PUT localhost:8000/workspaces/$WS/pages/b -H 'Content-Type: application/json' -d '{"text":"bravo"}'
curl -s -X PUT localhost:8000/workspaces/$WS/pages/c -H 'Content-Type: application/json' -d '{"text":"charlie"}'  # 缓存上限 2 时换出 a
curl -s localhost:8000/workspaces/$WS/pages/a   # 从磁盘读回 alpha

# 3) 关闭：成功后 _ws_$WS 目录消失，旧编号返回 404
curl -s -X POST localhost:8000/workspaces/$WS/close

# 4) 清理失败与同编号重试
curl -s -X POST localhost:8000/admin/faults -H 'Content-Type: application/json' -d '{"unlink_fail": true}'
curl -s -X POST localhost:8000/workspaces/$WS/close   # 507，工作区保持 closing
curl -s -X POST localhost:8000/admin/faults -H 'Content-Type: application/json' -d '{"unlink_fail": false}'
curl -s -X POST localhost:8000/workspaces/$WS/close   # 200，清理完成
```

完整脚本：`bash demo_workspaces.sh`。慢盘下“关闭等待在途换页”的确定性时序演示见
仓库外实测脚本（见文末“实测结果”），测试用例见 `app/tests/test_workspace_concurrency.py`。

### 演示请求

```bash
# 1) 写 -> 读（revision=1, flushed_revision=0, dirty=true）
curl -s -X PUT localhost:8000/pages/p1 -H 'Content-Type: application/json' -d '{"text":"hello"}'
curl -s localhost:8000/pages/p1

# 2) 刷盘：newly_flushed_revision=1；再刷一次为 null（没有实际写入）
curl -s -X POST localhost:8000/pages/p1/flush
curl -s -X POST localhost:8000/pages/p1/flush

# 3) 第二次写后：revision=2, flushed_revision=1
curl -s -X PUT localhost:8000/pages/p1 -H 'Content-Type: application/json' -d '{"text":"world"}'

# 4) 慢盘下后台刷盘，同时同页再写（立即返回，不被磁盘 I/O 阻塞）
curl -s -X POST localhost:8000/admin/faults -H 'Content-Type: application/json' -d '{"delay_seconds": 3}'
curl -s -X POST localhost:8000/pages/p1/flush &      # 约 3 秒
sleep 1
curl -s -X PUT localhost:8000/pages/p1 -H 'Content-Type: application/json' -d '{"text":"v3"}'
wait

# 5) 坏盘：刷盘返回 507；缓存满后换页所需刷盘失败返回 503，原页修改保留
curl -s -X POST localhost:8000/admin/faults -H 'Content-Type: application/json' -d '{"fail": true}'
curl -s -X POST localhost:8000/pages/p1/flush        # 507
curl -s -X PUT localhost:8000/pages/pX -H 'Content-Type: application/json' -d '{"text":"x"}'  # 503（缓存满时）

# 6) 重启恢复：只有最后落盘的修订能被读回
docker compose restart bufferpool
curl -s localhost:8000/pages/p1
```

完整脚本演示：

```bash
bash demo.sh                         # 普通缓冲池：需要本机 curl、jq
bash demo_workspaces.sh              # 临时工作区全流程演示
python demo_advanced.py              # 需要 httpx（requirements 已含）
```

## 关键语义与实现说明

- **修订号**：每次 `PUT` 让该页 `revision += 1`，仅修改内存；`flushed_revision`
  只在刷盘成功后推进。读接口同时返回两者与 `dirty`。
- **刷盘只确认实际写入的修订**：响应里的 `newly_flushed_revision` 是本次真正写盘
  的修订；没有脏修订时不产生磁盘写，返回 null。磁盘写为“同目录临时文件 →
  flush/fsync → `os.replace` 原子替换 → 目录 fsync”，崩溃不会留下半页。
- **刷盘期间不阻塞其他页，也不阻塞同页再写**：
  - 注册表锁只保护页字典；每个页有独立 `RLock`，磁盘 I/O 不持页锁进行；
  - 每页另有一把 `flush_lock` 串行化该页的刷盘，保证修订按序落盘，慢刷盘不会
    被更快的新刷盘反超；
  - 慢刷盘进行中，同页新写入只走内存，立即返回（实测 1~3ms，刷盘本身约 3s）。
- **换页（淘汰）规则**：只有当前修订已经落盘的页才能离开缓存。缓存满时选 LRU
  受害者；若它是脏页，先在淘汰流程里刷盘，刷成功才移出缓存。刷盘失败时：
  受害者的数据、修订号、已落盘修订号全部不变，继续留在缓存，接口返回
  `503 replacement failed ... modifications were preserved`。
- **锁顺序**：全局统一为 `注册表锁 → 页锁`、`flush_lock → 页锁`、
  `flush_lock → 注册表锁`，不存在反向嵌套（压力测试曾暴露一处反向嵌套，已修复）。
- **重启恢复**：进程不持久化内存状态；重启后首次读页从对应 `.page` 文件载入，
  天然只有最后一次成功落盘的修订，未刷盘的修改不会出现。
- **单进程**：Dockerfile/Compose 只起一个 uvicorn 进程；阻塞型端点在线程池中
  并发执行，逐页锁模型即建立在这一前提下。不要用 `--workers >1` 水平扩容。

## 本地运行（无 Docker 时）

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
BP_DATA_DIR=./data BP_PAGE_SIZE=4096 BP_MAX_CACHED_PAGES=3 \
  uvicorn app.main:app --port 8000
```

`demo_advanced.py` 与测试需要额外的开发依赖：`pip install -r requirements-dev.txt`。

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest app/tests -q
```

覆盖：读写与修订号语义、刷盘确认范围、超长页拒绝、LRU 淘汰、脏页先刷后淘汰、
换页失败保留修改、刷盘失败保持脏页、重启恢复、非法页 id、慢盘下同页再写与
他页并发、刷盘修订有序、并发写修订连续、6 线程混合读写刷盘/故障的随机压力测试，
以及工作区专项：

- `test_workspaces.py`：独立工作区与页号隔离、换出后从磁盘读回、与普通缓冲池互不
  干扰、关闭拒绝新 I/O 并删除全部文件、清理失败保持 `closing` 且同编号重试成功、
  重启清扫遗留 `_ws_*`（含 `.tmp`）且普通页恢复、非法页号；
- `test_workspace_concurrency.py`：慢盘换页写在途时关闭必须等待且最终不留文件、
  关闭开始后的并发写全部被拒、两个工作区并发流量互不阻塞、失败后慢盘下重试关闭；
- `test_workspace_api.py`：上述语义的 HTTP 端到端验证（201/404/409/503/507 状态码）。

## 工作区实现要点与实测结果

实现要点：

- 工作区 = 独立 `PageStorage(root=data/_ws_<id>)` + 独立 `BufferPool`，因此页大小、
  缓存上限、逐页锁、LRU、刷盘锁、失败保留等规则原样复用，没有第二条换页路径。
- `WorkspaceManager` 用注册表锁保护工作区字典；每个工作区带状态位（`open`/
  `closing`）、条件变量和**在途操作计数**。每次读/写/刷进入时计数 +1、退出时 -1；
  关闭先把状态翻成 `closing`（新请求在计数入口即被拒绝，HTTP 409），再等待计数归零。
  慢盘上的换页写虽然已经离开了缓冲池自身的页锁，但仍算作一次在途操作，所以任何暂存
  文件都不会在写入过程中被删除。
- 计数归零后调用 `BufferPool.clear_cache()` 直接清空内存（工作区文件马上整体删除，
  脏页不需要刷盘），再由 `PageStorage.destroy()` 逐个 unlink 全部 `*.page`/`*.tmp`
  并 `rmdir` 目录；只有 destroy 成功才从注册表注销编号，失败则保留现场供同编号重试。
- 启动时 `PageStorage.sweep_workspace_dirs()` 只清理 `_ws_` 前缀目录，普通页文件与
  工作区目录平级存放、绝不动到；清扫绕过故障注入（故障标志只存在于进程内存）。

实测（本环境无 Docker 守护进程，使用本机 Python 3.11 + uvicorn 等价运行，
`BP_PAGE_SIZE=128 BP_MAX_CACHED_PAGES=2`，全部通过 `pytest` 与真实 HTTP 请求验证）：

1. **换出后读回**：写 a/b 并刷盘后写 c，LRU 页 a 被换出（缓存只剩 b、c），
   `GET /workspaces/1/pages/a` 从磁盘读回 `alpha`，`revision=flushed_revision=1`；
   同页号在第二工作区与普通缓冲池中分别读到各自独立内容。
2. **慢盘换页时关闭**：注入 1s 写延迟，后台线程发起触发换页的写，0.35s 后调用
   close——实测 close 等待 **0.65s** 直到在途换页写完成才返回 200，随后 `_ws_<id>`
   目录不存在，旧编号读/写/关闭均 404，普通池页面照常服务。
3. **清理失败重试**：开启 `unlink_fail` 后 close 返回 507，目录与文件原样保留、
   工作区处于 `closing`，期间新读/写返回 409；关闭故障后用同一编号重试 close 返回
   200，目录被删除。
4. **重启清扫**：在数据卷中预置 `_ws_6/`（含一个伪造的 `.tmp` 残留）和普通页
   `durable.page`，重启后所有 `_ws_*` 目录消失、旧编号 404，普通页按最后落盘修订
   正常恢复，新工作区可正常申请使用。
5. 全量测试：`python -m pytest app/tests -q` → **40 passed**（原 20 个用例无回归，
   新增 20 个工作区用例）。

## 已知限制 / 未完成事项

- 仅单进程；多进程/多机部署需要外部锁或重做存储层，当前不支持。
- 页 id 为受限字符串文件名，没有命名空间或目录分桶；超大页数量下目录与线性
  LRU 扫描会成为瓶颈。
- 故障注入是进程级开关（所有页/工作区统一延迟/失败），不能按页、按工作区或按
  概率注入。
- 没有后台异步刷盘线程：落盘只由显式 `flush` 或换页触发；进程被 SIGKILL 时
  未落盘修订按预期丢失（工作区则在下次启动时被整体清扫）。
- 工作区编号只在单进程内单调；重启后计数器从 1 重新开始，依赖启动清扫保证旧编号
  失效，编号本身不做跨重启持久化。
- 工作区没有配额/数量上限，极端情况下可创建大量工作区目录；暂未做鉴权与配额管理。
- 未做鉴权，管理接口可直接改变磁盘故障行为，只适合本地/受信网络演示。
- 本环境没有 Docker 守护进程，Dockerfile/compose 仅做了 YAML 语法与配置核对，
  未实际构建镜像；端到端实测是用本机 Python 虚拟环境等价运行完成的。
