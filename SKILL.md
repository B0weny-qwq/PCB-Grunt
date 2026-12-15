---
name: pcb-grunt
description: 根据硬件接口需求查 Pinmux、校验引脚复用和电压域、输出 CSV 球号表，或用本地脚本制作 BGA 扇出草图。适用于 RK3576 CleanBGA 短扇出、PCB5 出口顺序对比、嘉立创 EDA 工程回读和 KiCad 六层审图。不做整板自动布线或制造签核。
---

# PCB Grunt

用户描述接口、方向和约束，Agent 整理草案，脚本查表、求解和回读。以用户的工程和本次任务为边界，默认离线，不改源板、参考板、锁脚或原规则。

## 入口

以下 `$run` 是本 Skill 目录内 `scripts/pcb_workflow.py` 的绝对路径。用 `python -B $run --help` 确认入口。若存在 `local-project.txt`，其中是绑定的源码根目录；否则根目录就是 Skill 目录。入口自动选择该目录的 `.venv`。独立包需 Python 3.11+ 及 `requirements.txt` 所列依赖。脚本的显式相对路径从调用者的工作目录解析。输出指定未占用的新目录，失败后不要重用残缺目录。

按需求选一条路径，不必每次重跑所有阶段：

### 查脚、分配和导出

1. 先确定芯片版本、接口实例与数量、对端方位、IO 电压、保留脚和禁止调序的网络。已有信息不重复问。只要求查询时不要生成工程。
2. `python -B $run cli pinmux query ETH0 --edge NORTH --mux M0`。默认库为 RK3576 V1.5。其他型号必须提供匹配的 `--pinout`，不可借用 RK3576 的球位。原厂 RK3576 Excel 先经 `cli pinmux import-rk3576` 转换到新文件。
3. 按查得的可选功能构造候选分配。CSV 表头为 `ball,net,function,tier,voltage,group,notes`，前三列必需；也接受 JSON 数组或含 `assignments` 的对象。`tier` 取 `PDN/DDR_CLONE/HS_DIFF/HS_SE/LS/UNUSED`，电源和地的 `group` 分别为 `POWER/GND`。电压采用表内原值，如 `1.8V`。不能按相同电压合网。
4. `python -B $run pins --assignment draft.csv --out run-pins`。可选 `--pinout pins.json --chip 型号`，平面 CSV/XLSX 引脚表须给 `--chip`。非零退出时先看 `violations` 或错误，不能当作锁脚成功。报告中的 `unspecified_voltage` 是已知电压域但未填电压的球，`missing_power_domain` 是引脚库缺少电压域的信号球，两者均不能当作已通过电压检查。未分配不等于已确认可释放。改动原锁脚前需工程师确认。
5. 交付 `pinmux.json`、`pinmap.csv`（球号到网络、接口及封装方位，不是完整原理图网表）。JSON 引脚库有完整坐标和直径时另出 `balls.json`。`edge` 表示球所在区域，不是对端位置；不要凭空给出器件坐标。

### 工艺配置与新封装草图

在目标项目目录执行 `python -B $run cli fab ui`，或双击仓库下 `PCB-Grunt.cmd`。GUI 选默认、极限、小孔或自定义，试算不改设置。「应用到求解器」后同一目录的通用求解和 `cli fab emit-rules` 自动读取 `output/fab-profiles/`，不要再传固定 `--stackup` 覆盖用户选择。盘中孔独立授权；`pofv_free` 不是许可。极限档保留 0.30 mm 钻孔，不承诺免加价。GUI 方案不含阻抗、时延签核数据，不改变专用板重建。

在核实坐标方向、球径与实际焊盘差异、叠层和盘中孔许可后，使用 `python -B $run cli bga solve --spec run-pins/balls.json --out-dir run-sketch`。只生成 `fanout_result.json` 和 `l1_fanout.png`。未应用方案时为旧 `jlc_6l_3313a` 预设、禁止盘中孔。检查 `metrics.solver_status` 和 `no_site_balls`，仅 `OPTIMAL/FEASIBLE` 是有解。无解先报告，不能擅自启用盘中孔或小孔。它不是下面的 RK3576 专用路径，也不会自动完成高速总线、包地和整板连接。

### RK3576 CleanBGA 样板

- 查看或汇报：`python -B $run review`。只读回查当前 CleanBGA 及同名 `.json` 和 `.rules.json`，不重算扇出。其他重建副本加 `--board 路径.epro2`。看图优先用 `work/rk3576/promo/kicad_clean_bga/RK3576_layers.html`。
- 要核对顺序时追加 `--reference PCB5参考工程.epro2`，只接受已核对的 RK3576 public copy。无参考时 `inversions: null` 意味着未测；`[]` 只指可比网络未发现逆序。`projected_crossings` 统计所有已引出的信号在不同层的中心线投影相交，不等于同层短路。嘉立创层 ID `1/2` 对应物理 `L1/L6`。
- 明确要求重建：`python -B $run rebuild --out run-clean --kicad`。从固定 Direct R3 保留信号铜线，重算电源和地，重封嘉立创副本并比对行记录、球号和差分对。`--kicad` 额外生成回读过的审图板和六层对比页。输出以 `summary.json` 为准。这个命令不消费新分配草案，也不从任意板重新规划所有信号。
- 两个命令默认在绑定工程下找 `work/rk3576`，可用 `--workspace` 指定包含 `work` 的工程根目录。独立包不含私有样板。依赖原始 Stage 3 板、Direct R3 和规则、`jlc_escape/otg1_no_gnd_tracks/pinmux_otg1_trial.json`，不是旧的 568 球锁脚表。重建另需本地匹配的 `jlc_escape/check_import.cjs`、Node 和嘉立创专业版离线打包环境。`--kicad` 还需要 KiCad CLI 和 Direct R3 同名 `.json`。缺少或版本不符就报告，不替换数据、绕过校验或把普通 ZIP 当工程交付。

## 工程判断

- 先安排出口方向和顺序，再看换层、孔位、绕行。短扇出只留接续空间。CSI、UFS、USB、HDMI、DDR CLK/DQS 按真实 P/N 对处理；RGMII 和 DQ 是单端。分开 MAC0/1 和 TX/RX，DQ 跟随 DQS 字节组。不要自行交换 P/N、lane、DQ 或 CA。
- 电源就近短引，普通孔优先向对应象限外侧。地球能连则短接、优先复用孔，按实际铜接触和到孔路径判断连通。盘中孔仅按该板授权，同网且孔心在对应盘内。信号优先直出，别给每个焊盘都打孔。区分孔径、孔盘外径和单边焊环；结果用 mil，几何库字段 `_mm` 用毫米。
- 保留差分线宽告警、未接电源和地球、短段长度差以及未扇出的信号。RK3576 样板的 `1T1/1T2/1T3、2E6/2E7、1N21/1N23` 与参考有差异，应由工程师核对。`ok` 仅表示本步骤完成，不是原生 DRC、阻抗、双端时序或量产通过。
- 叠层规则、参考 DDR 片段、KiCad DRC、封装延时注入与时序检查分别查 `cli fab --help`、`cli bga --help` 和 `cli timing --help`。只在用户要求时联网查 BOM。没有实际叠层、延时表和对端走线时不要给出签核结论。
