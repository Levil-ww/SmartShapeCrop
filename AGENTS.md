# AGENTS.md

## 项目目标

SmartShapeCrop 是一个面向印刷/定制设计场景的 Python/PyQt5 桌面工具，用于圆角裁剪、水池/嵌套挖洞、草图 OCR、椭圆/多洞/L 形挖角生成与素材边框补全。

## 命令

- 安装依赖：

```powershell
python -m pip install -r requirements.txt
```

- 启动：

```powershell
python main.py
```

- 命令行示例：

```powershell
python process_image.py
```

- 测试：

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
$env:CODEBUDDY_SAFE_DELETE_ENABLED='0'
python -m pytest tests/ -q -p no:cacheprovider --basetemp=.pytest_tmp
```

  `CODEBUDDY_SAFE_DELETE_ENABLED=0` 用于规避宿主 `sitecustomize.py` 的批量删除护栏
  （按单轮工具调用累计删除数计，阈值 50，命中即 `SystemExit(1)` 并级联 pytest 内部错误，
  表现为大量 `errors` 的伪失败）。判据：**同一文件单独跑通过、全量报错 = 环境伪失败**。

- 按改动范围跑针对性测试（日常改动用这条，别每次都跑全量）：

  全量 1145 条、耗时约 1.5–5 分钟（随机器负载波动）；针对性跑通常几秒到几十秒。**先按下方映射选目录/文件，
  有疑虑再退回全量。**

  | 改动位置 | 建议跑的测试 | 用例数 |
  |---|---|---|
  | `core/geometry.py`、`core/image_ops.py`、`core/corner/**` | `tests/core/` + `tests/border/` | 558 + 10 |
  | `core/lshape_border*.py` | `tests/core/test_lshape_border*.py` | 59 |
  | `services/sketch_parser/**` | `tests/sketch_parser/` + `tests/sketch/` | 68 + 64 |
  | `services/psd/**`、`services/parser/**` | `tests/integration/` | 298 |
  | `models/design_model.py` | `tests/models/` + `tests/core/` | 28 + 558 |
  | `gui/**`、`workers/**` | `tests/gui/`（需 `QT_QPA_PLATFORM=offscreen`） | 166 |
  | 跨层/架构改动、改公共数据结构 | **全量 `tests/`** | 1145 |

  （另 `tests/` 根目录下 `test_phase0_multihole.py` 4 条，只在全量里跑到。）

  用法：把表里的路径直接替换命令中的 `tests/`，例如

  ```powershell
  python -m pytest tests/core tests/border -q -p no:cacheprovider --basetemp=.pytest_tmp
  ```

  注意：`tests/core/` 体量最大（445 条），改 `core/` 公共逻辑时它才是主战场；
  只改单个功能模块时优先按文件名精确选取（如 `tests/core/test_lshape_border*.py`），
  比整个 `tests/core/` 快一个量级。

- GUI 测试：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
python -m pytest tests/gui/ -v
```

- Lint：

```text
当前未发现项目级 lint 命令或配置；不要自行引入新 lint 工具。
```

- 打包：

```powershell
python packaging/packageV2.3.0.py
```

  当前打包入口是 `packaging/packageV2.3.0.py`（配 `packaging/specs/智能裁剪设计器V2.3.0.spec`）。
  `packaging/packageV2.2.2.py` 保留备查，**不要再用于出包**（其 `PROJECT_ROOT` 关系与版本号
  均指向 V2.2.2）。`packaging/legacy/` 已不存在，无需再避让。

## 当前版本与提交推送约定

- 自 2026-11-13 起，当前开发版本统一为 **V2.3.0**，版本唯一来源为 `core/config.py` 的 `APP_VERSION`。
- 后续所有新提交及推送所含的新提交统一使用 `v2.3.0- 变更说明` 格式；沿用仓库小写 `v` 前缀风格，不再新增旧版本前缀提交。
- 推送前确认程序版本、当前打包入口及本次文档说明均对应 V2.3.0；历史提交、标签、版本报告和既有交付物保留原版本，不重写历史。
- 本次升级为 V2.3.0 并重新构建；实际验收记录随分发包附带。历史交付物不代表当前源码版本。
- 版本变更说明见 `packaging/releases/20261113-v2.3.0.md`。

## 当前状态

- 基线时间：2026-09-29，本地 Python 3.13.14，pytest 9.1.1，PyInstaller 6.22.3。
- 测试命令：日常按上文「按改动范围跑针对性测试」选目录；发版前或跨层改动跑全量。
- **当前基线：`1145 passed`，0 failed / 0 error**（2026-09-29 更新：新增 38 条
  `apply_lshape_geometry` 独立单元测试 + Builder 集成测试。
  本环境全量实跑 1145 passed in 228.79s，0 failed / 0 error）。
  演进：501 → 671 → 680 → 704 → 732 → 805 → 813 → 818 → 820 → 832（当日提交自然增长）
  → 842（综合形状阶段 0 新增 `tests/gui/test_composite_panel_wiring.py` 10 条）
  → 852（综合形状 D6 新增 `tests/gui/test_composite_d6_mode_roundtrip.py` 10 条）
  → 859（D8 修复新增 `tests/gui/test_lshape_panel_lazy_guard.py` 7 条）
  → 868（综合形状阶段 3 新增 `tests/sketch_parser/test_composite_ocr_roles.py` 9 条）
  → 872（综合形状 P1 Worker 侧支持新增 `tests/integration/test_composite_worker_p1.py` 4 条）
  → 879（综合形状 A①② 新增 `tests/integration/test_composite_real_material_samples.py` 3 条
  + `tests/integration/test_legacy_mode_pixel_goldens.py` 4 条）
  → 889（综合形状 A③ 新增 `tests/gui/test_composite_close_retire.py` 10 条，全量实跑确认）
  → 899（九次更新 Builder 契约测试新增 `tests/integration/test_design_builders_contract.py`
  10 条）
  → **905**（补提交 3 个缺失测试文件共 19 条 + 修复 `cancel_composite_parse` 悬垂引用；
  全量实跑 905 passed in 135.87s，0 failed / 0 error）
  → **917**（Builder 边界契约 7 条 + Adapter 字段映射直接断言 5 条；
  全量实跑 917 passed in 150.93s，0 failed / 0 error）
  → **940**（Params 内嵌验证 18 条 + Composite 错误路径 5 条；
  全量实跑 940 passed in 175.05s，0 failed / 0 error）
  → **953**（`build_multihole_geometry` 独立单元测试 13 条；
  全量实跑 953 passed in 182.63s，0 failed / 0 error）
  → **1005**（Worker snapshot 构造 26 条 + `apply_pool_geometry` 独立单元 26 条；
  全量实跑 1005 passed in 170.32s，0 failed / 0 error）
  → **1071**（Adapter 边界 27 条 + 端到端验证链契约 39 条；
  全量实跑 1071 passed in 168.71s，0 failed / 0 error）
  → **1107**（多洞 UI 覆盖 17 条 + `apply_composite_geometry` 19 条；
  全量实跑 1107 passed in 235.84s，0 failed / 0 error）
  → **1145**（`apply_lshape_geometry` 19 条 + Builder 集成 15 条 + 补充 4 条；
  全量实跑 1145 passed in 228.79s，0 failed / 0 error）。
- 不带 `--basetemp` 时临时目录落 `%TEMP%`，耗时约 225s 且更易受权限影响；两次数字**不可纵向比**。
- 当前没有已确认的功能性测试失败。
- 当前未发现项目级 lint 命令或配置，未运行 lint。
- 打包命令会写入 `build/`、`dist/` 等产物；在用户要求不改文件时不要运行。
- 最新交付物：`dist/SmartShapeCropV2.3.0-20261113.zip`（约 205.2 MiB，2026-11-13）；本次全量验收 2119 passed，详情见同批次验收报告。历史测试基线记录保留。
  **时效铁律**：出包后必须确认 exe 时间戳 ≥ 最新源码时间戳。

## 代码风格

- 语言/框架：Python + PyQt5。
- 包管理：`requirements.txt` + `pip`。
- 测试框架：pytest，配置见 `pytest.ini`。
- 优先沿用现有架构边界：`core/` 放纯业务逻辑，`services/` 放外部能力封装，`gui/` 放 UI，`workers/` 放 QThread 调度，`models/` 放数据模型。
- `workers/` 不应导入 `gui/`。
- 测试必须使用 `assert`，不要用 `return <bool>` 代替断言。
- 保持兼容 shim，除非用户明确要求迁移旧导入路径。
- 不要硬编码本机绝对路径，例如 `D:\SmartShapeCrop\...`。
- 提交信息统一使用 `v2.3.0- 变更说明`；后续提交与推送遵循上文「当前版本与提交推送约定」。

## 禁止

- 不要修改用户未要求的文件；改动前先看 `git status`，不要回退已有未提交改动。
- 不要安装 `python-qt5`，它会与 `PyQt5` 冲突并可能破坏 Windows DLL 加载。
- 不要把正式 pytest 测试放进 `scripts/`、`_archive/`、`packaging/` 或 `ProductSummary/`。
- 不要用 `packaging/packageV2.2.2.py` 出包；当前打包入口是 `packaging/packageV2.3.0.py`。
- 不要随意清理或改写 `logs/`、`build/`、`dist/` 生成物，除非任务明确涉及诊断、构建或打包。
- 不要改 `.venv/`、`.git/`、`.idea/`、`.pytest_cache/`、`.workbuddy/`。
- 涉及依赖安装、打包环境、OCR/Tesseract 路径、删除文件、数据库/持久化格式迁移、批量移动历史文档或更改测试基线时，先问用户。

## 主要目录

- `core/`: 几何、图像渲染、裁剪、圆角、配置、日志、L 形边框补全。
- `services/`: 文件名解析、模板匹配、草图/OCR 解析、PSD 加载。
- `gui/`: PyQt5 面板、对话框、画布和界面逻辑。
- `workers/`: 后台线程 worker。
- `models/`: 数据模型。
- `tests/`: pytest 测试。
- `scripts/`: 人工诊断和验证脚本，不进 CI。
- `packaging/`: PyInstaller 打包入口与 spec。
- `ProductSummary/`: 历史和产品文档。

## Agent skills

### Issue tracker

Issues and specs live in GitHub Issues; use the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Domain docs

This is a single-context repository; read root `CONTEXT.md` and `docs/adr/` when present. See `docs/agents/domain.md`.
