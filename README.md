# 批量解压助手

[![Release](https://img.shields.io/github/v/release/Edward0and0night/batch-unrar-helper?label=download&color=2f6fdd)](https://github.com/Edward0and0night/batch-unrar-helper/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-lightgrey.svg)](#已知限制)

批量处理**统一密码**的 RAR / ZIP / 7z 压缩包（散装单包 + 数字子文件夹里的分卷集），
自动完成「扫描 → 预检 → 解压 → 指纹校验 → 删除原包 → 清理空壳文件夹」。

面向的真实场景：迅雷、阿里云盘等下载器把资源存成一个个带密码的压缩包，
分卷散落在 `71001`、`71002` 这样的数字文件夹里。手工解压、核对、删原包很枯燥，
这个工具把它变成一次点击。

**核心原则：只有完整校验通过才会删除原包。** 默认演练模式，删除需要显式开启。

## 直接使用（无需 Python）

到 [**Releases**](https://github.com/Edward0and0night/batch-unrar-helper/releases/latest) 页面下载 `批量解压助手.exe`，双击即用。

- 单文件，约 11.8 MB，**已内嵌 7-Zip 26.06**，本机不需要装 Python，也不需要装 7-Zip
- 只支持 Windows 10/11 x64
- 首次启动约 3 秒（单文件自解压开销），之后更快

下载页同时提供 `.sha256` 校验文件，可用来确认下载完整：

```powershell
# PowerShell：与 .sha256 文件里的值比对
Get-FileHash .\批量解压助手.exe -Algorithm SHA256
```

> 本仓库不存放 exe（每次构建哈希都会变），成品统一发布在 Releases。

## 三步上手

1. 填**统一密码**（可勾选「记住密码」，用 Windows DPAPI 按当前账号加密保存）
2. 填**压缩包文件夹**——扫描该文件夹本身和它的下一层子文件夹。
   多个目录用分号隔开：`D:\下载目录B;D:\下载目录A`
3. 点**开始解压**

默认是演练模式，只解压不删除。确认结果没问题后，再勾选「解压成功后自动删除原压缩包」。

完整操作说明见 [`使用说明.txt`](使用说明.txt)，快速上手见 [`★ 从这里开始.txt`](<★ 从这里开始.txt>)。

## 安全设计

删除是不可恢复操作，所以删除路径上的每一道闸门都是硬约束：

| 机制 | 说明 |
|---|---|
| 三重删除闸门 | ① 解压前完整性预测试（同时验证密码）② 解压退出码 0（逐文件 CRC）③ 结果树指纹校验通过并写入 state.json |
| 句柄级删除 | `CreateFileW(读+删除, 只共享读)` → 同一句柄算 SHA-256 → `FileDispositionInfo` 标记删除。校验与删除作用于同一文件对象，消除 TOCTOU 窗口 |
| 删除决策不走缓存 | `hashcache.json` 只是性能缓存；任何删除前的判断一律全量重算 SHA-256 |
| 不跟随链接 | 扫描、摘要、搬家、空目录清理都不进入 Junction / 符号链接；结果根是 reparse point 时拒绝摘要且不删原包 |
| 状态损坏留现场 | `state.json` 连续损坏时保留最近 3 份（`.bak` / `.bak.1` / `.bak.2`）；读不出时整轮按失败收尾，绝不用空表覆盖历史 |
| 路径穿越防护 | 解压前预检清单条目：盘符 / UNC / 根相对路径 / `..` 上跳一律拒绝 |
| 单实例锁 | 同时只允许一个实例运行，避免两个窗口同时改坏记录 |

更多细节（含已知限制）见 [`使用说明.txt`](使用说明.txt)。

## 从源码运行

需要 Python 3.10+（开发环境为 3.12）与 7-Zip。

```bash
# 图形界面
python 解压助手.pyw

# 命令行（也可用 bin/ 里自带的 7-Zip，无需系统安装）
python engine.py --password-file 密码.txt --root "D:\下载目录A" --dry-run
```

`python engine.py --help` 查看全部参数。密码推荐用 `--password-file` 或环境变量
`UNPACK_PASSWORD`，避免出现在进程列表和 shell 历史里。

## 自行打包 exe

```bash
pip install pyinstaller
开发\build.bat
```

或手动（在项目根目录执行）：

```bash
python -m PyInstaller --noconfirm --clean --distpath . --workpath 开发\build 开发\批量解压助手.spec
```

产物是项目根目录的 `批量解压助手.exe`。打包配置见 `开发\批量解压助手.spec`——
注意 `tkinter` 子模块与 `engine` / `ui_theme` 必须显式声明，否则运行时会
`ImportError`（界面文件是按路径动态加载的，PyInstaller 静态分析看不到依赖）。

## 运行数据放在哪

exe 版**不往程序旁边写任何东西**，统一放在：

```
%LOCALAPPDATA%\批量解压助手\
  config.json      记住的密码（DPAPI 密文）、路径、开关
  state.json       已处理记录（勿删）
  hashcache.json   性能缓存（可删，自动重建）
  targets.txt      历史结果目录名册（勿删）
  state.lock       单实例锁（自动重建）
  logs\            每轮运行日志（保留最近 50 个）
  bin\7z-26.06\    首次运行释放的 7-Zip
  crash.log        仅启动失败时出现
```

源码版则读写脚本所在目录。

**发布出去的 exe 不含任何个人数据**——没有密码、路径、处理记录。
对方第一次打开是空白配置，需要自己填一次。

## 项目结构

```
批量解压助手.exe      ★ 成品，双击即用（打包产物）
★ 从这里开始.txt       快速上手（面向使用者）
使用说明.txt          完整操作说明（面向使用者）
README.md / LICENSE   项目介绍 / MIT 许可证

engine.py            核心逻辑（可命令行运行）
解压助手.pyw          图形界面入口
ui_theme.py          界面主题（clam 上自建 Fluent 风格，零第三方依赖）
launcher.py          exe 打包入口 + 启动异常兜底
bin/7z-26.06/        自带 7-Zip 引擎

开发/                 开发工具（普通使用无需关心）
  批量解压助手.spec     PyInstaller 打包配置
  build.bat            一键打包脚本
  生成校验值.py         计算 SHA-256
  app.ico              exe 图标
  测试/                回归测试（257 项）
文档/修改记录.md       版本演进与每次修复的原因、验证方式
```

## 测试

```bash
python -m unittest discover -s 开发/测试 -p "test_*.py"
```

当前：**257 通过，1 跳过**（跳过项依赖特定环境）。

## 已知限制

- 仅 Windows 10/11 x64（依赖 Win32 句柄删除与 DPAPI）
- 扫描深度固定两层（所选文件夹 + 直接子文件夹），更深层不处理
- 单文件 exe 每次启动需自解压约 3 秒，这是结构决定的
- 杀软误报概率高于 onedir 形态（单文件打包的普遍问题）
- 默认只处理 RAR；zip/7z/001 分卷需在「高级选项」里显式开启

## 许可证

[MIT](LICENSE)。内嵌的 7-Zip 引擎为 LGPL v2.1+（含 unRAR 限制），
详见 `bin/7z-26.06/License.txt`。
