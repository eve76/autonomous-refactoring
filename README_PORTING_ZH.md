# 将重构系统用于新的 Git 仓库

[English version](README_PORTING.md) · [系统主 README](README.md)

如果目标是降低静态分析罚分，可以直接通过命令行接入新仓库。如果还希望 agent 围绕性能问题提出多个候选方案，并用实测结果选择合并版本，则需要为新仓库接入 benchmark。当前 `ferretdb` 和 `mongodb-query` 两个 profile 默认使用 `dynamic-focus`，自定义仓库默认使用 `off`。

## 1. 通过命令行运行静态重构

以 Go 仓库的 `internal/parser` 模块为例。从本项目根目录执行以下命令前，请先替换两个绝对路径和模块名，确认目标仓库工作区干净，且构建和测试命令在该仓库根目录可运行。示例使用默认 Anthropic provider，需要配置其凭据并安装 Claude CLI。首次使用时，先运行 `bash scripts/setup.sh` 安装本项目的 Python 环境和分析工具。[环境与 provider 设置](README.md)

```bash
source ./activate_project.sh

python main.py \
  --repo /absolute/path/to/my-project \
  --work-root /absolute/path/to/refactoring-runs/my-project \
  --subdir internal/parser \
  --full-worktree \
  --language go \
  --baseline-ref HEAD \
  --dynamic-mode off \
  --dupl-binary "$(command -v dupl)" \
  --build-cmd 'go build ./internal/parser/...' \
  --test-cmd 'go test ./internal/parser/...'
```

- 静态模式（`off`）和联合模式（`enforce`）默认各使用 1 个分析 agent 和 1 个编程 agent。可通过 `--analysts` 和 `--programmers` 分别指定数量。
- 将 `--work-root` 放在目标仓库外，用于保存工作树和结果。`--subdir` 指定允许修改和测量的范围。`--full-worktree` 让构建和测试能读取仓库其他部分，例如顶层的 `go.mod`。
- 构建与测试命令从工作树根目录执行。多步骤构建可以封装为仓库中的脚本，再将脚本作为命令传入。若要复现实验，可将 `HEAD` 换成固定的提交 SHA。[命令行入口](main.py)
- Go 使用 Lizard、`gocognit` 和 `dupl`。C/C++ 的重复代码检测器通过 `--duplo-binary` 指定。重复代码权重大于零时必须提供相应工具。Java 和 Python 当前缺少认知复杂度测量实现，比较不同语言的结果时应记录实际测量的指标。[静态分析实现](analysis/tools.py) · [配置校验](config.py)

## 2. 为新仓库接入 dynamic-focus

先选一个代表目标工作负载的原生 benchmark。例如，解析器可以测量处理固定输入的 `ns/op`。确定用例名称、输入、单位和指标方向后，再接入下面四处。现有协调器负责生成候选、比较合格候选并合并胜者。

| 接入位置 | 对新仓库的改动 |
|---|---|
| 仓库配置 | 在 `PROFILE_NAMES` 和 `get_production_profile()` 中为新仓库增加独立配置，填写基线、目标目录、语言、构建和测试命令、工具及超时。将名称加入 `FOCUS_PROFILES`，并同步允许值的提示。该 profile 随后会默认选择 focus。[仓库配置](production_profiles.py) · [模式配置](config.py) |
| 基准测量 | 实现 benchmark 命令和输出解析，接入初始基线测量及候选评估。保存原始结果，用稳定的用例标识、工作负载和单位配对。现有 focus 协议先预热一次，再正式测量七次。输出缺失或工作负载发生变化时，标记为不可用或不可比。[测量入口](dynamic_metrics/runner.py) · [已有比较实现](dynamic_metrics/compare.py) |
| 指标和评分 | 注册指标名称、默认权重和 CLI 允许的权重键。将每个用例的比值接入共享测量路径和 focus 评分。对耗时采用“候选均值 ÷ 基线均值”，比值小于 1 表示改善。若采用吞吐量，可先换算成单位工作耗时，使改善方向一致。[配置](config.py) · [CLI](main.py) · [共享动态罚分](analysis/penalty.py) · [focus 评分](analysis/focus_score.py) |
| 基线恢复与文件保护 | 接入已保存基线的读取、自比较、用例标签、绝对指标均值和聚合方式。将新仓库的测试、基准程序及输入数据加入相应保护规则，避免候选通过改变测量任务影响评分。[focus 协调器](coordination/dynamic_focus.py) · [候选门禁](merge_gate/focus.py) |

## 3. 验证接入

1. **检查基线。** 用同一份已保存的测量结果与自身比较。预期所有用例配对成功，每个比值为 1，动态得分为 0。
2. **检查方向和失败处理。** 用已知更快、更慢及缺少用例的样本测试解析和评分。更快的耗时样本应得到负动态分，更慢的应得到正分；缺少必要用例的候选应无法合并。
3. **检查下一轮与恢复。** 在临时仓库执行一轮。确认只有合并胜者会更新滚动基线，其提交和测量目录在下一轮以及 `--resume` 后均能正确读取。[配置测试](tests/test_dynamic_focus_config.py) · [评分测试](tests/test_dynamic_focus_scoring.py) · [门禁测试](tests/test_dynamic_focus_gate.py) · [协调器测试](tests/test_dynamic_focus_coordinator.py)

接入完成后，假设注册名为 `my-project`，在已激活的环境中运行 `python main.py --profile my-project --run-id my-project-focus-01` 即可启动该仓库的 dynamic-focus 实验。
