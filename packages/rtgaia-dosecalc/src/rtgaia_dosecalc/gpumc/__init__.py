"""自己寫的 GPU Monte Carlo（光子＋電子／正子耦合輸運）—— 跟 OpenTOPAS（參考引擎）逐項比對後取代日常計算。

## 組成

* `tables.py`：物理資料表。用 OpenTOPAS 映像裡的 Geant4（同一版、同一套資料與物理列表）替 Schneider 25 段材質算
  截面與阻擋本領，快取在資料目錄。
* `transport.cu`：CUDA kernel（CuPy 的 NVRTC 編譯，不需要系統的 nvcc）。
* `transport.py`：把體素病人、表、射源交給 kernel；回每個體素的沉積能量與批次不確定度。
* `engine.py`：劑量計算引擎 `gpu`（跟 OpenTOPAS 引擎同一個射源模型與病人模型）。

## 物理（class II 濃縮歷史，跟 DPM／gDPM 同一類做法）

* 光子：Woodcock 追蹤；光電（能量全給電子、方向沿光子、不做螢光）、康普頓（Klein–Nishina，不含束縛效應）、
  成對（動能由電子與正子均分的近似）。**不做雷利散射**（MV 光子的劑量影響很小）。
* 電子／正子：受限阻擋本領的連續損失，加 Bohr 漲落（Gamma 分佈）；δ 射線（> 0.1 MeV）與制動輻射光子（> 0.05 MeV）
  是離散事件。制動輻射的光子能量從 Geant4（Seltzer–Berger）在 12 個門檻的累積截面反函數抽樣 —— 每單位長度的總
  能量損失跟 Geant4 的總阻擋本領差 ≤ 0.3%（以前照 1/k 抽，20 MeV 多 6%）。彈性散射用混合式（PENELOPE 的做法）：
  大角度碰撞（平均自由程 max(λ_el, 0.05 λ1)）逐次模擬，屏蔽 Rutherford（Molière 屏蔽）× Mott 修正
  （McKinley–Feshbach）；小角度的在 random hinge 一次偏轉，偏轉用第一、第二輸運動量都對的人工分佈（以前是只對齊
  第一動量、不截斷的 Wentzel → 尾巴太胖、核心太窄）。總 λ1 對齊 Geant4 表（opt4 的 Goudsmit–Saunderson）。
  每一步最多損失 5% 動能、最長半個體素、停在體素邊界；步長上限從 1 mm 降到 0.125 mm，中心軸劑量變化 ≤ 0.1%。
  正子停下才互毀。
* 截止：光子 10 keV、電子 50 keV 以下就地沉積。
* 均勻靜磁場（MR-Linac，研究用；`transport.simulate*(field_t=…)`、`magnetic`）：帶電粒子的每一段直線換成繞 B 的
  螺旋（中點動量的曲率、真空裡精確的弦），每一步繞 B 最多轉 0.1 rad；多重散射的轉折照舊。磁場的路徑另外把一步的
  連續損失與截止後剩下的能量記在起點體素、終點離開起點體素時不做離散事件 —— 沒有這些，低密度與高密度交界的
  Fano 測試（密度差 1000 倍）多 5 %（沒有場的 kernel 照舊，結果跟加磁場之前逐位元相同）。驗證見
  `benchmarks/mr_linac.py`、`test_gpumc_magnetic.py`。

## 跟 OpenTOPAS 的比對（`test_gpumc.py`；2026-10-13）

* 計畫：合成 6X 計畫三個射束的高劑量區 GPU／TOPAS 1.014–1.017、50% 範圍 Dice 0.95；科部 Halcyon 計畫（30 億歷史、
  30 秒）對 TPS γ 3%/3 mm 98.9%、3%/2 mm 97.3%；PROTEAS SRS（20 億、58 秒）99.9%／99.7%。

* 光子 2 MeV 平行光束、均勻水（0.5 mm 分格）：7 mm 以下各深度差 ≤ 0.4%，0.25 mm 深 +7%；總沉積能量差 0.02%；
  表面 KERMA 跟 Klein–Nishina 理論值差 ≤ 1.3%。
* 6 MV 能譜、水中肺板／骨板：建成區之後多數點 ±1%（2026-10-13；多重散射與制動輻射修正前肺裡高 1–3%）。
* **ICCR 2000 板狀題**（對 EGS4／PRESTA 絕對劑量，`benchmarks/iccr2000.py`；2026-10-16）：每一層每一點都在
  1% Dmax ＋ 3σ 內。18 MV 光子 水／鋁／肺／水 平均 −0.07／−0.23／−0.07／+0.05%、最大 0.8／0.9／1.5／0.5%；
  20 MeV 電子 平均 +0.95／−0.32／+0.23／−0.02%、最大 1.0／0.6／1.1／0.2%（OpenTOPAS 在肺裡 +2.5%）。修正前
  （引擎第 3 版）鋁 −1.4%、肺 +1.7–3%、電子前 2 cm +2.5%：除了軟散射與制動輻射，`rotate` 在離 z 軸 0.26° 以內會把
  方向的橫向分量丟掉 —— 點射源的發散、沿 z 前進的電子累積的小偏轉都被歸零（臨床的水箱與機架 0° 的射束沿 y，
  影響小；沿 z 的是床轉 90° 的非共面射束與基準題）。
* 電子：2 MeV 筆形束（均勻水）R50 差 0.0–0.1 mm；1 MeV 45° 斜入射 R50 相同；均勻密度 0.5、2.0 都吻合。
* 電子的多重散射（引擎第 8 版）：扣掉已經逐次模擬的 Møller／Bhabha（Kawrakow 1996 的散射強度修正）、Z ≤ 40 的元素加
  自旋（Mott）修正（McKinley–Feshbach 對整個屏蔽 Rutherford 分布積分；之前只對大角度硬碰撞做 Mott 拒絕、總量沒變）；
  水用 Geant4 的 G4_WATER（I ＝ 78 eV，ICRU 90；照元素建只有約 69 eV、阻擋本領高約 1 %）。寬射束單能電子在水中
  6／12／20 MeV 的 R50 對 Geant4 opt4 ≤ 0.15 %（之前 −3.1／−2.6／−2.0 %），薄層後的〈1 − cos θ〉≤ 0.6 %；EGSnrc
  （本機外部比對）跟 Geant4 差 ≤ 0.7 %。`scripts/validate-electrons.py` 重跑這些比較。
* **已知限制**：電子從真空射入時，第一毫米的沉積比 TOPAS 多約 5%（TOPAS opt0 與 opt4 之間也差 2–4%；寬射束 6–20 MeV
  時 GPU 反而比 opt4 低約 1.5 %）；
  均勻水的光子建成區從 3 mm 起差 ≤ 1.5%（之前看到的「建成區低 3–4%」是比對假體表面那層部分體積的密度造成的）。
* 機頭：準直器只算鎢的衰減，沒有準直器散射與電子污染 → 跟 OpenTOPAS 的機頭模擬比，MU 校正差約 2%
  （GPU 的劑量約高 1.5%）。
* 速度：2.5 mm 網格每秒 6–10 千萬個歷史（一張高階 GPU）；OpenTOPAS 在多核 CPU 約每秒 20–30 萬。

## 數值

輸運用 FP32；計分用 64 位元整數（定點），加總跟執行順序無關 → 同一個種子結果逐位元相同。
不確定度用批次法（預設 10 批）。

需要 CuPy（`uv sync --all-packages --extra gpu`）與 NVIDIA GPU；沒有就 `status()` 說明原因。
"""

from __future__ import annotations

from typing import Any


def status() -> dict[str, Any]:
    """GPU 引擎能不能用：CuPy 裝了沒、有沒有 GPU。"""
    try:
        import cupy as cp
    except ImportError:
        return {"ready": False, "reason": "沒有安裝 CuPy（uv sync --all-packages --extra gpu）"}
    try:
        n = cp.cuda.runtime.getDeviceCount()
        if n < 1:
            return {"ready": False, "reason": "沒有 NVIDIA GPU"}
        props = cp.cuda.runtime.getDeviceProperties(0)
        name = props["name"].decode() if isinstance(props["name"], bytes) else str(props["name"])
        return {"ready": True, "reason": "", "device": name, "compute_capability": f"{props['major']}.{props['minor']}"}
    except Exception as exc:  # noqa: BLE001 - 驅動、函式庫不符等都只是「不能用」的原因
        return {"ready": False, "reason": f"GPU 不能用：{exc}"}
