# 订单处理系统

面向校内义卖、社团预定的订单登记系统。提供线上预订登记、取货号分配、订单台账与标签导出，
不含在线支付：登记不收款，现场取货结算。

## 功能

- 商品展示：分类、规格、库存、截止时间、图片与缩略图
- 用户端：手机号注册登录、购物车、预订登记、取消、候补名单（waitlist）、想要（want）
- 排队与限流：放行队列（queue）、按 IP 的分桶限流（ratelimit）、访问记录
- 管理端：商品增删改、订单状态、优惠券、公告、用户封禁、申诉处理、CSV 导出
- 订单标签：按订单批量排版为四联标签 PDF
- 手表端：面向小屏的简化页面（`/w`）
- 健康检查：`/healthz`

## 快速开始

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
bash install.sh       # 检查依赖 + 写入演示数据（密钥、8 款示例商品、占位图、管理员口令）
PORT=8101 python3 app.py
```

打开 http://127.0.0.1:8101/ 。管理员口令在首次运行时打印，同时保存在 `pass.txt`（权限 600）。
管理入口：`/admin`。

## 目录结构

```
app.py              启动入口（Flask 应用工厂在 shop/__init__.py）
shop/store.py       数据层：SQLite(SQLCipher) 表结构、商品、订单、用户、配置
shop/web.py         页面与 JSON 接口
shop/watch.py       手表端页面
shop/assets.py      图片与静态资源
shop/label.py       订单标签导出
shop/queue.py       放行队列
shop/ratelimit.py   限流
shop/dbx.py         加密数据库连接
tools/              初始化、缩略图、图标、标签渲染、自检、压测等脚本
static/             页面模板、样式、前端依赖（htmx、pico）
```

## 配置

通过环境变量覆盖默认值：

| 变量 | 说明 | 默认 |
|---|---|---|
| `PORT` | 监听端口 | `8101` |
| `SHOP_SECRET` | 会话签名密钥 | 自动生成并存入 `data/.session_secret` |
| `AFU_DB_KEYFILE` | 数据库密钥文件路径 | `data/.dbkey` |
| `SHOP_SMS_LOG_ONLY` | 置 `1` 时短信只写日志，不实际发送 | 未设置 |
| `SHOP_PUSH_CMD` | 通知推送脚本路径，留空则不推送 | 空 |
| `SHOP_WORDLIB` | 取货主码词库目录（`idioms.txt`、`poems5.txt`） | 空 |
| `LABEL_OUT_DIR` | 标签 PDF 输出目录 | `out/labels` |

短信、推送均为可选集成，未配置时对应功能跳过。

## 数据

- 全部业务数据位于 `data/`（默认不入版本库），首次运行由 `tools/init_demo.py` 生成示例数据。
- 数据库使用 SQLCipher 整库加密，密钥文件 `data/.dbkey` 缺失时服务拒绝启动。
- 上线前请删除示例数据，并将 `data/`、`pass.txt` 加入备份策略。

## 许可证

MIT
