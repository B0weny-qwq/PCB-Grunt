# PCB Grunt

**简体中文** · [English](README.en.md) · [工艺配置](#工艺配置) · [快速开始](#快速开始) · [效果预览](#效果预览) · [Agent Skill](SKILL.md)

**给高密度 BGA 做一版能动手改的扇出草图。**

两路网口都想放在芯片北侧，哪组复用脚更顺？DDR 从西边出，哪些线要换层，哪些会在出口处交叉？PCB Grunt 把这些问题提前到布局阶段。你描述接口和方位，Agent 整理候选分配，Python 脚本查球表、查冲突、试扇出，再把结果交给你判断。

<p align="center">
  <img src="docs/assets/pcb-grunt.gif" width="800" alt="RK3576 六层结构展开、四向短扇出，以及 LPDDR4X、双 MAC、CSI、UFS、USB 3.0 和 HDMI 局部走线">
</p>

项目由 [Skill](SKILL.md) 和[本地脚本](scripts/pcb_workflow.py) 组成。可以直接跑命令，不需要 MCP 服务。**目标是省下反复查表、分组和试走线的时间，最终布局和电气判断仍由工程师负责。**

## 效果预览

| 球位规划 · Locked V2 | 短扇出 · CleanBGA |
| :---: | :---: |
| [![RK3576 顶视球位图，按接口分组](docs/assets/rk3576-locked-v2.png)](docs/assets/rk3576-locked-v2.png) | [![KiCad 顶底层叠图，按网络着色](docs/assets/rk3576-cleanbga.png)](docs/assets/rk3576-cleanbga.png) |
| 698 球中已分配 568 球，先看接口朝哪边走 | 加入 USB3 OTG1 后分配 575 球，查看顶底层实际铜线 |

两张图对应不同版本。右图是从 KiCad 铜层导出后按网络着色的叠图，灰色为 GND。点击图片可看原图。

| LPDDR4X · DQ 与地线 | 双 MAC · ETH0 / ETH1 | MIPI CSI3 · CLK / D3 |
| :---: | :---: | :---: |
| ![DDR 单端线与地线](docs/assets/preview-ddr.png) | ![两组 RGMII 出口](docs/assets/preview-mac.png) | ![CSI3 差分出口](docs/assets/preview-csi3.png) |
| **UFS · TX** | **USB 3.0 · OTG1** | **电源 · 四象限就近引出** |
| ![UFS 发送对](docs/assets/preview-ufs.png) | ![USB 超高速收发对](docs/assets/preview-usb.png) | ![分电源域的短引线与孔位](docs/assets/preview-power.png) |

**为什么只做短扇出？** 一根线出了球阵，层和方向就已经决定了后续很多绕行。先把最难改的出口顺序、差分极性和过孔位置看清楚，接到哪里、怎么等长，留给真实的器件布局决定。

## 快速开始

**Python 3.11+**。下面的示例只需要仓库里的 [RK3576 V1.5 球表](presets/chips/rk3576/pinout_v1.5.json) 和 [ETH0 草案](examples/rk3576-eth0.csv)，不用安装 KiCad 或嘉立创 EDA。

```sh
git clone https://github.com/B0weny-qwq/PCB-Grunt.git
cd PCB-Grunt
python -m venv .venv
```

在仓库根目录安装依赖。Windows 用 `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"`，macOS / Linux 用 `.venv/bin/python -m pip install -e ".[dev]"`。下面的脚本会自动使用 `.venv`。

### 工艺配置

Windows 双击 [PCB-Grunt.cmd](PCB-Grunt.cmd)，或在要保存方案的工程目录运行：

```sh
python scripts/pcb_workflow.py cli fab ui
```

![嘉立创工艺配置与过孔尺寸预览](docs/assets/fab-ui.png)

选层数、板厚、铜厚和叠层，再选工艺。以下是 **PCB Grunt 的项目预设**，不是嘉立创收费档位。示例按六层、外层 1 oz 列出，尺寸为 **钻孔 / 孔盘外径**。

| 选型 | 线宽 / 线距 | 通孔 | 用途 |
| --- | --- | --- | --- |
| 默认 | 4 / 4 mil | 12 / 18 mil | 常规起点 |
| 极限 | 0.09 / 0.09 mm | 0.30 / 0.40 mm | 保留常规钻孔，缩小焊环，需复核余量 |
| 小孔 | 0.09 / 0.09 mm | 0.20 / 0.35 mm | 高密度试算，可能加价 |
| 自定义 | 独立设置 | 独立设置 | 可读取嘉立创专业版以 mil 导出的外层 Track、Safe Spacing、Via Size 和孔距，异网间距取相关项最大值 |

**试算**只使用当前草稿，可直接跑内置 ETH0 或选自己的 `balls.json`。**另存方案**只存副本。**应用到求解器**后，同目录下的 `cli bga solve` 与 `cli fab emit-rules` 自动使用当前方案，显式 `--stackup` 优先。记录保存在当前目录的 `output/fab-profiles/`，不改 PCB，不影响固定 CleanBGA 重建。盘中孔默认关闭，单独授权。

数据来源（2026-12-15）：[嘉立创硬板工艺能力](https://www.jlc.com/portal/vtechnology.html)、[JLCPCB 叠层表](https://jlcpcb.com/impedance)。内置 7 个四层或六层 1.6 mm 叠层，其他组合标为自定义。GUI 方案不套用旧示例的阻抗或延时；嘉立创脚本参数仅记录几何约束，不写入原生 DRC。报价以[实际计价](https://pcb.jlc.com/newOrder/)为准。

### 1. 选一组引脚

```sh
python scripts/pcb_workflow.py cli pinmux query ETH0 --edge NORTH --mux M0
```

查询返回 18 个候选功能。示例选用 12 根 RGMII 信号和 MDC、MDIO 两根管理线，不占用 MCLK 和三个 PTP 相关功能。下面是 CSV 的前几行：

```csv
ball,net,function,tier,group
1A7,ETH0_MDC,ETH0_MDC_M0,LS,ETH0_MGMT
A9,ETH0_MDIO,ETH0_MDIO_M0,LS,ETH0_MGMT
B11,ETH0_TXCLK,ETH0_TXCLK_M0,HS_SE,ETH0_TX
```

`ball` 是球号，`net` 是原理图里的网络名，`function` 是芯片复用功能。这三列必填。`edge` 表示球在封装上的方位，不是对端器件的位置。

### 2. 校验并导出

```sh
python scripts/pcb_workflow.py pins --assignment examples/rk3576-eth0.csv --out output/eth0
```

| 文件 | 打开后看什么 |
| --- | --- |
| `pinmux.json` | 重复球号、不支持的功能、复用组冲突和有数据可查的电压冲突 |
| `pinmap.csv` | 14 项分配及方位、坐标，供原理图核对，不是完整网表 |
| `balls.json` | 含未分配位置的 698 球几何输入，坐标和直径单位为 mm |

`pins` 不覆盖已有目录。校验冲突时只写报告，不出 CSV。**示例中 14 个信号都缺电压域数据**，会列在 `missing_power_domain`；`unspecified_voltage` 则表示已知电压域但草案没填电压。两种情况都要回查原理图。

### 3. 试一次扇出

```sh
python scripts/pcb_workflow.py cli bga solve --spec output/eth0/balls.json --out-dir output/sketch
```

打开 `output/sketch/l1_fanout.png` 看顶层草图，在 `fanout_result.json` 中查看孔位和线段。示例实测：GUI 选「小孔」并允许盘中孔后，**3 根顶层直出、6 个普通孔、5 个盘中孔**。关闭盘中孔时 `B9` 至 `B13` 没有候选孔位。只有 `metrics.solver_status` 为 `OPTIMAL` 或 `FEASIBLE` 才表示当前模型有解；无解会保留诊断并返回非零退出码。

通用求解器用 OR-Tools CP-SAT 选择孔位和同网电源、地的共孔方案。没有应用过 GUI 方案时，CLI 仍读取旧示例 `jlc_6l_3313a`，但不再根据 `pofv_free` 推断许可。临时覆盖用 `--allow-via-in-pad` 或 `--no-via-in-pad`。

## 作为 Skill 使用

```sh
python scripts/package_skill.py --install
```

安装到 `$CODEX_HOME/skills/pcb-grunt`，未设置时使用 `~/.codex/skills/pcb-grunt`。本机版绑定当前仓库，不会覆盖已有安装。下一轮对话可以这样说：

> $pcb-grunt 帮我查 RK3576 北侧的 ETH0 M0，保留 MDC 和 MDIO，按收发方向分组。先给我 CSV 和冲突报告，缺电压信息的球单独列出，先别改板。

要带到另一台机器上，可以执行 `python scripts/package_skill.py --archive output/pcb-grunt-skill.zip`。解压后在 `pcb-grunt` 目录按 `requirements.txt` 安装依赖。压缩包包含脚本、源码和预设，不包含私有 PCB 工程。

## 如何读懂审图结果

下面是开头 **CleanBGA 专用案例** 的工程回读结果，不是上面 14 根 ETH0 示例的输出。

| 检查项 | 实测 | 含义 |
| --- | ---: | --- |
| 信号短出口 | 148 / 217 | L1 直出 103 根，L6 引出 45 根；不代表已接到对端 |
| GND 球接孔 | 265 / 268 | 使用 61 个地孔，按实际铜连接统计 |
| 电源球接孔 | 89 / 90 | 仅到过孔，不代表供电路径完整 |
| 出口逆序 | 0 对 | 仅统计可与参考板 PCB5 比较的 71 根网络 |
| 跨层投影交叉 | 22 对 | 不同层的线在顶视图相交，和同层短路是两件事 |

出口顺序正确，不代表中途没有交叉。审图时还要分清信号类型：RGMII 和 DDR DQ 是单端线，DDR CLK、DQS 才按差分对处理。不要为了消掉交叉擅自调换 P/N、lane、DQ 或 CA。

<details>
<summary>专用案例依赖、复现范围和未解决项</summary>

`review` 只读回查固定样板。传入 `--reference` 才对比 PCB5 出口顺序；没有参考时 `inversions: null` 表示未测。`rebuild` 保留 Direct R3 的信号铜线，重新求解电源和地，另存嘉立创工程副本。加 `--kicad` 可导出六层审图页。

这些命令依赖未发布的原始板、锁脚、规则与本地 EDA 打包环境，**不能用公开示例直接重建演示板**。输入要求见 [SKILL.md](SKILL.md) 和[回读脚本](scripts/rk3576_workflow.py)。

本版仍有 27 条差分线宽告警、7 对短段长度差超过 10 mil，另有 7 个球位与参考分配不同。投板前还需要核对封装和球表、确认盘中孔与焊环工艺、重铺铜、运行原生 DRC，并检查阻抗、回流和双端时序。

</details>

## 开发与测试

```sh
python scripts/pcb_workflow.py --help
python scripts/pcb_workflow.py cli --help
```

在已激活的 `.venv` 中运行 `python -m pytest -q`。依赖本地工程的用例在缺少相应文件时跳过。

[引脚校验](src/pcb_grunt/stage1_pinmux.py) · [叠层预设](presets/stackups) · [通用扇出](src/pcb_grunt/stage3_bga_ddr.py) · [出口顺序与交叉](src/pcb_grunt/escape_order.py) · [连通性回读](src/pcb_grunt/escape_audit.py) · [时延审计](src/pcb_grunt/stage4_timing.py)
