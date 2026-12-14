# 增量集成依赖

本项目通过 Python 依赖使用以下开源库，没有将其源码复制进求解器适配器。

| 依赖 | 上游 | 仓库标注许可证 | 本轮验证版本 |
|---|---|---|---|
| Pydantic AI Slim（OpenAI provider） | https://github.com/pydantic/pydantic-ai | MIT | 1.107.12 |
| scikit-rf | https://github.com/scikit-rf/scikit-rf | BSD-3-Clause | 1.13.0 |
| Optuna | https://github.com/optuna/optuna | MIT | 4.9.0 |

上游版权和许可证随安装的发行包保留，发行或分发依赖时应一并保留其许可证及第三方声明。传递依赖的许可证以各发行包为准。

Ansys Electronics Desktop/HFSS 和 CST 是独立工业软件，不包含在本项目内，需要相应安装和许可。本轮继续使用原生 AEDT 脚本接口，没有引入 PyAEDT-MCP、CST 社区服务器或 Mem0 服务。
