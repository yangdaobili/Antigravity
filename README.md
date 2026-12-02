# PromptCapsule 提示词胶囊

PromptCapsule v0.2.0 是 Windows 桌面上的原生 Win32 毛玻璃悬浮胶囊。让光标停在草稿输入框里，点击「优化提示词」或按 `Alt+P`，胶囊会将改写结果填回输入框并显示改动说明。点击展开的「撤销」可在原输入框中恢复刚才的草稿。

![提示词胶囊在深浅两种主题下的默认态、撤销态、改动说明与设置面板](assets/preview.png)

## 功能与操作

- **毛玻璃界面与输入框吸附**。胶囊采用 3× 超采样渲染，支持深浅主题。默认通过 `SetWinEventHook` 和 Windows UI Automation（UIA）跟随 Antigravity 输入框的位置。需要手动定位时，在「设置」中切换到「自由移动」，拖动胶囊左侧手柄即可。
- **改写档位与场景预设**。点击胶囊上的档位，在「简洁」和「详细」之间切换。在「设置」中选择「通用」「编程」或「写作」。默认使用 v1.0 提示词优化规则。缺少关键信息时，可在补全卡中回答问题后合成并填入，也可跳过补充。
- **书签与最近改写**。在改动说明中点击「☆ 收藏模板」，或点击胶囊上的书签图标查看收藏和最近 5 次改写。可复用收藏中的模板，也可从最近改写中复制结果或转存为书签。
- **两级设置**。点击胶囊上的齿轮打开「设置」，可调整场景、吸附方式、开机自动启动、仅在 Antigravity 窗口显示等选项，也可打开规则文件。「模型与加速设置」用于切换模型后端、测试连接和保存设置。
- **快捷键与系统托盘**。胶囊显示时按 `Alt+P` 优化草稿。点击 `×` 将胶囊收起到系统托盘，收起后按 `Alt+P` 可恢复。左键点击托盘图标可显示或收起胶囊，右键菜单可打开设置或彻底退出。

## 模型后端

在「设置 → 模型与加速设置」中选择后端。

- **Antigravity 内置模型（默认）**。通过 Google Antigravity CLI（`agy`）运行，使用已登录的 Antigravity 账户，免填 API Key。首次使用请安装 CLI，并按登录提示完成设置。 [Google Antigravity 安装文档](https://antigravity.google/docs/getting-started?tab=cli)
- **直连 OpenAI 兼容 API**。选择服务预设或自定义 API Base URL 和模型名，按服务商要求填写 API Key，再点击「测试连接」和「保存设置」。

## 使用绿色版

1. 下载发行包 `PromptCapsule-Windows-Portable.zip`，解压到可写文件夹。
2. 使用默认 CLI 后端时，运行「首次一键准备环境.bat」并确认已登录 Antigravity 桌面端。若 CLI 需要初始化或登录，在新终端运行 `agy` 并按提示操作。使用直连 API 时可跳过此步。
3. 双击「提示词胶囊.exe」。绿色版已内置 Python 和 Pillow。未签名的 EXE 可能触发 Windows SmartScreen。确认文件来自可信来源后，可点「更多信息 → 仍要运行」。使用直连 API 时，通过胶囊齿轮进入「模型与加速设置」完成配置。
4. 卸载时先运行同目录的「一键卸载清理.bat」，再删除解压文件夹。清理脚本会关闭胶囊，并删除本地设置、密钥、书签、改写历史、临时工作区和开机自启项。

## 从源码运行和打包

在 Windows 上使用 Python 3.12，从仓库根目录运行以下命令。

```powershell
python -m pip install -r requirements.txt
python -X utf8 -m prompt_capsule.app
python -X utf8 -m unittest discover -s tests -v
python -X utf8 scripts/build_release.py
```

也可以双击「启动提示词胶囊.bat」运行源码版。构建脚本会生成预览图和图标，并重建 `release/` 内的绿色版 ZIP、解压目录和 GitHub 源码目录。需要保留自定义规则时，请在独立的解压目录中使用绿色版。

## 自定义改写规则

在「设置」中点击「打开提示词规则文件」，或用记事本直接编辑文件。绿色版的 `prompt_rules.md` 位于 EXE 同目录，源码版位于 `prompt_capsule/prompt_rules.md`。以 UTF-8 保存后，下次优化会重新读取规则。删除绿色版的规则文件后，下次启动会恢复默认规则。

## 输入与本地数据

优化时，当前输入和改写规则会发送给选用的模型。Antigravity CLI 在专用临时工作目录中运行。设置、书签和最近改写保存在 `%LOCALAPPDATA%\PromptCapsule`，保存的 API 密钥由 Windows DPAPI 加密。发布构建按清单收集项目文件，并扫描发布目录、ZIP 和 EXE 的内嵌内容，以排除本机用户路径和私有数据。

作者 **yangdao**。项目采用 [MIT 许可证](LICENSE)。
