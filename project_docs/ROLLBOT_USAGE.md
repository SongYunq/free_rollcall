# rollbot 使用与学习说明

`rollbot` 是仓库中**完全独立**的自动轮询签到学习工具，用于学习轮询调度、人数阈值判定、数字签到与雷达签到接口流程，以及纯标准库 HTTP 与 Chrome DevTools Protocol (CDP) 登录实现。

本工具不修改仓库中既有的只读命令行（`free_rollcall_cli.py`、`rollcall_service.py`、`go-cli/`）与各端代码。仅供技术交流与个人学习使用，请遵守学校相关管理规定与教学秩序。

## 运行环境

- **零第三方依赖**：仅依赖 Python 3.9+ 标准库即可运行与测试（例如 macOS 自带 `python3`）。
- **浏览器登录**：默认自动查找本机 Chrome / Chromium 并通过 CDP 登录；若本机无 Chrome 且环境中已安装 Playwright，也可自动回退或通过 `--auth-backend playwright` 指定。

## 账号准备

默认读取程序同目录（仓库根目录）下的 `account.json`，也可通过 `--config-dir <目录>` 指定其他目录中的 `account.json`：

```json
{
  "username": "你的学号或邮箱",
  "password": "你的密码"
}
```

当指定位置缺少 `account.json` 时，程序会自动创建空白模板文件并提示填写，绝不覆盖已有配置。查看 `--help` 或参数校验错误时不会读取账号或启动浏览器。

## 快速开始

```bash
# 1. 查看帮助（不读取账号、不登录）
python3 -B rollbot.py --help

# 2. 推荐先用演练模式测试：每 5 秒检查一次，人数达到 50% 时仅打印模拟结果
python3 -B rollbot.py -i 5 -t 50 --dry-run

# 3. 正式运行（支持百分比符号，如 60%）
python3 -B rollbot.py -i 5 -t 60%

# 4. 仅监控指定课程 ID
python3 -B rollbot.py -i 3 -t 50 --course-id 110405

# 5. 交互终端下不传 -i / -t 时，程序会引导手动输入 A 和 B
python3 -B rollbot.py

# 6. 遇到学校要求验证码或额外认证时，显示浏览器完成验证
python3 -B rollbot.py --show-browser -i 5 -t 50
```

按 `Ctrl+C` 可立即中断等待、输出本次统计摘要并以退出码 `130` 退出。

## 参数说明

| 参数 | 含义 | 说明 |
| --- | --- | --- |
| `-i`, `--interval` | **参数 A（轮询间隔秒数）** | 必须大于 0，支持整数或小数（如 `5`、`2.5`） |
| `-t`, `--threshold` | **参数 B（人数百分比阈值）** | 范围 `0`~`100`，支持 `50` 或 `50%` |
| `--course-id` | 指定单门课程 ID | 默认不传，监控当前所有活跃签到 |
| `--dry-run` | 演练模式开关 | 达到阈值后仅打印判定和签到码，不发送 `PUT` 请求 |
| `--config-dir` | 账号目录 | 指定包含 `account.json` 的目录 |
| `--browser` | 浏览器路径 | 手动指定 Chrome / Chromium 可执行文件 |
| `--show-browser` | 显示浏览器窗口 | 遇到验证码或滑块时在网页中完成验证 |
| `--auth-backend` | 认证后端 | 可选 `auto`（默认）、`chrome`、`playwright` |
| `--max-polls` | 最大轮询次数 | 到达指定次数后自动退出，适合单次观察或测试 |

## 核心判定与执行机制

1. **周期轮询**：每 A 秒请求 `GET /api/radar/rollcalls`，筛选出处于进行中（`in_progress` / `active` / `ongoing` 且未过期）且本人尚未签到的活动。
2. **人数比例判定**：
   - 数字签到优先按 UTC 日期查询 `GET /api/timetable_rollcalls`，若未命中或缺少名单则回退 `GET /api/rollcall/{id}/student_rollcalls`。
   - 对 `student_rollcalls` 按学生去重统计 `signed / total`，使用 `Decimal` 做精确比较：`signed * 100 >= B * total`。
   - 当 `B = 0` 时无需等待名单人数即触发；当 `B > 0` 但无法获取有效名单或总人数为 `0` 时，采取保守策略继续等待。
3. **签到提交与防重保护**：
   - **数字签到**：拿到非空 `number_code`（保留前导零）后发送 `PUT /api/rollcall/{id}/answer_number_rollcall`，随后只读回查确认本人状态。
   - **雷达签到**：调用 `PUT /api/rollcall/{id}/answer`，先发送两个探测点并读取服务端返回的 `distance`，利用平面两圆求交计算最多两个候选坐标继续提交。
   - **其他类型**（如扫码点名、普通点名）：打印提示并标记跳过。
   - **幂等与容错**：禁止自动跟随 3xx 登录跳转；会话失效时自动重登并恢复；若 `PUT` 请求出现超时、5xx 或回查暂未确认，标记为 `待确认` 并在后续轮询仅做只读观察，绝不盲目重复提交 `PUT`。

## 模块结构与源码学习路线

建议按以下顺序阅读代码，理解一个完整自动轮询 CLI 的分层设计：

| 模块 | 核心职责 | 学习要点 |
| --- | --- | --- |
| [rollbot.py](../rollbot.py) | 命令行启动入口 | 薄入口封装 |
| [rollbot/cli.py](../rollbot/cli.py) | 参数解析、交互引导与信号处理 | `argparse` 校验、`SIGINT` 优雅唤醒退出、终端级别着色 |
| [rollbot/store.py](../rollbot/store.py) | 账号文件定位与模板管理 | `O_CREAT | O_EXCL` 原子创建、大小上限与敏感信息隔离 |
| [rollbot/models.py](../rollbot/models.py) | 领域模型与纯函数规则 | 状态拆分（活动状态 vs 本人状态）、UTC/北京时间边界、`Decimal` 阈值比较 |
| [rollbot/radar.py](../rollbot/radar.py) | 雷达双点测距与求解 | 局部平面经纬度投影、两圆交点解析几何（参考 `KrsMt-0113/XMU-Rollcall-Bot` MIT 实现） |
| [rollbot/client.py](../rollbot/client.py) | 标准库 HTTP 客户端 | `HTTPRedirectHandler` 拦截 302、共享 `CookieJar`、只读回查确认 |
| [rollbot/auth.py](../rollbot/auth.py) | 本机 Chrome CDP 与认证状态机 | 纯标准库 RFC 6455 WebSocket 帧编解码、绕过代理访问回环端口、防误注入源校验 |
| [rollbot/engine.py](../rollbot/engine.py) | 轮询状态机引擎 | 生命周期状态追踪、`DONE_UNCERTAIN` 只读升级、自动重登计数保护 |

## 离线测试

测试套件全部基于本地回环服务和内存桩对象实现，不读取真实 `account.json`，也不请求学校服务器：

```bash
python3 -B -m unittest discover -s tests -p 'test_rollbot*.py' -v
```
