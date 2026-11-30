# PromptCapsule 提示词胶囊

Windows 桌面上的毛玻璃提示词改写按钮。让光标停在草稿输入框里，点击「优化提示词」或按 `Alt+P`，胶囊会把改写结果填回输入框，并显示改动说明。点击「撤销」可还原刚刚改写的原文。

![提示词胶囊的深色主题、浅色主题、撤销态和改动说明](assets/preview.png)

## 使用绿色版

1. 下载发行包 `PromptCapsule-Windows-Portable.zip`，解压到可写文件夹。
2. 首次运行「首次一键准备环境.bat」，按提示安装 Google 官方 Antigravity CLI（`agy`）并确认已登录 Antigravity 桌面端。CLI 若提示初始化或登录，请在新终端运行 `agy`。详见 [Google Antigravity 安装文档](https://antigravity.google/docs/getting-started?tab=cli)。
3. 双击「提示词胶囊.exe」。绿色版已内置 Python 和 Pillow。未签名的 EXE 可能触发 Windows SmartScreen。确认文件来自可信来源后，可点「更多信息 → 仍要运行」。
4. 用记事本修改与 EXE 同目录的 `prompt_rules.md` 并以 UTF-8 保存，下次优化时会重新读取。删除该文件后，下次启动会恢复默认规则。右键胶囊可打开规则文件、切换开机自启或设为仅在 Antigravity 窗口显示。
5. 卸载时先运行同目录的「一键卸载清理.bat」，再删除解压文件夹。清理脚本会关闭胶囊，并删除胶囊的配置、密钥、临时工作区和开机自启项。

## 从源码运行和打包

在 Windows 上使用 Python 3.12，从仓库根目录运行以下命令。

```powershell
python -m pip install -r requirements.txt
python -X utf8 -m prompt_capsule.app
python -X utf8 -m unittest discover -s tests -v
python -X utf8 scripts/build_release.py
```

也可以双击「启动提示词胶囊.bat」运行源码版。源码版的默认规则位于 `prompt_capsule/prompt_rules.md`。构建脚本会生成预览图和图标，并重建 `release/` 内的绿色版 ZIP、解压目录和 GitHub 源码目录。请将自己的规则改动保存在独立解压的文件夹里。

## 输入与本地数据

优化时，会把当前输入和改写规则发送给选用的模型。默认使用 Antigravity CLI，在专用临时工作目录中运行。提示词胶囊的本地设置保存在 `%LOCALAPPDATA%\PromptCapsule`，可选 API 密钥由 Windows DPAPI 加密。

作者 **yangdao**。项目采用 [MIT 许可证](LICENSE)。
