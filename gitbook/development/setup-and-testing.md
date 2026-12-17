# 开发与测试

本页说明如何建立开发环境并运行不依赖真实上游的测试。

## 安装开发依赖

测试需要 pytest、pytest-asyncio 以及两个官方 SDK。运行时依赖由包本身声明：

```bash
python -m pip install -e .
python -m pip install pytest pytest-asyncio openai anthropic
```

前端测试另外需要 Node：

```bash
node --experimental-vm-modules --test tests/test_*.mjs
```

## 部署机（pi5）上的测试环境

`pi5` 的架构与开发机不同，仓库内的 `.venv` 是 macOS 产物，在 Pi 上无法执行。
测试需使用部署机上自建的 Linux 虚拟环境，它位于仓库外，避免与仓库内目录混淆：

```bash
python3 -m venv /home/pi/workspace/rotor-venv
/home/pi/workspace/rotor-venv/bin/python -m pip install -e .
/home/pi/workspace/rotor-venv/bin/python -m pip install pytest pytest-asyncio openai anthropic
```

运行测试时直接指定该解释器：

```bash
cd /home/pi/workspace/rotor
/home/pi/workspace/rotor-venv/bin/python -m pytest -q
```

`asyncpg` 等依赖在 ARM 上可能从源码编译，首次安装耗时较长且受网络影响，失败时重试即可。

## 运行测试

运行全部测试：

```bash
pytest
```

按功能运行：

```bash
pytest tests/test_routing.py
pytest tests/test_fallback.py
pytest tests/test_responses_protocol.py
pytest tests/test_anthropic_protocol.py
pytest tests/test_conversation_store.py
```

协议、路由、记账和会话测试大量使用模拟对象，不要求真实供应商凭据。以下文件则
包含面向真实或本地运行网关的调试/集成脚本，运行前应阅读其环境变量和清理行为：

```text
tests/test_gateway.py
tests/test_openai_sdk.py
tests/test_anthropic.py
tests/test_debug.py
```

## 代码入口

| 范围 | 位置 |
| --- | --- |
| FastAPI 应用 | `src/rotor/main.py` |
| 客户端和管理路由 | `src/rotor/api/` |
| 路由、fallback、记账 | `src/rotor/gateway/` |
| 协议与 provider adapter | `src/rotor/adapters/` |
| 持久化模型 | `src/rotor/models/` |
| 会话存储 | `src/rotor/conversations/` |
| 浏览器管理页 | `src/rotor/frontend/` |

修改协议行为时，应同时增加非流式、流式、工具调用、usage 和错误路径的回归测试。
修改路由行为时，应验证优先级边界、亲和、冷却和候选诊断。
