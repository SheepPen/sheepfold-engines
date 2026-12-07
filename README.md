# sheepfold-engines

SheepFold 的**服务器端引擎**（单文件 Python，只用标准库）。

## 用哪个

**`sheepfoldd.py`** —— 现在唯一在维护的引擎（v0.2.0）。
旧的二进制（release 里的 `sheepfoldd-linux-*`）与 `main.py` / `rf2333.py` 已于 2026-12-08 废弃：
那套的接口与 App 期望不一致（没有 thinking 事件、轮次上限直接中断、错误不透明）。

## 跑起来

```bash
python3 sheepfoldd.py --host 0.0.0.0 --port 8765 --token '<TOKEN>' --data /var/lib/sheepfoldd
```

生产用 systemd（App 的「一键部署」就是这么装的）：

```ini
[Unit]
Description=SheepFold Engine
After=network-online.target
[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/sheepfoldd.py --host 0.0.0.0 --port 8765 --token <TOKEN> --data /var/lib/sheepfoldd
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
```

依赖：**只要 python3**，不需要 pip install。

## 接口（App 用这套）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/ping` `/health` | 版本、运行时长、会话数 |
| POST | `/v1/turn.start` | `{sessionId, text, context?, model?}` |
| GET | `/v1/events?sessionId=&fromSeq=` | SSE，事件带单调 `seq`，可断点重放 |
| GET | `/v1/sessions` | `lastSeq`/`lastAt`/`preview`/`running` |
| GET | `/v1/history` `/v1/context` | 历史与上下文 |
| POST | `/v1/session.adopt` | 把手机端回合推进来 |
| POST | `/v1/stop` | 停止当前轮 |
| GET/POST | `/v1/models` | 模型清单（App 推送，OpenAI 兼容） |

事件：`reasoning`（思考增量）、`delta`（正文）、`tool.request`、`tool.result`、
`turn.end`（**总带 `ok` 与 `error`**）。

## 为什么重做

旧引擎是二进制、源码不在仓库，出问题只能靠猜：没有思考事件、上限直接中断不给 `turn.end`、
错误不透明、协议漂移（`/v1` 拼错就 404）。新的单文件可读可改，`python3` 直接跑。

## 环境变量

`SF_PORT` `SF_HOST` `SF_TOKEN` `SF_DATA` `SF_WORKDIR` `SF_MAX_TURNS`(24)
`SF_TURN_TIMEOUT`(1800) `SF_SHELL_TIMEOUT`(120)
