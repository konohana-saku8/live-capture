# 开发指南

## 环境

- **host（Windows）**：`.venv-host/` 用于跑测试（flask + waitress + websockets）；Node 用于前端构建。
- **手机**：`.venv` 是唯一装了 Flask 依赖的环境，跑服务用它；系统 python3 只装了 pip 和 websockets。
- 仓库有 `.gitattributes` 强制 LF——Windows checkout 出 CRLF 会让 Termux 脚本挂掉。**用 Edit 工具改过 `web/index.html` / shell 脚本后提交前要检查并还原 LF**。

## 三套测试（改动后都要跑）

| 测试 | 命令 | 覆盖 |
|---|---|---|
| 全量自测 | `PYTHONIOENCODING=utf-8 .venv-host/Scripts/python.exe selftest.py` | 260 项：协议解析、store、账号、房间、采集链路（mock WebSocket）、事件类型、按房间事件开关、定时调度、人气采样、历史导入（SC/上舰定位开播）、CPU 读数、HTML 断言 |
| pytest 测试集 | `.venv-host/Scripts/python.exe -m pytest tests/`（`test_flask_api.py` 单跑 35 项） | 共 116 项：路由行为、鉴权（header/query）、400 校验、SPA fallback、场次删除 / 下播归属 / 导出区间、日志下载，以及开播时段 / 动态计划 / 通知 / 人气采样 / 录像重传 / 播放地址等分文件测试 |
| CDP 界面检查 | `node .state/ui-check-flask.js`（先起本地服务） | 33 项：门禁、五页渲染、数据页两个标签、默认最新一页、往上滑追加、跟随按钮、动态面板、无 JS 异常、窄屏无溢出 |
| 测试源检查 | `node .state/ui-check-test-source.js`（先起测试源数据） | 24 项：uid=0 测试源、本地 MP4、复用数据、默认最新一页、往上滑追加、回放跟随当前弹幕在栏顶、测试源动态提示 |
| 账号上传回归 | `node .state/ui-check-accounts.js`（先起本地服务） | 7 项：上传 / 删除账号后列表仍为数组，不出现 3 条伪账号 |

注意：自测里同一房间的「开播」事件是跨阶段累计的，新增断言要用**差值**而不是绝对值。

## 改后端

- 业务层（store/capture/rooms/accounts/dynamics）保持框架无关，不要引入 Flask 对象。
- HTTP 层：新路由放 `app/api/` 对应域的蓝图；鉴权/错误/请求体统一走 `app/http.py`（`@body`、`ApiError`、`int_arg` 等）。配置类校验失败一律 400，不要让它变成 500。
- 改 `store.py` 表结构 → `MIGRATIONS` 加 `ALTER TABLE`，禁止重建表。
- `capture.py` 的关键不变量：
  - `live_only` 的连接门禁：`live_status==1 且 live_time>0`，探状态失败（异常）也当没开播——见 pitfalls.md 的两次幻影开播事故；
  - LIVE 推送与补记 3 分钟去重；
  - `store.insert_event` / `insert_danmaku` 的字段结构变了要同步 selftest 的桩数据。

## 改前端（Vue 3 + TS）

```bash
cd frontend
npm run build                              # 产物输出 ../web/dist/（入库）
# 或 node node_modules/vite/bin/vite.js build
```

- `web/dist/` 是**入库**的（部署可复现），但 `node_modules/` 忽略。
- 旧视觉口径在 `frontend/src/styles/legacy.css`（原样抽取，别随手重构）；增量修补写 `app.css`。
- 新图片/外部资源一律走 `CdnImg`（`referrerpolicy="no-referrer"` + 失败切 `/api/emote` 代理）。
- 页面交互约定：数据页 `/live` 是唯一的数据预览 / 管理入口（直播场次 / 场间、删除、按段导出；消息默认显示最新一页，往上滑追加更早；up 主动态也在该页的标签里）；采集器页 `/rooms` 只显示抓取状态与开关；新增宽页面内容宽 ≤1000px、按钮靠左，避免右侧悬浮元素遮挡（如适用）。
- 界面验证用 CDP 脚本（参考 `.state/ui-check-flask.js`）：断言元素存在/文案/无 `document.documentElement.scrollWidth > innerWidth` 溢出、无 JS 异常。**headless Chrome 最小窗口宽约 500px，390px 截图右边被裁是工具假象**，量 scrollWidth 判断。

## 本地测试源（uid=0）

没有真直播时，可以用一段本地 MP4 + 一场已有直播数据造一个测试源。它不连 B 站、不参与自动采集，
在「数据」页按普通场次播放和浏览。

```bash
.venv-host/Scripts/python.exe test_source.py \
  --video "D:/path/to/video.mp4" \
  --source-room 22748536 --source-index 1
```

- **默认写到 `.state/uitest/`，与正式 `data/` 隔离**；要写进正式库必须显式 `--data data`。
  测试源一旦进了正式库，服务就会把它当真采集器（探测开播、进推送），所以默认不这么做。
- 清理：`test_source.py --cleanup`（读 `--data`，默认清 `.state/uitest`），删掉配置条目 + 该房间
  的弹幕/SC/事件/录像记录 + 录像目录；要清正式库里的残留必须显式 `--data data`。
- 测试源房间号默认 `999999999`，uid=0；弹幕 / SC / 事件按视频时长线性缩放后复制。
- 视频默认硬链接进 `<data>/recordings/<room_id>/`（跨盘自动退化为复制）。
- 重复执行会先清掉该测试源房间的旧数据，不影响其他采集器。
- 后端一律用 `rooms.is_test_room(room)`（`uid <= 0`）判测试源，**任何要连 B 站的入口先短路**：
  开播探测 / 推送、动态轮询、定时抓取、`CaptureManager.start()`。新加外呼路径照着调。

## 添加新的数据源 / 子标签（采集器页）

1. `RoomPanel.vue` 局部标签：`button[data-sub="x"]` + 对应面板；
2. 后端补 `/api/...` 数据与按 `room_id`/`mid` 过滤；
3. store 加载分支补一行；
4. selftest / CDP 各补断言。

## 提交纪律

- 提交前确认：LF 无 CRLF、`git status` 无 node_modules/构建临时物混入。
- 一次功能一个提交，消息写清「做了什么 + 为什么」。
- 远端 `origin` 只用于备份与分享；发布仍是 scp 推文件（见 operations.md）。
