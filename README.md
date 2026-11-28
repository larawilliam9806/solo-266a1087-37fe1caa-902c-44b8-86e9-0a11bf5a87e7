# 值班告警抑制台

值班员在网页上上报服务故障/恢复，系统按服务依赖表抑制级联告警：服务故障时沿依赖链查找仍在故障的上游，有则暂缓通知，无则立即通知；某服务恢复后**只为该服务的直接或间接下游**重新判断补发，无关链路上的故障不重新排查。支持整份依赖表的"提交校验 → 待确认 → 确认启用"两阶段换表。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
```

打开 http://localhost:8000

### 本地运行

```bash
pip install -r requirements.txt
python run.py          # 或 gunicorn -b 0.0.0.0:8000 --workers 1 --threads 8 run:app
```

> 状态保存在进程内存中，必须以**单 worker** 运行（可多线程）。

### 运行测试

```bash
pip install pytest
python -m pytest tests/ -q
```

## 功能规则

| 场景 | 行为 |
| --- | --- |
| 服务故障，无故障上游 | 立即通知，进入网页收件箱 |
| 服务故障，存在故障上游（含传递上游） | 暂缓通知（抑制） |
| 某服务恢复 | 仅为该服务的**直接/间接下游**中仍故障且已无故障上游者补发，无关链路不排查 |
| 同一次恢复上报 | 共用的上游链路只遍历一次（整图单次故障传播 BFS），不按下游逐个重复遍历 |
| 故障上游仍在 | 下游继续暂缓；同一轮故障每个服务最多通知一次 |
| 同一服务一次故障 episode | 最多通知一次；恢复后再次故障可重新通知 |
| 提交依赖表 | 先校验（格式、有环则拒绝），通过后进入"待确认"，反向依赖索引随表一并备好 |
| 校验 / 待确认期间 | 故障和恢复继续按**原表**（及其常驻索引）处理 |
| 确认换表 | 按**整份新表 + 当时故障状态**计算补发，新表/索引、后续上报所用依赖数据与本次补发原子生效 |
| 换表失败（如确认时发现环） | 沿用原表，本次换表不留下任何通知 |

### 复杂度与常驻空间

- 常驻辅助数据只有正向、反向两份邻接表，空间 **O(V+E)**（V 为服务数、E 为依赖边数），不保存传递闭包。
- 一次恢复上报 = 一次下游闭包 BFS + 一次全图故障传播 BFS，整体 **O(V+E)**；同一份共享上游链在同一次上报中不会被多个下游反复遍历。
- 待确认表在提交时即完成索引构建，确认时无需再做图计算（仅复核无环）。

## 依赖表格式

行格式（`A -> B` 表示 A 依赖 B，即 B 是 A 的上游）：

```
web -> db
web -> cache
db -> disk
standalone        # 单独一行：无依赖服务
# 井号开头为注释
```

或 JSON：`{"dependencies": {"web": ["db"]}}`、`{"edges": [["web", "db"]]}`、`{"web": ["db"]}` 均可。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 网页控制台 |
| GET | `/api/state` | 状态快照（服务/两表/收件箱） |
| POST | `/api/fault` | 上报故障 `{"service": "web"}` |
| POST | `/api/recovery` | 上报恢复 `{"service": "web"}` |
| POST | `/api/table/submit` | 提交并校验依赖表 `{"text": "..."}` |
| POST | `/api/table/confirm` | 确认启用待确认的表 |
| POST | `/api/table/discard` | 放弃待确认的表 |
| POST | `/api/inbox/clear` | 清空收件箱 |
| POST | `/api/reset` | 重置全部状态 |

## 项目结构

```
app/
  alert_core.py   # 核心告警逻辑（纯 Python，与框架解耦）
  routes.py       # Flask 路由
  templates/index.html
run.py            # 入口，暴露 gunicorn 需要的 app
tests/            # pytest 测试（31 个用例）
Dockerfile / docker-compose.yml
```
