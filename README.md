# EM-Doctor Community

EM-Doctor 是面向计算电磁学的本地仿真工作台。可以用它检查网格和时间步、分析 S 参数、运行一维 FDTD，也可以在 Windows 上对已有 HFSS 工程执行批量求解和参数搜索。

**只做本地计算无需模型密钥或 HFSS。** 对话排错和智能规划需要配置模型服务。模型负责提出方案，后端校验参数，用户确认执行后才会提交智能方案。也可以直接通过页面或 API 提交任务。

## 能力与依赖

| 功能 | 实现与边界 | 需要安装或配置 |
|---|---|---|
| 电磁验算 | 波长、网格与 CFL、微带线阻抗与线宽反算、波导截止频率、趋肤深度 | 基础依赖 |
| 本地仿真 | 一维 Maxwell FDTD，Yee 网格与一阶 Mur 吸收边界 | 基础依赖 |
| Touchstone 分析 | 内置解析器读取 `.s1p` 和 `.s2p`；扩展分析支持 1–16 端口、无源性和互易性检查 | 多端口扩展需要 scikit-rf |
| 知识库与对话 | SQLite 保存材料、案例与评测记录。分层排错、证据标注和自检由提示词引导，仍需核实模型输出 | 在线对话需要兼容 OpenAI 的模型服务 |
| HFSS 批处理 | 在独立副本中运行已有、自包含的 HFSS Driven 工程，支持一个或两个激励。可导出 S 参数、收敛报告和日志 | Windows、可用的 AEDT/HFSS 与许可证 |
| 参数优化 | Optuna TPE。限已有设计局部数值变量，最多 4 个变量、12 轮 | HFSS 和 Optuna |
| 智能规划 | 生成结构化方案，支持补充信息、参数校验、幂等执行和结果报告 | Pydantic AI 和模型服务 |

CST 适配器仅生成执行计划并返回 `needs_worker`。当前没有可直接执行的 CST 或 COMSOL 求解器，也不支持从文字新建 HFSS 几何。离线解析多端口文件不会扩大 HFSS 的激励数量上限。

## 快速开始

建议使用 Python 3.11 或更新版本。以下命令在仓库根目录的 Windows PowerShell 中运行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run.py
```

打开 [工作台](http://127.0.0.1:8797) 或 [API 文档](http://127.0.0.1:8797/docs)。首次使用可先运行默认一维 FDTD，检查计算和结果显示。其他系统可将 Python 路径换成 `.venv/bin/python` 运行本地计算。

需要智能规划、Optuna 或多端口扩展时，停止前一个服务，改用以下环境。扩展依赖已包含基础依赖。

```powershell
python -m venv .venv-integrations
.\.venv-integrations\Scripts\python.exe -m pip install -r requirements-integrations.txt
.\.venv-integrations\Scripts\python.exe run.py
```

可从 [.env.example](.env.example) 复制一份本地 `.env`，按需填写 `EM_LLM_BASE_URL`、`EM_LLM_MODEL` 和 `EM_LLM_API_KEY`。如果自动发现 HFSS 失败，可用 `EM_HFSS_EXE` 指定本机的 `ansysedt.exe`。临时工作根目录可用 `EM_HFSS_TEMP_ROOT` 指定，使用可写的 ASCII 路径。

## 数据与使用安全

- **仅供可信的单用户本机使用。** 默认监听 `127.0.0.1:8797`。服务没有用户鉴权和工程路径白名单，项目标识只用于分组。不要直接暴露到局域网或公网。只打开可信的工程和依赖文件。
- 主页面和轻量版只在当前页面内存中保留输入的模型密钥和 GitHub 令牌。刷新后需要重新输入。首次加载会清理当前浏览器、当前站点下旧设置中的凭据，其他浏览器、端口或旧版页面需要分别清理。不要在共享设备上输入敏感凭据。
- Windows 上，`POST /api/profiles` 使用当前用户的 DPAPI 保护持久密钥，并绑定模型服务地址。服务启动时迁移可处理的旧明文。更换用户、机器或地址后可能需要重新填写密钥。非 Windows 环境请使用环境变量或本次请求凭据。无法迁移的旧记录可能仍含明文，后端会记录警告并拒绝使用，请重设或删除。历史数据库备份和 `.env` 不受此加密保护。
- **切换服务时重新核对地址与密钥。** 支持 HTTPS 和本机环回 HTTP。后端只向匹配协议、主机、端口和 API 路径的地址发送已保存密钥或环境密钥。主动输入的密钥会发送给所选服务。模型调用禁止跟随重定向。轻量代理需另外确认其上游地址。远程对话与规划可能发送提示词、工程路径、历史摘要和检索到的案例。请先确认数据外发权限。
- 数据库和求解产物默认位于 `data/`。产物可包含完整工程副本、结果和日志。不要提交 `.env`、数据库、原始工程、许可证或仿真产物。当前 [.gitignore](.gitignore) 覆盖默认运行目录，其他位置的工程及导出文件需自行检查。
- `lite-standalone/` 是独立演示版，包含可联网的代理。主程序不需要启动该代理。

## HFSS 工作流

1. 在 `GET /api/engines` 核对实际引擎与参数，填写工程绝对路径、设计、Setup 和 Sweep。保持项目标识一致，便于查询历史记录。
2. 核对核心数、超时和输出选项。
3. 手动提交任务，或先生成智能方案再确认执行。工业任务串行执行。本地求解使用独立线程池。可取消排队任务，服务重启后中断任务会标记为 `interrupted`，不会自动重跑。
4. 查看 `convergence_status`、`validation_status`、`project_saved` 和 `project_verified`。选择导出网络数据时，保存重开校验会逐点比较完整复数 S 矩阵。**任务完成不代表收敛，收敛也不代表物理精度已验收。** 仍需网格加密对照或实测验证。

## API 示例

- `GET /api/agent/memory?project_id=demo` 查询项目记录。
- `POST /api/agent/plans` 生成方案，`POST /api/agent/plans/{id}/execute` 执行，`GET /api/agent/plans/{id}/report` 获取报告。
- `POST /api/jobs` **直接提交计算**，`GET /api/jobs/{id}` 查询任务，`POST /api/jobs/{id}/cancel` 取消排队任务。

以下两个请求体用于 `POST /api/jobs`，分别执行单次求解和带内最差 S11 优化。请替换示例路径、变量和求解设置。实际执行会占用 HFSS 许可证。

```json
{
  "project_id": "coax-study",
  "solver": "hfss",
  "params": {
    "project": "C:/models/Coax_Bend.aedt",
    "design": "HFSSDesign1",
    "setup": "AnalysisSetup",
    "sweep": "FreqSweep",
    "cores": 4,
    "timeout_seconds": 600,
    "outputs": ["touchstone", "solver_log", "convergence"]
  }
}
```

```json
{
  "project_id": "coax-study",
  "solver": "hfss-optimize",
  "params": {
    "base_params": {
      "project": "C:/models/Coax_Bend.aedt",
      "design": "HFSSDesign1",
      "setup": "AnalysisSetup",
      "sweep": "FreqSweep"
    },
    "search_space": [{"name": "bend_angle", "low": 49, "high": 51, "unit": "deg"}],
    "n_trials": 3,
    "objective": "worst_s11_db",
    "band_ghz": [0.1, 5.0],
    "s11_limit_db": -30
  }
}
```

## 测试

### 提交与推送保护

每次新克隆都要单独安装钩子。在 Windows x64 项目根目录执行以下命令。安装脚本校验官方压缩包的 SHA-256，只写入当前仓库的 Git 钩子目录，遇到已有自定义钩子会停止。

~~~powershell
New-Item -ItemType Directory -Force work | Out-Null
Invoke-WebRequest https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_windows_x64.zip -OutFile work/gitleaks.zip
python -I scripts/guard.py install --archive work/gitleaks.zip
python -I scripts/guard.py staged
python -I scripts/guard.py history
~~~

其他平台请在 PATH 中安装 Python 3（命令名 python）和 Gitleaks 8.30.1，再执行 `python -I scripts/guard.py install`。扫描在本机运行，提交前检查完整暂存快照，推送前检查所推引用的全部可达文件版本。历史检查需要完整克隆。GitHub Actions 未启用。如需远端复查，请在拥有 workflow 权限后将 scripts/security.yml.example 移到 .github/workflows/security.yml 并提交。钩子可能被绕过，不能替代人工审查。

科研脚本、未发表算法及数据请放在仓库外，或放入 private/、research/、datasets/。本仓库默认只接受不超过 5 MiB 的 UTF-8 文本，并拒绝受保护路径、二进制、符号链接、子模块及 LFS 指针。普通 Python 源码的研究归属无法自动判断。提交前仍需检查暂存差异和提交说明，切勿在文件名、提交消息或标签中填写凭据。扫描告警仅显示文件、行号和规则。若真实密钥已经上传，请立即撤销或轮换，并排查历史副本。

### 依赖安全检查

在独立环境中核对当前平台两套依赖及其间接依赖。检查会联网向包索引查询版本及安全公告，不会修改应用环境。缺少可用二进制包、查询失败或命中已知漏洞时返回非零状态。

```powershell
python -m venv .venv-audit
.\.venv-audit\Scripts\python.exe -m pip install --upgrade pip pip-audit
.\.venv-audit\Scripts\python.exe scripts/audit_dependencies.py
```

审计按当时可解析的版本执行，不是已部署环境的版本快照。请另在实际运行环境执行 `python -m pip check` 检查依赖兼容性。没有已知公告不保证没有漏洞。

### 回归测试

在扩展环境运行后端回归测试。前端检查另需 Node.js。

```powershell
.\.venv-integrations\Scripts\python.exe -m unittest discover -s tests -v
node tests/verify_frontend.cjs
```

运行回归测试不等于完成真实 HFSS 重算。

## 项目与许可

- [第三方依赖说明](THIRD_PARTY_NOTICES.md)
- [MIT License](LICENSE) 适用于本项目代码，不包含商业仿真软件及其许可证。
