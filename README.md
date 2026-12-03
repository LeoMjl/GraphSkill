# GraphSkill Research Codebase

GraphSkill 是一个面向智能体持续任务的独立 Python 研究实现，对应论文
*Organize Your Skills More Flexibly: GraphSkill for Conditional Composition of Atomic Skills in Agents*。
以抽象能力为节点、条件化依赖为边，把完整工作流的复用转换为能力级组合复用。

这是新建的可复用实验框架，不是旧 ALFWorld/StableToolBench 运行的复刻或成绩证明。
不修改 `experiments/`，不继承历史图，不启动任何 GPU 服务。当前离线 demo 和测试使用
显式脚本化模型返回值与本地纯函数工具，验证控制逻辑而非真实 LLM 表现。

## 结构

| 模块 | 职责 |
|---|---|
| `graphskill/graph.py` | 抽象能力、条件边、执行轨迹、证据、图持久化 |
| `graphskill/learning.py` | 轨迹抽取、证据审核、全图能力覆盖、裂变、虚拟边 |
| `graphskill/engine.py` | 全图入口、沿边执行、实时绑定、局部验证、ReAct 回退 |
| `graphskill/model.py` | 统一模型接口、提示词加载、严格 JSON、离线脚本模型 |
| `graphskill/variants.py` | R/E/EF/EV/EFV 消融配置入口 |
| `graphskill/tools.py` | 显式注册的工具及输入检查；不默认提供任意命令执行工具 |
| `graphskill/prompts/` | 独立版本管理的关键提示词 |
| `tests/` | 结构约束、学习机制、执行逻辑及反例测试 |
| `examples/` | 可复现的本地示例 |

## 快速开始

Python 3.10+，运行时只需要标准库。不需要安装第三方依赖或模型。

在 PowerShell 中：

```powershell
cd D:\MyCodes\RAG-embed\graphskill_codebase
python -m unittest discover -s tests -v
python -m examples.demo
python -m examples.fission_demo
```

两个示例分别展示空图学习→虚拟边→新任务验证、候选能力驱动的复合技能裂变。
如果需要在其他程序中导入，可以安装成 Python 包（构建环境需 setuptools）：

```powershell
python -m pip install -e .
```

## 方法与提示词

模型负责语义判断（能力边界、等价性、拆分、接口兼容、选择、结果判断）。
代码负责执行事实、图结构、工具白名单、角色映射、预算、记录与持久化。
模型输出必须是单一 JSON 对象；无效输出不应自动猜测、补造证据或增加边。

| 论文机制 | Prompt | 关键决策 |
|---|---|---|
| 原子技能抽取 | `extract.md` | 从实际记录中选择能力，不规定至少几步或必须多工具 |
| 来源证据审核 | `validate_source.md` | 候选能力是否由实际输入、动作、观察支持 |
| 全图准入 | `admission.md` | 复用节点 / 复用已有路径 / 裂变 / 新增 / 延迟 |
| 原子技能裂变 | `fission.md` | 提取共享能力、重组原有执行路径与受影响连接 |
| 裂变审核 | `validate_fission.md` | 核验候选片段、原能力覆盖和接口连续性 |
| 虚拟边构建 | `virtual_edges.md` | 通过抽象角色和前提提出尚未验证的连接 |
| 边验证 | `validate_edge.md` | 实际证据判定 supported / failed / unknown |
| 真实轨迹连边 | `observed_connections.md` | 从常规轨迹发现已存在能力之间实际发生的连接 |
| 轨迹连边审核 | `validate_observed_connection.md` | 独立核验实际执行双方、抽象映射及公开证据 |
| 全图入口定位 | `entry.md` | 根据当前任务和公开状态，从已有能力中选择入口 |
| 沿边选择 | `successor.md` | 只允许选择当前节点已有的出边，或退出 |
| 技能执行 | `skill_action.md` | 按当前任务和工具规范生成实际参数 |
| 技能完成审核 | `validate_skill.md` | 依据局部真实执行记录验证工作是否完成 |
| 常规执行 | `react.md` | 无图时或回退后执行常规动作、提出答案或结束 |

### 1. 能力抽象与准入

`Skill` 保存前提、输入角色、步骤、输出角色、完成条件以及工具范围。
原子技能是独立调度单元，可以涵盖一个工具或多个步骤。
具体参数由模型根据新任务在运行时绑定；不把历史对象 ID 固化成技能入口。

候选能力必须经源轨迹核验。准入提示词提供完整活动图，模型必须确认全图检查范围，
之后选择覆盖该能力的已有节点、已有路径、内部片段裂变、新增或者延迟。
关联和补充经验不能计为技能执行成功。

### 2. 原子技能裂变

仅当候选能力在已有技能内部可被独立暴露时考虑裂变。
裂变提案描述共享片段、原技能重建路径及连接；使用独立审核和图结构检查，
在提交前检验重组可行性。旧节点与旧边保留历史但不参与通常调度。
原有执行成功证据不自动传给新节点或新边。

### 3. 虚拟边与真实验证

连接包含 source、target、适用条件、输入角色映射、目的。
映射以抽象角色为单位，如 `{"text":"output.summary"}`，而不是某次任务中的固定 ID。
真实轨迹也可支持补充已存在能力之间的条件连接；此过程与虚拟边推测独立，不计作图内技能调用。
虚拟边可尝试，但仅联合执行中前提、绑定、目标工作三个方面都有公开证据支持，
才标为 validated。无证据为 unknown；记录失败不等同于删除能力。
悬停或退役边不参加正常沿边选择。

### 4. 在线执行

首次先进行全图入口定位；进入图内后只能沿已有出边选择。
当无可用连接或技能失败，返回共享常规控制器。在真实新观察后方可考虑重入。
技能工具调用必须受技能范围与注册表限制；任务、技能、模型调用均有限预算。
默认在每个任务结束后学习并跨任务保留图。如果设置 `RunConfig(learn_during_task=True, learning_interval=3)`，则在图外常规动作积累新轨迹后也可触发学习，并保存后重新评估入图。学习与执行共用模型调用预算。
启用 `run_logs_dir` 后，每个任务保留带唯一 run_id 的完整记录，便于回查已验证边的原始执行证据。
最终模型提出答案不等价于任务成功；只有提供独立 evaluator 且通过时才可标为 verified。

## 接入自己的模型

框架不绑定 LangGraph、OpenAI SDK 或指定模型；只需实现 `decide(prompt_name, payload)`，
或者注入现有 completion 函数：

```python
from graphskill import PromptModel

def completion(messages):
    # 使用你已配置的模型客户端发送 messages。
    # 返回单一 JSON 对象字符串，或 dict。
    return existing_client.chat(messages)

model = PromptModel(completion)
```

`PromptModel` 从 prompts 目录载入对应角色提示词；历史记录、技能描述、工具响应等
作为数据通过 user message 传入，不能当作高优先级指令。

下面是最小工具注册与连续任务执行示例（需要注入上面的真实 completion）：

```python
from graphskill import Graph, ToolRegistry, RunConfig, make_engine

tools = ToolRegistry()
tools.register(
    "word_count", "Count words in the supplied local text",
    {"type": "object", "properties": {"text": {"type": "string"}},
     "required": ["text"], "additionalProperties": False},
    lambda text: {"count": len(text.split())},
)
graph = Graph()
engine = make_engine("EFV", model, tools, graph=graph,
                     config=RunConfig(max_model_calls=80, max_tool_calls=24,
                                      learning_model_reserve=12),
                     checkpoint="runs/graph.json", run_logs_dir="runs/traces")
result = engine.run("Count words in the text", {"text": "GraphSkill learns capabilities"})
print(result.to_dict())
# 在同一 Engine 执行下一个任务，可继续复用并更新 graph。
# 也可使用 Graph.load("runs/graph.json") 加载自己的检查点。
```

工具注册表支持 JSON Schema 的明确子集：type、properties、required、
additionalProperties（布尔值）、enum、items；支持 description/title/default
作为说明。未支持的约束会被拒绝，不静默跳过。注册者需负责工具的业务权限及实际副作用。

真实模型调用、工具接入与正式评测需要应用方实现适配器。
若在本项目连接 Qwen3-14B-AWQ 服务，遵循上层 AGENTS.md：
仅允许 GPU 0 的 18080 服务，实验开始和任务边界必须另行核验远端服务的实际 GPU 归属。
这里不代替 GPU 核验，也不自动选择、部署或启动其他端点。

## 消融设置

| 配置 | 启用图执行和学习 | 裂变 | 新增虚拟边 |
|---|---|---|---|
| R (ReAct) | 否 | 否 | 否 |
| E | 是 | 否 | 否 |
| EF | 是 | 是 | 否 |
| EV | 是 | 否 | 是 |
| EFV | 是 | 是 | 是 |

用 `make_engine("R", model, tools)`、`make_engine("E", model, tools)` 等构造不同试验组。
基线共享工具、常规提示词与模型接口。不同配置应独立空图，使用同一任务流，
保证预算和评价协议明确；裂变需要的重建连接与额外探索性虚拟边是不同机制。
禁止将关联事件、提出的答案、脚本化演示等计为真实测试成功。

## 可复现性边界

离线测试证明的是实现契约及反例处理，不证明真实模型能可靠抽取、裂变或规划。
正式实验需要以真实模型、完整环境和独立评价器重新验证协议，
并单独报告技能调用、局部证据、成本和最终任务成功。
