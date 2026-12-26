# 飞行雪绒发行流程

正式发行物是一个包裹 Windows 离线安装器 EXE 的 ZIP。源码仓库、桌宠开发入口和发行版
构建入口保持在同一个 Git 工作区；不会从桌面上的其它发行版目录复制文件。

## 版本与发布槽

版本唯一来源是 `config/version_info.py` 的 `APP_VERSION`。推送 `PACK`、`v*` 或 `LTS*`
标签后，`.github/workflows/publish-pack.yml` 在 Windows runner 中执行完整构建，
并将以下文件上传到 ONNX 语音包的两个模型仓库：

- `updates/FlyingSnowVelvet-<version>-Offline-Installer.zip`
- `updates/FlyingSnowVelvet-<version>-manifest.json`
- `updates/latest.json`

发布目标固定为 Hugging Face `Mark42IRP/Aemeath_onnx_GSV_model` 和 ModelScope
`Mark42IRPC/GSV_onnx_Aemeath_Pack`。两个仓库的 `updates/latest.json` 必须指向同一版本、
同一 revision 和同一 ZIP SHA-256。更新器只接受清单指定的资源 ZIP 或单文件安装器 ZIP。

在线安装器本身与版本无关：`dist/FlyingSnowVelvet-Online-Installer.exe` 只内嵌发布槽地址，
安装时读取 `updates/latest.json` 并下载 `asset_path` 指定的资源 ZIP。发新版本时只需发布
`updates/FlyingSnowVelvet-<version>-Resources.zip` 并更新 `latest.json`，无需重新构建在线
安装器；只有安装器原生逻辑或发布槽地址变化时才重建一次。

## 本地构建

构建机需要 Windows、Python 3.11 64 位、Visual Studio 2022 C 工具链，以及网络
访问 PyPI、Node 下载源和 RESC 资源 release。所有构建输入都在临时目录中准备，
不修改本机 Python site-packages：

```powershell
$root = (Resolve-Path .).Path
$build = Join-Path $root 'build/offline-release'
$venv = Join-Path $build 'venv'
python -m venv $venv
$python = Join-Path $venv 'Scripts/python.exe'
& $python -m pip install --upgrade pip
```

在隔离 site-packages 中安装 `requirements.txt` 的 CPU 依赖；`genie-tts==2.0.2`
必须用 `--no-deps` 安装，并显式准备 `onnx`、CPU `onnxruntime`、`tokenizers`、
`pypinyin`、`g2pM`、`nltk`、`regex` 和 `jieba-fast`。不要安装 Torch、
CUDA、NVIDIA、TensorRT 或 `onnxruntime-gpu`。

纯 Python 的 `jieba` 既不安装也不收集：中文前端、词性标注和变调规则都导入编译版
`jieba_fast`，两者携带同一份词典，离线包多带一份只会引入没有代码覆盖的导入路径。

准备好以下构建输入后执行：

```powershell
& $python scripts/build_offline_distribution.py `
  --source-root $root `
  --workspace (Join-Path $build 'workspace') `
  --python-home (python -c 'import sys; print(sys.prefix)') `
  --site-packages (Join-Path $build 'cpu-site-packages') `
  --dsh-node-runtime (Join-Path $build 'node-v24.13.0-win-x64') `
  --dsh-node-modules (Join-Path $root 'services/dsh-office-runtime/node_modules') `
  --directml-wheel (Join-Path $build 'directml/onnxruntime_directml-1.22.0-cp311-cp311-win_amd64.whl')

& $python scripts/build_offline_installer.py `
  --workspace (Join-Path $build 'workspace') `
  --version (Get-Content config/version_info.py | Select-String 'APP_VERSION' | ForEach-Object { $_.Line.Split('"')[1] })
```

只重建与版本无关的在线 bootstrap（不需要 payload 工作区）：

```powershell
& $python scripts/build_offline_installer.py --online
```

发布在线资源包（资源 ZIP 仍按版本命名，并写入 `latest.json` 的文件数、未压缩体积与 SHA-256）：

```powershell
& $python scripts/publish_offline_installer.py --resource dist/FlyingSnowVelvet-<version>-Resources.zip `
  --version <version> --output-dir build/voice-package-publication
```

`build_offline_distribution.py` 会把当前仓库源码、Vosk 中英文模型、
`resc/GIF/SEanima/` 文件夹、固定 Node 和 DSH production `node_modules` 收集到
payload；`build_offline_installer.py` 再把内置归档按 4 路固态 LZMA2 分片重打
（ZIP 条目只保留路径与真实大小，`--online` 资源包仍用 Deflate），编译原生安装器并追加
归档与 SHA-256 尾记录。payload 的 `app/` 同时发布启动器、卸载器和独立更新器
`FSVUpdater.exe`；安装版资源更新由它提权接管安装目录、原子切换并自动重启。
最终 payload 不包含 `SEanima.zip`、构建脚本、测试目录、用户状态或开发缓存。
构建机上存在 `build/cuda_voice_runtime/Release/fsv_cuda_voice_runtime.dll`（自研 CUDA
极简推理端的构建产物）时，同一条命令会把它放进 `runtime/cuda-voice/`，安装后“N卡加速”
只依赖 NVIDIA 显示驱动即可工作；构建机没编过 CUDA 运行库时这一步跳过，发行包不含该
目录，语音链路按 DirectML → CPU 顺序回退。
`build_offline_installer.py` 在打包前会先用包内解释器对 payload 跑一次真实启动与功能自检
（`scripts/verify_payload_runtime.py`），然后连打两次包比对哈希，只有两次逐字节一致才保留
一份；发行包不再逐文件算 SHA-256。
构建失败后可对输入未变化的完整工作区使用 `--resume`；需要重新收集时使用 `--clean`。
两者只处理工作区中的已知生成路径，且 `build/`、`.venv/` 与 `venv/` 永不进入 payload。
`doc/` 整体不进入 payload，但 `doc/贡献名单和主播的狗盆/`（贡献名单与赞助图片）
会被单独收进 `app/doc/`：工作台“贡献列表”和“赞助作者”页在运行时按该路径读取，
缺少它时列表会退化成内置的三条记录。

发布工作流需要配置仓库 secrets `HF_TOKEN` 与 `MODELSCOPE_TOKEN`，仅用于模型仓库上传；
本地可使用 `scripts/publish_offline_installer.py --token-file <令牌文件>`，令牌不会写入发布清单。

## 依赖边界

- 基础包：CPU `onnx`/`onnxruntime`、`genie-tts` 双语 ONNX 前端、`jieba-fast`
  （编译版分词器，纯 Python `jieba` 不分发）、Vosk、PyQt5、音频和桌面桥接依赖。
- 可选 overlay：固定版本 `onnxruntime-directml`，位于
  `runtime/onnx-directml/1.22.0-cp311-win_amd64`，不与 CPU site-packages 混合。
- 不打包：Torch、NVIDIA 工具链的 CUDA/cuDNN DLL、TensorRT、`onnxruntime-gpu` 及其
  依赖链。自研推理端不属于这条禁令：它只有一个 driver-only 的
  `runtime/cuda-voice/fsv_cuda_voice_runtime.dll`，作为可选组件随包发布。
- DSH：Node 24.13.0 与 `npm ci --omit=dev --ignore-scripts` 生成的 production
  `node_modules`，由原生启动器设置绝对路径；不会回退系统 Node。

## 安装器验收

在断网和带污染环境变量的临时目录中验收：

1. 第一步显示默认目录；选择非空目录时自动创建 `飞行雪绒` 空子目录。
2. 第二步显示目标空间、归档文件数和可用空间。
3. 在线版在进入第三步前解析 `updates/latest.json`；下载条从 0 开始，按清单的 `size` 校验
   长度并以 `sha256` 校验内容，随后由归档目录复核文件数与未压缩体积。第三步实时显示当前
   文件、百分比、已解压文件/字节数和 ETA（按最近 2 秒完成的
   文件数取平均速率估算，每 2 秒刷新一次）；校验达到 100% 后
   必须继续进入原生解压阶段，不得卡在“正在启动自解压”。青色下载条在 100%
   （离线包为内置资源）时居中显示“已完成”，粉色解压条居中显示百分比。解压期间
   任务管理器应显示多个核心分摊负载，任意一核都不应长时间满载（整机占用高于 65% 时
   解压线程自动向单线程收敛），界面保持可拖动。
4. 完成后显示“安装完成”，只有用户点击“退出安装并启动飞行雪绒”才启动程序。
5. 启动器只使用 payload 内 Python/Node，并清理 `PYTHONPATH`、`PYTHONHOME`、
   `NODE_PATH`、外部 Qt/OpenSSL 等环境覆盖。
   package 内应有 `启动飞行雪绒.exe`、`卸载飞行雪绒.exe` 和 `FSVUpdater.exe`，不生成
   `启动程序.bat`；快捷方式与开机启动直接指向启动 exe。
6. `app/卸载飞行雪绒.exe` 使用与安装器一致的工作台界面，提供“删除语音包”和
   “删除用户数据”两个默认不勾选的复选框（均带小字说明）。勾选/取消勾选时只出现
   自绘的圆角方块，不得出现 Windows 原生复选框方块或虚线焦点框；确认后删除安装目录，
   并按选项清理 `C:\AemeathDeskPet` 下的语音包/推理运行时、记忆/配置/Apikey/日志
   与桌面“飞行雪绒办公区”。删除过程显示与安装器同款的一青一粉进度条（青色统计、
   粉色删除，条内居中显示百分比或“已完成”）和“已删除 N / M 个文件 · X / Y”统计行。
   可选清理有前缀护栏，永不删除安装目录及其祖先。

7. 验收安装版资源更新时，在旧程序树放入过期测试文件，在 `app/resc/user` 放入测试设置。
   从 `app` 发起更新，确认独立更新器接管并重启，旧文件消失、设置保留、
   `app/resc/user/update_state.json` 已写回。另用 pre6V2 逐文件覆盖升级，确认首次启动后
   包内 Python 加载新版 `tokenizers.pyd`，可访问 `tokenizers.decoders.DecodeStream`。

## 发布前命令

```powershell
& 'C:\Users\白草净华\AppData\Local\Programs\Python\Python311\python.exe' -m compileall -q config lib scripts install_deps.py install_deps
& 'C:\Users\白草净华\AppData\Local\Programs\Python\Python311\python.exe' -m unittest discover -s tests -p 'test_*.py' -q
git diff --check
```

发布前确认 `manifest.json` 中存在 `SEanima/`、Vosk、CPU ONNX、`genie_tts`、
`jieba_fast` 和 DirectML overlay，并确认不存在 `SEanima.zip`、Torch、NVIDIA、CUDA
DLL、历史 green 资产或 ZIP 发布资产。site-packages 里还必须没有纯 Python `jieba`、
`jieba_fast/analyse`、`jieba_fast/source`，也没有 `*.p`、`*.cc`、`*.lib`、`*.obj`
这类开发期文件，以及 Qt 的软件 OpenGL 回退 `opengl32sw.dll`
（`scripts/build_offline_installer.py` 会直接拒绝这样的 payload）。
