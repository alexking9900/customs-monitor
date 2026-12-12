# 港澳海关监控 —— 云端部署包

把这个文件夹里的内容上传到云端，脚本就会**每天自动运行，电脑关机也没关系**。

当前部署包位置：`C:\Users\Alex\Desktop\DEEPSEEK\云部署\`

---

## 三种路线怎么选

| 方案 | 费用 | 电脑关机可跑 | 难度 | 适合 |
|---|---|---|---|---|
| **A. GitHub Actions**（推荐） | 免费 | ✅ | 中（照下面 7 步做） | 想零成本、不想买服务器 |
| **B. 腾讯云函数 SCF** | 免费额度内 | ✅ | 中高（要额外配对象存储存状态） | 国内网络访问更稳 |
| **C. 轻量云服务器** | 约 ¥50-70/月 | ✅ | 低（会 ssh 就行） | 想最省心、可接受付费 |

> 建议直接走 **方案 A**：完全免费、不用信用卡、不用买服务器，做一次就长期有效。
> 如果发现 GitHub 访问不稳定，再考虑方案 B 或 C。

---

# 方案 A：GitHub Actions（推荐，免费）

## 部署包里的文件

| 文件 | 作用 |
|---|---|
| `hk_customs_monitor.py` | 主脚本（和本机版本一致，自动读取云端注入的密钥） |
| `config.json` | 过滤配置（SendKey 留空，改由 GitHub Secrets 注入，更安全） |
| `seen_urls.json` | 已推送记录（带上本机现有记录，避免云端首次运行重复推送历史新闻） |
| `requirements.txt` | 纯标准库，无需第三方依赖 |
| `.github/workflows/customs-monitor.yml` | 定时任务定义（默认每天香港 07:37 / 15:47 / 21:30，时段可配置，见「推送时间配置」） |
| `.gitignore` | 忽略缓存/锁文件 |
| `archive/` | **每日 markdown 存档**（脚本自动生成并提交回仓库，见下文「每日存档」一节） |

**监控的四个来源**：香港海关（search.gov.hk 政府新闻公报）、澳门海关（customs.gov.mo 執法行動）、
星岛日报（官方新闻 sitemap，标题/标签含「海關」且命中共用关键词的查获类报道）、
香港电台 RTHK（官方全文 RSS `c_expressnews_*.xml`）。
星岛用 sitemap 而非其站内搜索，因为其搜索页是 JS 动态渲染且 robots.txt 不允许抓取 `/search`。
RTHK 同理用官方 RSS 而非其站内搜索（搜尋页同样是 JS 渲染，直接抓只能拿到空壳）。
⚠️ **RTHK 只在北京时间「境外节点」可达**：该站对大陆出口是全域名阻断的（本机、国内云函数
都拿不到），所以只有 GitHub Actions 上这一源会生效；本机/SCF 运行时它会报抓取失败，但
「单个来源失败不影响其他来源」，其余三个源照常推送。
⚠️ **它是快照式补充**：即时新闻 RSS 一次只回约 20 条（约覆盖最近 3 小时），而本监控每天只在
你设定的时段执行，所以抓不到两次运行之间的全部 RTHK 新闻；香港海关官方源才是长时窗兜底。

RTHK 来源可在 `config.json` 里调：

| 配置项 | 默认 | 说明 |
|---|---|---|
| `rthk_enabled` | `true` | 是否抓取香港电台 |
| `rthk_urls` | `["https://rthk.hk/rthk/news/rss/c_expressnews_clocal.xml"]` | RSS 地址列表，可加 `c_expressnews_greaterchina.xml`（大中华）等 |
| `rthk_max_age_days` | `2` | 只保留最近 N 天发布的新闻 |
| `rthk_max_items` | `10` | 该来源单次推送最多多少条 |
| `rthk_snippet_chars` | `500` | 摘要从 RSS 正文截取多少字 |

## 操作步骤（8 步）

### 第 1 步：注册/登录 GitHub
打开 https://github.com ，没有账号就注册一个（免费）。

### 第 2 步：新建私有仓库
右上角 **+** → **New repository**
- Repository name 填 `customs-monitor`
- 选择 **Private**（私有，别人看不到）
- 勾选 **Add a README file**（随便有个初始文件）
- 点 **Create repository**

### 第 3 步：上传 4 个普通文件
进入刚建的仓库 → **Add file** → **Upload files** →
把「云部署」文件夹里的这 4 个文件拖进去：
```
hk_customs_monitor.py
config.json
seen_urls.json
requirements.txt
```
拖完点下方 **Commit changes**。

### 第 4 步：手工创建隐藏文件（网页拖拽传不了）
**Add file** → **Create new file**，在文件名框里**直接输入**下面这个带斜杠的完整路径
（GitHub 会自动建目录）：

第 1 个文件，文件名填：
```
.github/workflows/customs-monitor.yml
```
然后把本机 `云部署\.github\workflows\customs-monitor.yml` 的内容**全文复制粘贴**进去 → Commit。

第 2 个文件，文件名填：
```
.gitignore
```
内容粘贴本机 `云部署\.gitignore` 的内容 → Commit。

### 第 5 步：填入 SendKey（密钥独立保存，不进代码）
仓库页面 → **Settings** → 左侧 **Secrets and variables** → **Actions** →
**New repository secret**
- Name 填：`SERVERCHAN_SENDKEY`
- Secret 填：你的 Server酱 SendKey（就是现在 config.json 里那个 `SCT...`）
- 点 **Add secret**

> 如果你也用 PushPlus，再建一个名为 `PUSHPLUS_TOKEN` 的 secret。

### 第 6 步：允许工作流写回状态（重要）
仓库页面 → **Settings** → 左侧 **Actions** → **General** →
拉到最下面 **Workflow permissions**，选择：
- ✅ **Read and write permissions**
- 然后点 **Save**

> 这一步是让脚本能把 `seen_urls.json`（已推送记录）提交回仓库。若不设置，
> 每次运行都记不住已推送内容，会**重复推送**同一条新闻。

### 第 7 步：启用并测试
- 点仓库上方 **Actions** 标签 → 若提示需要启用，点 **I understand my workflows, go ahead and enable them**
- 左侧点 **Customs Monitor** → 右侧 **Run workflow** → 绿色按钮 **Run workflow**
- 等约 1-2 分钟，刷新页面，点进这次运行记录，可以看到脚本输出；
  **此时微信应该收到推送**（若当下确实没有新内容，则不会推送，属正常）
- 回到仓库首页，应能看到新出现的 **`archive`** 文件夹（里面有当天的 md 存档）；
  若没有，说明「保存已推送记录与每日存档（写回仓库）」这一步没成功，见第 6 步的权限设置

### 第 8 步：完成，之后全自动
之后每天**按你设定的推送时段**（默认香港时间 07:37 / 15:47 / 21:30，见下方「推送时间配置」）自动运行，你的电脑可以关机、可以不在线。
每次运行会把 `seen_urls.json`、`monitor.log` 和当天的 `archive/2026-XX-XX.md` 存档提交回仓库
（顺便让你能在网页上直接看日志和存档）。

---

## 每日存档（自动写 markdown，历史可回看）

脚本每次运行都会把**本次新抓到**的条目按天写成一个 markdown 文件，并随状态一起提交回仓库，
所以在 GitHub 网页/手机 App 上就能翻看历史，不需要自己整理。

| 文件 | 内容 |
|---|---|
| `archive/2026-09-10.md` | 当天所有新发现的条目（香港海关 / 澳门海关 / 星岛日报 / 香港电台分节，按运行时间分组） |
| `archive/index.md` | 存档总目录：每天一行（日期 / 条数 / 链接） |

一天的存档长这样：

```markdown
# 港澳海关查获信息 · 2026-09-10

> 自动存档：每次运行把新抓到的条目追加到这里，同一天内按链接去重。
> 本日累计 4 条；所有日期的目录见 [index.md](index.md)。

## 08:31 ｜ 香港海关（2 条）

### 1. 海關檢獲走私香煙

- 日期：2026-09-10
- 链接：<https://www.info.gov.hk/...>
- 摘要：海關檢獲約值二百萬元未完稅香煙，並拘捕一名男子。
```

要点：

- **存档比推送完整**：微信推送每个来源只显示前 10 条，存档保存当次**全部**新条目（推送里「另有 N 条未展示」的那些，在存档里能找到）。
- **同一天内按链接去重**：一天跑两次、或推送失败后补跑，都不会把同一条重复写进当天文件。
- **按天一个文件**：跨天自动新建文件，旧文件不再改动。
- **没有新内容时**不生成空文件。
- **云端和本机行为一致**：本机运行时同样会在 `云部署\archive\`（或脚本所在目录）生成同样的文件。

想调整存档行为，改 `config.json`：

| 配置项 | 默认 | 说明 |
|---|---|---|
| `archive_enabled` | `true` | 设为 `false` 则完全不写存档 |
| `archive_dir` | `"archive"` | 存档目录名（相对脚本所在目录，也可填绝对路径） |
| `archive_max_items` | `0` | 每个来源每天最多存档多少条，`0` = 不限（推荐保持 0） |
| `archive_snippet_chars` | `300` | 存档里摘要保留多少字（比推送的 100 字长，便于日后回看） |

> 存档目录会一直增长（每天约几 KB），同时也让仓库始终有提交活动，
> 避免 GitHub 因「60 天无活动」停用定时任务。
> 如果哪天真想清空历史，在仓库里删除 `archive/` 目录即可（删除后下次运行自动重建）。

---

## 推送时间配置（照 daily.txt 三变量：改 Settings 即生效，无需改代码/commit）

在仓库 **Settings → Secrets and variables → Actions → Variables** 里添加（可留空用默认）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `PUSH_TZ` | `Asia/Hong_Kong` | 时区（IANA）。推送时段按这个时区解释 |
| `PUSH_TIMES` | `07:37,15:47,21:30` | 一天要推送的 `HH:MM` 时段，逗号分隔，**按时区先后顺序**填。例：`"08:00,14:00,21:00"` |
| `PUSH_DAYS` | `*`（每天） | 星期过滤，cron 风格 0-6（0=周日）。例：`"1-5"`=工作日、`"1,3,5"`=周一三五、`"0,6"`=仅周末 |

> 改这三项**不用改工作流、不用重新 commit**，下一次扫描（:17 或 :47）就按新时段执行。
> 注意：`PUSH_TZ` 只决定「几点推送」，不改变抓取的数据本身（港澳新闻）。

## 时间与运行机制

| 项目 | 说明 |
|---|---|
| 运行时间 | 心跳双探测：每小时 :17 和 :47 各一次（默认 HK 08:17~23:47），闸门挑「已过时点且未完成」的时段执行（一个时段只跑一次）；具体时段由 `PUSH_TIMES` 决定 |
| 心跳冗余 | 每小时 :17、:47 探测两次，GitHub 随机丢一次定时任务时另一条 30 分钟内补上（照 daily.txt 的双 cron 心跳） |
| 跨天兜底 | 某时段当天被 GitHub 吞掉没跑时，次日扫描会补上「昨天」遗漏的时段（照 daily.txt 的 catchup 思路） |
| 去重 | 云端从 `seen_urls.json` 读已推送记录，和本机逻辑一致（第二道保险） |
| 状态文件 | `slot_state.json` 多 key 记录已完成时段（`{日期}_{HH:MM}` → 时间戳），闸门据此判断哪些时段已完成 |
| 每日存档 | 每次运行把新抓到的条目写入 `archive/YYYY-MM-DD.md`，并刷新 `archive/index.md`，一起提交回仓库 |
| 免费额度 | 私有仓库每月 2000 分钟；真推送每次约 1-3 分钟（每天 3 次 ≈ 180 分钟/月），心跳空探测每次 <1 分钟秒退（每天 32 次），合计约 600 分钟/月，仍在额度内 |
| 不会自动停用 | GitHub 会停用「60 天无活动」仓库的定时任务；本方案每天都会提交状态文件，仓库始终有活动 |
| 手动补跑 | 随时可在 Actions → Customs Monitor → Run workflow 手动跑一次 |

## 注意事项

1. **cron 可能延迟**：免费 runner 在高峰期会排队，通常延迟几分钟，偶尔更久。要精确准点需要方案 C 的服务器。
2. **澳门站点抓取失败怎么办**：GitHub 的 runner 在境外，若澳门网站访问不畅，日志里会显示「澳门抓取失败: ...」，**香港部分仍会正常推送**。若长期失败，改用方案 B/C（国内网络访问 .mo 站点更稳）。
3. **改配置**：直接在 GitHub 网页上点开 `config.json` → 铅笔图标编辑 → Commit，下次运行即生效（例如把 `macau_tags` 改成 `["執法行動","海關動態"]`）。
4. **看运行日志**：Actions → 点某次运行 → 看输出；或直接在仓库里看 `monitor.log`。
5. **本机计划任务可保留也可停用**：两者会各推一份（去重记录各自独立）。迁移完成后建议停用本机的，避免重复推送：
   ```powershell
   Unregister-ScheduledTask -TaskName 'HK Customs Monitor Morning' -Confirm:$false
   Unregister-ScheduledTask -TaskName 'HK Customs Monitor Evening' -Confirm:$false
   ```

## 运行失败排查对照表（Process completed with exit code 1）

在 Actions 里点开失败的运行记录，看**哪一步是红叉**，按下表处理：

| 红叉所在步骤 | 原因 | 解决办法 |
|---|---|---|
| **检查推送密钥是否已配置** | 没读到 `SERVERCHAN_SENDKEY` | 仓库 Settings → Secrets and variables → **Actions** → New repository secret，Name 必须正好是 `SERVERCHAN_SENDKEY`，Value 是你现有的 SendKey；保存后重新运行 |
| **运行监控脚本** | 脚本判定无法推送（未读到密钥），或所有数据源抓取失败 | 看该步骤输出：若提示「没有可用的推送渠道」→ 按上一行处理；若提示「所有数据源均抓取失败」→ 是网络问题，稍后手动重跑即可 |
| **保存已推送记录与每日存档（写回仓库）** | 仓库不允许工作流写入 | Settings → **Actions** → General → 最下方 **Workflow permissions** 选 **Read and write permissions** → Save。（该步骤已设为不阻断，即使失败本次推送也已发出，只是下次可能重复推送，且每日存档不会出现在仓库里） |
| **检出仓库 / 安装 Python** | action 版本过旧或 runner 异常 | 确认 workflow 里用的是 `@v7`（见上一节），然后在 Actions 里点 **Re-run all jobs** |

**最省事的自查办法**：失败运行记录里，展开红叉那一步的日志，最后几行通常就是原因；
若看到 `::error title=...::` 这样的提示，冒号里的内容就是问题。

> 补充：脚本自身的设计是——**某个数据源抓取失败不会影响另一个**（例如澳门挂了，香港照推）；
> 只有「两个数据源全挂」或「完全没有推送密钥」才会让本次运行失败退出。

## 关于 "Node.js 20 is deprecated" 警告

运行日志里出现这类提示是**警告，不是错误**，任务照常执行成功：

```
Node.js 20 is deprecated. The following actions target Node.js 20 but are being
forced to run on Node.js 24: actions/checkout@v4, actions/setup-python@v5,
actions/upload-artifact@v4
```

原因：这三个官方 action 的旧版本是基于 Node.js 20 构建的，GitHub 已把运行时升级到 Node.js 24，
于是把旧 action 强制跑在新运行时上并给出提醒。**本部署包已升级到新版（v7），不会再有此警告**。

如果你是从旧版升级上来的，在 GitHub 网页上打开 `.github/workflows/customs-monitor.yml`，
点铅笔图标编辑，把这 3 行改掉后 Commit 即可：

| 原来 | 改成 |
|---|---|
| `uses: actions/checkout@v4` | `uses: actions/checkout@v7` |
| `uses: actions/setup-python@v5` | `uses: actions/setup-python@v7` |
| `uses: actions/upload-artifact@v4` | `uses: actions/upload-artifact@v7` |

> 说明：`@v7` 表示跟随 v7 大版本下的最新小版本，GitHub 会自动更新，无需你手工维护版本号。
> 升级后若想验证，去 Actions → Customs Monitor → Run workflow 手动跑一次即可。

---

## 让多人订阅 / 推送到企业微信群（云端同样支持）

先明确微信的限制（官方机制，绕不过去）：

- **普通微信群**：微信没有个人群机器人接口，**无法**自动推送到群；只能"自己收到后手动转发"。
- **企业微信群机器人**：官方限制**只能发到企业内部群**，发不到含微信用户的外部群/普通微信群。
- **让多人收到**：用 PushPlus **一对多群组**，订阅者各自在**自己的微信**里收到（效果等同订阅）。

### 多人订阅（推荐，免费）

1. 打开 https://www.pushplus.plus 微信扫码登录，首页复制 **token**
2. 官网菜单 **发送消息 → 一对多消息 → 新建群组**，群组类型选**公开群组**，
   自定义 **群组编码**（如 `hkmo-customs`），填好名称/联系方式/介绍
3. 点 **查看二维码** 发给同事朋友扫码加入（可设二维码有效期与扫码次数）
4. 到仓库 **Settings → Secrets and variables → Actions** 添加两个 Secret：

   | Secret 名称 | 值 |
   |---|---|
   | `PUSHPLUS_TOKEN` | 你的 pushplus token |
   | `PUSHPLUS_TOPIC` | 群组编码（如 `hkmo-customs`） |

5. 到仓库里编辑 `config.json`，确认有这两个字段（留空即可，Secret 会覆盖）：
   ```json
   "pushplus_token": "",
   "pushplus_topic": ""
   ```
6. 之后每次运行，**群组内所有人都会在各自微信里收到**；群主可在订阅人列表里增删成员

### 推送到企业微信群（仅限企业内部群）

1. 企业微信 → 目标群 → 右上角 **⋯** → **群机器人** → 添加 → 复制 **Webhook 地址**
2. 仓库里加一个 Secret：名称 `WECOM_WEBHOOK`，值为该 Webhook 地址
3. 之后推送会以 Markdown 发到该群（内容超长会自动分段，绕开单条 4096 字节限制）

> 云端支持的环境变量：`SERVERCHAN_SENDKEY`、`PUSHPLUS_TOKEN`、`PUSHPLUS_TOPIC`、`WECOM_WEBHOOK`，
> 任一配置了即生效，可同时配置多个渠道（会各推一份）。

---

# 方案 B：腾讯云函数 SCF（国内备选）

要点（比方案 A 复杂，因为函数实例没有持久磁盘，状态要另外存）：

1. 开通腾讯云 → 云函数 SCF → 新建函数，运行时选 **Python 3.11**
2. 把 `hk_customs_monitor.py` 和 `config.json` 打包成 zip 上传（config.json 里直接填 SendKey）
3. 触发方式选 **定时触发器**，建两个：`0 0 9 * * * *` 和 `0 0 18 * * * *`
   （SCF 的 cron 是 7 段、使用北京时间，具体以控制台提示为准）
4. **状态存储改造**：函数运行结束实例即销毁，`seen_urls.json` 会丢失导致重复推送。
   需要把状态存到 **对象存储 COS**（每次读/写一个小 json），或在函数里改用
   「只推送最近 N 天」的纯时间窗口策略。
   > 每日存档（`archive/`）在 SCF 上同理存不住，需要和状态一起写进 COS；
   > 如果走这条路，建议把 day 文件直接拼成 `archive/2026-09-10.md` 这样的对象名上传。
5. 优点：国内网络访问港澳站点稳定；免费额度对新用户较宽松。

> 如果选这条路，告诉我，我帮你把脚本改成读写 COS 的版本。

---

# 方案 C：轻量云服务器（最省心，需付费）

1. 买一台腾讯云/阿里云**轻量应用服务器**（Ubuntu 22.04，最低配即可，约 ¥50-70/月）
2. 用 SSH 上传 `hk_customs_monitor.py` 和 `config.json`（config.json 里填好 SendKey）
3. 安装 Python 并编辑定时任务：
   ```bash
   sudo apt update && sudo apt install -y python3
   crontab -e
   ```
   加入两行（北京时间运行）：
   ```
   0 9  * * * cd /root/customs && /usr/bin/python3 hk_customs_monitor.py >> cron.log 2>&1
   0 18 * * * cd /root/customs && /usr/bin/python3 hk_customs_monitor.py >> cron.log 2>&1
   ```
4. 优点：状态/日志都存服务器本地，脚本**完全不用改**；时间准点；不受 GitHub 访问影响。
   每日存档也会照常写到服务器的 `archive/` 目录（想同步到别处可加个 git 仓库或 rsync）。
5. 缺点：要花钱，且需偶尔维护。

---

## 迁移后的建议

- 云端跑通、确认收到推送后，再停用本机的两个计划任务（避免双份推送）。
- 想两台并行跑一段观察期也可以，只是同一条新闻可能各推一次。
