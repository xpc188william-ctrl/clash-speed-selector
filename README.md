# Clash 优选（Clash Speed Selector）

一个 macOS 菜单栏小工具：每隔 1 分钟测试 Clash Verge 当前订阅中所有真实节点的**下载带宽**，自动切换到最快的节点；更换机场（Profile）后可以自动跟随，也可以在菜单里手动输入当前 Profile 名称。

> 个人自用工具开源，按“现状”提供。仅支持 **Clash Verge Rev（Mihomo 内核）**，且 Profile 文件里直接包含 `proxies:` 列表。

## 功能

- **按带宽选节点**：不是只看延迟，而是实际下载测试数据计算 Mbps，再选最快节点。
- **每分钟自动测速**：默认每 60 秒一轮，可在菜单改成 2 / 3 / 5 分钟。
- **自动切换**：测完后通过 Clash 控制接口切换主选择分组，并回读校验。
- **不打断当前网络**：测速时不会临时切换你正在用的节点；只有测完并确定结果后才切换一次。
- **防抖**：新节点默认要比当前节点快 12% 才切换，避免在速度相近的节点间来回跳（可调 3% / 12% / 20%）。
- **更换机场**：默认自动跟随 Clash Verge 当前 Profile；也可以在菜单里输入/选择当前 Profile 名称。
- **过滤信息节点**：自动排除“剩余流量 / 套餐到期 / 距离下次重置 / 官网域名 / 广告公告”等假节点。
- **本地运行**：不上传任何数据，不读取或上传订阅链接、节点凭据。

## 下载安装

1. 前往本仓库的 [Releases](https://github.com/xpc188william-ctrl/clash-speed-selector/releases) 页面，下载最新的 `ClashSpeedSelector-macOS-arm64.zip`。
2. 解压后把 `Clash 优选.app` 拖进“应用程序”文件夹。
3. 打开 `Clash 优选.app`。首次打开如果系统提示“无法验证开发者”，请到 **系统设置 → 隐私与安全性** 里点“仍要打开”，或右键 App 选择“打开”。
   - 应用是本地 ad-hoc 签名、未做 Apple 公证；介意的话可以按下方“从源码构建”自行编译。
4. 系统要求：macOS 13 及以上，Apple Silicon（arm64）。Intel Mac 可按“从源码构建”自行构建 x86_64 版本。

> 应用没有 Dock 图标，启动后只驻留在菜单栏右上角。默认只显示一个速度表图标，不占用菜单栏文字空间；鼠标悬停可看到当前状态。

## 使用方法

1. 确认 Clash Verge 正在运行，并且已经打开一个订阅。
2. 打开 `Clash 优选.app`，程序会立即开始第一轮测速，之后每 60 秒自动测速。
3. 点击菜单栏图标可以看到：

| 菜单项 | 说明 |
| --- | --- |
| Profile / 生效分组 / 当前节点 | 当前识别到的机场、实际切换的 Clash 分组、正在使用的节点 |
| 上次测速 / 本轮最快 / 本轮流量 | 上一轮选中的速度、最快的节点、消耗流量与在线节点数 |
| 立即测速 | 不等下一分钟，马上执行一轮 |
| 暂停自动优选 / 继续自动优选 | 暂停或恢复每分钟测速；暂停时仍可“立即测速”单次运行 |
| 输入当前 Profile… | 手动输入你现在使用的 Profile 名称 |
| 选择 Profile | 从 Clash Verge 的 Profile 列表中点选；第一项为“自动跟随 Clash 当前 Profile” |
| 本轮测速结果 | 查看每个节点的带宽、延迟、失败/离线原因，当前选中节点带勾 |
| 测速数据量 | 512KB（省流量，测速值偏低）/ 1MB（推荐）/ 2MB（更准） |
| 切换门槛 | 新节点要比当前节点快多少才切换：灵敏 3% / 均衡 12%（推荐）/ 稳定 20% |
| 测速间隔 | 1 分钟（推荐）/ 2 / 3 / 5 分钟 |
| 菜单栏显示 | 仅显示图标（默认）/ 图标 + 速度文字（显示“测速中”“优选 16.6M”等状态） |
| 打开运行日志 / 打开配置文件夹 | 排查问题用 |
| 退出 | 完全退出程序并停止测速 |

程序不会开机自启；**只有在你打开它时才运行**，在菜单里点“退出”即停止。

## 更换机场（Profile）

- **自动跟随（默认）**：程序每 2 秒检查 Clash Verge 的 `profiles.yaml`。你在 Clash Verge 里切换订阅后，程序会自动识别新的当前 Profile、清除手动指定，并立即用新分组重新测速。
- **手动输入**：如果自动识别不符合预期，点菜单 **“输入当前 Profile…”**，输入你在 Clash Verge 中正在使用的 Profile 名称（必须与订阅列表里的名称一致），点“使用此 Profile”。程序会立刻按这个 Profile 对应的主分组重新测速并切换节点。
  - 手动指定只在当前这次 Profile 下有效；下次你在 Clash Verge 里再切换订阅时，会自动回到跟随模式。
  - 如果输入的名称与 Clash 当前激活的 Profile 不一致，程序会弹窗提醒；该轮会按 Clash 实际生效的分组继续处理，不会把节点切到错误的订阅里。
- 主分组识别规则：优先使用与 Profile 同名的 `Selector` 分组；否则使用分流规则引用次数最多的 `Selector` 分组；再否则使用真实节点最多的 `Selector` 分组。

## 工作原理

1. 通过 Clash Verge 的本地控制接口读取分组、规则和当前选择。程序会依次尝试服务模式 Unix 套接字 `/var/run/clash-verge-service/users/<uid>/verge-mihomo.sock`、配置中的 `external-controller-unix` 和 `external-controller` HTTP 端口（默认尝试 `127.0.0.1:9097`、`127.0.0.1:9090`）。
2. **延迟预筛**：调用 Clash 的节点延迟测试（`/proxies/<name>/delay`）快速排除离线节点；这一步不会改变当前节点。
3. **独立测速内核**：使用 Clash Verge 自带的 `verge-mihomo` 内核启动一个临时实例，为每个在线节点建立一个只监听 `127.0.0.1` 的独立端口（`listeners[].proxy` 固定到对应节点）。
4. **串行测带宽**：逐个通过对应端口下载 1MB 测试数据（默认 `http://speed.cloudflare.com/__down?bytes=1048576`，超时 6 秒），按“扣除首字节等待后的传输时间”计算 Mbps。串行测试可以避免多个节点争抢总带宽导致排名失真。
5. **绕过 TUN 二次代理**：临时内核会绑定默认物理网卡（如 `en0`）。否则在 Clash 开启 TUN 模式时，测速流量会先被当前节点代理一次，结果会受当前节点影响。
6. **切换与防抖**：选出本轮最快的在线节点。如果当前分组指向“自动选择/故障转移”等子组，直接切到最快节点；如果当前已是具体节点，则新节点需要比当前快至少 12%（可调）才切换。
7. 切换通过 `PUT /proxies/<主分组>` 完成，并立即回读校验。程序只改主选择分组的选中项，不会修改你的规则、DNS 或 Clash 配置文件。

节点列表、信息节点过滤规则和 Profile 文件每个周期都会重新读取，订阅更新后自动生效。

## 流量消耗

每轮对每个**在线**节点下载 1MB。信息节点会被过滤，不消耗测速流量。请根据你的套餐流量决定间隔和数据量。

| 场景 | 每轮流量 | 按 60 秒间隔连续运行 |
| --- | --- | --- |
| 19 个在线节点（1MB，默认） | ≈ 19 MB | ≈ 1.14 GB/小时 |
| 15 个在线节点（1MB） | ≈ 15 MB | ≈ 0.9 GB/小时 |
| 19 个在线节点（512KB） | ≈ 9.5 MB | ≈ 0.57 GB/小时 |
| 19 个在线节点（2MB） | ≈ 38 MB | ≈ 2.28 GB/小时 |

**省流量建议**（都在菜单里直接改，立即生效）：

- 把“测速间隔”改成 2 / 3 / 5 分钟；
- 或把“测速数据量”改成 512KB（能省一半流量，但测出的 Mbps 会偏低，节点间排序仍可用，不如 1MB 准）；
- 或只在需要时打开程序，用完在菜单里点“退出”。

## 常见问题

**菜单栏找不到程序？**
程序没有 Dock 图标，只在菜单栏右上角显示一个速度表图标。如果菜单栏空间不足，可能被刘海或其他图标挤掉；可以关闭几个菜单栏图标再试。图标是模板图，会自动适配浅色/深色菜单栏。

**提示无法连接 Clash 控制接口？**
确认 Clash Verge 正在运行并已启动内核。程序会自动尝试 Unix 套接字和 `9097/9090` 端口；失败后每 5 秒重试，也可以点“立即测速”。

**提示 Profile 中没有可直接读取的 proxies？**
该订阅使用了 `proxy-providers`，节点定义不在本地 Profile 文件的 `proxies:` 列表里，当前版本暂不支持；程序会报错并保持当前节点不变。

**为什么测速时 Clash 里没看到节点被切换？**
测速用的是独立临时内核，不会切换你正在用的节点；整轮结束、确定最快节点后才切换一次。

**节点速度很低、大量离线或 502？**
机场节点本身会波动。程序会保留当前节点并在 5 秒后重试；如果全部节点都离线，则不会乱切节点。

**会修改我的 Clash 配置吗？**
不会修改规则、DNS 或配置文件。程序只通过控制接口修改主选择分组的当前选中项；Clash 会记住这个选择。

## 从源码构建

需要 macOS、Xcode Command Line Tools（提供 `python3`、`git`）以及网络连接。

```bash
git clone https://github.com/xpc188william-ctrl/clash-speed-selector.git
cd clash-speed-selector
./build.sh
```

构建完成后应用位于 `dist/Clash 优选.app`。安装：

```bash
rm -rf "/Applications/Clash 优选.app"
ditto "dist/Clash 优选.app" "/Applications/Clash 优选.app"
```

命令行调试（不影响菜单栏程序）：

```bash
.venv/bin/python engine.py --discover
.venv/bin/python engine.py --list-profiles
.venv/bin/python engine.py --once --no-switch   # 只测速不切换
.venv/bin/python engine.py --once               # 测速并切换
```

## 项目结构

```text
clash-speed-selector/
├── engine.py              # Clash API、Profile 识别、延迟预筛、临时内核测速、切换与防抖
├── app.py                 # rumps 菜单栏界面
├── build.sh               # PyInstaller 打包脚本
├── requirements.txt       # Python 依赖
├── assets/
│   ├── icon.icns          # 应用图标
│   ├── icon.png
│   └── menubarTemplate.png  # 菜单栏模板图标
├── LICENSE
└── README.md
```

## 文件位置

- 设置：`~/Library/Application Support/ClashSpeedSelector/settings.json`
- 日志：`~/Library/Application Support/ClashSpeedSelector/logs/app.log`（自动轮转，最多约 4MB）

高级设置可直接编辑 `settings.json` 后重启程序：`test_url_template`（测速地址，`{bytes}` 为数据量占位符）、`latency_url`、`timeout_seconds`（默认 6 秒）、`latency_timeout_ms`（默认 3000 毫秒）、`extra_exclude_keywords`（额外要过滤的节点名关键词）。

## 已知限制

- 仅支持 Clash Verge Rev / Mihomo，且 Profile 文件里直接包含 `proxies:` 列表；只使用 `proxy-providers` 的订阅暂不支持。
- 临时内核依赖 Clash Verge 自带的 `verge-mihomo`（默认位于 `/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo`，也支持 `verge-mihomo-alpha`、Homebrew 安装的 `mihomo` 等）；如果移动或卸载了 Clash Verge，程序可能无法测速。
- 预构建的 Release 仅适配 Apple Silicon（arm64）macOS；Intel Mac 可自行构建。
- 应用未做 Apple 公证；如果通过浏览器下载后被 Gatekeeper 拦截，请右键“打开”或在“系统设置 → 隐私与安全性”中放行。
- 机场节点波动较大时，单轮结果只代表当时状态；程序已通过“延迟预筛 + 失败切换 + 12% 切换门槛”降低抖动影响。
- 测速会占用一定带宽并产生流量；在视频会议、游戏等对时延敏感的场景，建议先点“暂停自动优选”。

## 隐私说明

- 程序不收集、不上传任何使用数据。
- 程序只在本机读取 Clash Verge 的 Profile 列表与当前订阅节点定义（用于临时内核测速），不会把订阅链接、节点凭据或日志发送到任何服务器。
- 测速时只访问测试地址（默认 Cloudflare 的 `speed.cloudflare.com`）以及你 Clash 订阅中的节点服务器。

## License

[MIT](LICENSE)
