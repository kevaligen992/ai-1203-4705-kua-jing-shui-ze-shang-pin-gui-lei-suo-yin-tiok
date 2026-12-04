> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 跨境税则商品归类索引（`customs_hs_bulletin`）

面向外贸关务合规复核专员的纯 Python 3.11 标准库后端服务。系统处理跨境税则子目修订增量包、双版本影子归类比对与作废裁定撤单回滚，所有持久化基于 SQLite WAL 与原子临时文件替换快照，零第三方依赖。

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 初始化基线并演示增量影子比对
PYTHONPATH=src python3 -m customs_hs_bulletin init-demo

# 正常归类检索与审计回执生成
PYTHONPATH=src python3 -m customs_hs_bulletin classify --query "冰鲜大西洋鲑鱼三文鱼"

# 执行作废裁定撤单（范围感知缺口合并；同工单重复执行返回原回执、不重复换版）
PYTHONPATH=src python3 -m customs_hs_bulletin revoke --file sample_data/ruling_revocations.json

# 脏数据与空命中安全退化演示
PYTHONPATH=src python3 -m customs_hs_bulletin dirty-demo

# 重启回读持久化状态
PYTHONPATH=src python3 -m customs_hs_bulletin status

# 启动 HTTP JSON 服务（默认端口 18324）
PYTHONPATH=src python3 -m customs_hs_bulletin serve --host 0.0.0.0 --port 18324
```

## HTTP 接口概览

- `GET /healthz`：健康检查与 SQLite WAL 日志模式确认
- `GET /routes`：查看全部已注册路由
- `GET /api/v1/status`：查询正式/影子世代、撤单版本与批次记录
- `POST /api/v1/ingest`：接入税则修订增量包并输出重复键冲突与生效窗重叠告警
- `POST /api/v1/shadow/publish`：按指定生效日期构建正式版或影子版索引世代
- `POST /api/v1/shadow/compare`：双版本影子归类比对与税率跳变裁决
- `POST /api/v1/rulings/revoke`：执行作废裁定撤单；按范围感知合并保留后续有效裁定、用有效旧裁定补缺口；同一 `ticket_id` 超时重试返回原回执且不重复换版；作废裁定写入持久墓碑，增量包重传也不会重回候选
- `GET /api/v1/rulings/revocations`：列出全部撤单工单原回执与范围合并裁决明细
- `POST /api/v1/classify`：执行章目 BM25 与品名语义校准融合归类并写审计回执（归类世代与撤单版本在同一版本锁内绑定，回执依据同版）
- `GET /api/v1/audit`：列出历史审计回执
