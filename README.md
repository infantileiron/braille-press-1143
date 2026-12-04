# 点阅制版·盲文清样承印商推荐

七人无障碍出版工作室需把多版本清样在截止前交师傅触读。承印商分别具备中文、英文及双面码点设备，历史履约和班日产能随合同变化，需要给打样员备选名单与可锁定产量。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `VN-101`。异常样例命令报告结构化输入错误。

## 业务流程

- 08:45 为中文双面 30 页触读清样录入最迟出样时间。
- 08:50 初排采用预计出样与供方履约率，自动排除设备和当天页量不足。
- 08:55 值班员查看不同合同归属的备选名单，比较关闭多样性重排的结果。
- 09:10 为 PRF-11 承诺 VN-101 的 30 页，记录预计出样时间。
- 09:15 新单再次重排，已承诺页数实时扣减。
- 09:20 若稿号退回，按工单号释放承诺，再将名单交给触读组。

## 整批分单与确认

- `plan_batch`：截稿前几张清样一起送印时整批分单，每张清样不拆印，尽量多让稿子按时出样，避免逐张选头名挤掉只有一家能接的稿子。别单先锁了量时，在 `previous` 传入上一版分单（稿号 → 承印商）重算：先保按时出样的张数，再尽量少换承印商。
- `confirm_batch`：确认时原分单还能按期交就整批锁量，否则一页也不锁；一次请求含多批也同样整批锁定或整批不锁。确认超时后重试同一方案不重复扣页，后续推荐自动扣掉已锁页数。

样例见 `examples/plan.json` 与 `examples/confirm.json`。

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
