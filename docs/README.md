# live-capture 文档

B 站直播弹幕 / SC / 礼物 / 动态采集服务，运行在手机 Termux 上，Flask 后端 + Vue 3 前端，数据落 SQLite，网页端管理与查阅。

## 预览

截图取自手机上正在跑的服务（400×860 视口），点开是原始尺寸。五个页面：仪表盘 / 数据 / 采集器 / 配置 / 日志，外加访问验证页；另有一个跟服务同口令的 `/sqlite/` 数据管理页（表浏览与编辑，未截图）。

图里登录用的 B 站账号，昵称与 uid 打了码（顶栏与配置页账号卡）；采集对象本身是公开的 up 主，昵称与房间号照原样保留。

### 访问验证

<table>
<tr>
<td align="center" valign="top"><img src="img/gate.png" width="240" alt="访问验证"><br><sub>访问验证</sub></td>
</tr>
</table>

服务默认要口令才能进，防止同一局域网里谁都能翻记录。口令存在手机 `data/config.json` 的 `token` 字段，页面上的「清除访问码」会把它一起抹掉（等于关掉门禁）。

### 仪表盘

<table>
<tr>
<td align="center" valign="top"><img src="img/home.png" width="240" alt="数据家底"><br><sub>数据家底</sub></td>
<td align="center" valign="top"><img src="img/home-storage.png" width="240" alt="存储构成"><br><sub>存储构成</sub></td>
</tr>
</table>

数据家底：总共记录了多少场、多少条、每场平均多少条，按房间分列。数字只统计场次区间内的记录，场间灌进来的零散弹幕不算在内。

同一页往下是存储构成：MP4 定稿 / FLV 原片 / SQLite / WAL 与日志各自的体积，SQLite 内部再按 `raw_json`、其它字段、SC、事件、索引拆开，最后是占用排行。手机空间吃紧时先看这一块；真要腾地方，用 [pctools](../pctools/README.md) 把老录像拉到 PC 上重压、逐项校验后回传，手机端只负责收发字节。

### 数据（回放与查阅）

<table>
<tr>
<td align="center" valign="top"><img src="img/live-calendar.png" width="240" alt="日历与场次"><br><sub>日历与场次</sub></td>
<td align="center" valign="top"><img src="img/live-stage.png" width="240" alt="播放器与三列弹幕"><br><sub>播放器与三列弹幕</sub></td>
<td align="center" valign="top"><img src="img/live-recordings.png" width="240" alt="本场录像文件"><br><sub>本场录像文件</sub></td>
</tr>
<tr>
<td align="center" valign="top"><img src="img/live-dynamics.png" width="240" alt="up 主动态"><br><sub>up 主动态</sub></td>
</tr>
</table>

日历上每一天标着当天几段，选日期 → 下方列出当天场次（直播间场次与「场间」分开算）。顶部能切 `直播场次` / `up 主动态` 两个标签，右侧按当前段导出 JSON / CSV。

选中一场就是回放台：MP4 播放器 + 三列并排的弹幕 / Super Chat / 直播间事件，按时间轴对齐。点某条消息可以跳到对应画面；只看某一列就取消另外两列的勾选。

播放器下方是本场录像文件：MP4 分 P 与 FLV 原片分开列，各自能单独删。分 P 是定稿产物；FLV 原片在 MP4 全部转成功后归档到 `data/cache/flv/`，只作留档，重跑 remux 时仍按归档路径读得到。

同一个页面的第二个标签：这位 up 主的 B 站动态，原文 + 译文，可手动抓取、按关键词搜、单独改译文。定时抓取的开关和时间在采集器页按 up 主分别设置。

### 采集器

<table>
<tr>
<td align="center" valign="top"><img src="img/rooms.png" width="240" alt="采集目标"><br><sub>采集目标</sub></td>
<td align="center" valign="top"><img src="img/rooms-capture.png" width="240" alt="直播采集配置"><br><sub>直播采集配置</sub></td>
</tr>
</table>

采集目标列表，绿点=采集中，红点=未采集。每个房间显示 UID / 房间号、累计开播与最近开播、动态条数与下次抓取时间；点开是这一间的实时统计（本次运行收了多少弹幕 / SC / 事件）与采集开关。

直播配置按 up 主保存：采不采直播间、只开播时采、开播自动录制与清晰度、开播推送，以及弹幕 / SC / 事件和事件类型（上舰、礼物、红包、入场、互动）逐项勾选。改完要点保存，且要停止再重新开始采集才生效。

### 配置

<table>
<tr>
<td align="center" valign="top"><img src="img/config.png" width="240" alt="账号池与采集参数"><br><sub>账号池与采集参数</sub></td>
<td align="center" valign="top"><img src="img/config-push.png" width="240" alt="推送配置"><br><sub>推送配置</sub></td>
</tr>
</table>

账号池只收 cookie CSV（Netscape 或扩展导出都行），对外只回 SESSDATA 掩码；下面是采集参数：压缩协议、心跳间隔、静默重连、监听地址与端口、访问口令。

全局配置可调整开播和动态检测间隔的默认下限。各直播间在采集器页单独设置开播检测时段、动态检查计划、飞书机器人（webhook + 签名密钥）和提醒类型。

### 日志

<table>
<tr>
<td align="center" valign="top"><img src="img/logs.png" width="240" alt="运行日志"><br><sub>运行日志</sub></td>
<td align="center" valign="top"><img src="img/logs-errors.png" width="240" alt="错误与堆栈"><br><sub>错误与堆栈</sub></td>
</tr>
</table>

日志按级别计数，每条带来源文件与行号；重启前的告警会保留下来并标注。可以按级别、关键词、时间筛选，也能下载完整日志。

错误默认展开完整 traceback，「复制这条（含堆栈）」直接拿去排查；页面上还有线程清单、磁盘、DB+WAL、RSS、ffmpeg 可用性这些运行时信息。

## 文档索引

| 文档 | 内容 |
|---|---|
| [architecture.md](architecture.md) | 进程 / 线程模型、模块分工、一条弹幕的完整路径 |
| [api.md](api.md) | 全部 HTTP 路由、鉴权方式、分页与参数语义 |
| [data-model.md](data-model.md) | SQLite 九张表（含人气采样、动态告警）、场次（场 / 场间 / 未分段）切分口径、迁移规则 |
| [operations.md](operations.md) | 部署到手机、更新发布、SSH 接入、灭屏保活、故障恢复 |
| [development.md](development.md) | 本地开发、三套测试、前端构建、改代码的约定 |
| [pitfalls.md](pitfalls.md) | 踩坑积累：B 站接口怪癖、Android 限制、工具链坑、历史 bug 复盘 |
| [pctools/README.md](../pctools/README.md) | PC 端重压录像：为什么走 HTTP 而不是 `adb pull`、编码参数、校验与回传 |

## 开播 / 动态推送

动态计划和手动检查共用一次抓取和入库。通知线程从本地数据库读取待发送动态。

1. 飞书群 → 设置 → 群机器人 → 添加「自定义机器人」，复制 webhook；
   开了「签名校验」的，把 secret 一起记下来。
2. 网页「采集器」页 → 选择对应直播间 → 飞书通知 → 填入 Webhook 和可选的签名密钥。
3. 在「动态」区选择全天检查或指定时段，再勾选「新动态提醒」并保存。指定时段使用北京时间，支持跨午夜，指定开始日期即可设置一次性时段。开播提醒在「飞书通知」区设置。

开播按场次的 `live_time` 去重，状态保存在 `data/notify-state.json`。动态首次检查建立基线，之后按房间与动态 ID 保存待发送项，飞书确认成功后更新发送状态。失败的项会重试，重启后仍然有效。

开播探测走 `getInfoByRoom`（`live_start_time` 是 epoch，能和采集线程的口径对上），
匿名即可；**动态接口对匿名请求常返回 code=0 但空列表**，所以动态推送需要在
配置页放一个 B 站账号（采集器本来也要用它防 412）。拿不到数据时日志会写
「拉取动态返回 0 条」，不会静默失败。

## 快速上手（AI 助手视角）

1. **改后端**：业务逻辑在 `store.py / capture.py / rooms.py / accounts.py / dynamics.py`，HTTP 层在 `app/`（Flask 蓝图）。改完必跑 `python selftest.py` + `python -m pytest tests/`（116 项；Flask 契约单跑 `tests/test_flask_api.py`）。
2. **改前端**：源码在 `frontend/`（Vite + Vue 3 + TS），构建产物输出 `web/dist/` 并入库。改完必跑 `node --check` 相关脚本 + CDP 界面检查。
3. **发布到手机**：scp 推文件 → 重启服务 → health 验证。详见 operations.md 与 `.skills/deploy-termux/`。
4. **排障**：先看 `data/service.log`（手机端）与 pitfalls.md 的历史案例。

## 一句话口径

- 数据只增不删（除非用场次删除接口）；服务重启自动恢复采集（`auto_start=true`）；
- 弹幕只按场次看，没有整库视图；采集器（up 主）级配置优先于全局；
- 线上以手机 Termux 里的部署目录为准，adb 只在 ssh 不可用时兜底。
