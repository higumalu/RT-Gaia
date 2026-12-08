// GPU 質子與輕離子（p、d、t、³He、α）輸運：class II 濃縮歷史，體素幾何。
//
// 編譯時接在 gpumc/transport.cu 後面（同一個 NVRTC 模組）：δ 電子、核反應的 γ 與電子交給那裡的 photon()／charged()，
// 亂數、體素、旋轉等工具也共用。物理資料都來自 Geant4（`proton/tables.py`）。
//
// 每一步：
//   步長 ＝ min(到下一個離散事件、到體素邊界、能量損失 ≤ frac_e·E、smax、剩餘射程)
//   連續損失 ＝ E − E(R(E) − s·f)（射程表；f ＝ 體素密度 ÷ 參考密度），加 Bohr 漲落（門檻以下的碰撞）
//   多重散射 ＝ random hinge：走 τ、軟碰撞的累積偏轉（前兩個輸運動量對的分佈）、走完 —— 連續損失記在轉折點
//   離散事件：δ 電子（> 門檻）、多重散射的硬碰撞（WentzelVI 單次散射分佈的尾巴）、核彈性、非彈性（事件庫）
// 計分（64 位元整數，順序無關）：依粒子分的沉積、質子 LETd 的分子與分母、dose-to-water 換算後的沉積；
// 能量去向（double 原子加總）；一次粒子從後表面出去的能譜、角度、位置。

#define NPART 5
#define PQ_S 0
#define PQ_SEL 1
#define PQ_XD 2
#define PQ_TMAX 3
#define PQ_R 4
#define PQ_BOHR 5
#define PQ_RATIO 6
#define PQ_LETTAIL 7  // (1／E)∫₀^E S_el dE'：停下來時剩下的能量就地沉積，它的劑量平均 LET
#define NPQ 8
#define TWOPI_MC2_RE2 2.5496e-23f  // 2π r_e² m_e c²（MeV·mm²）
#define HSTACK 24
#define MP 938.272088f
// 能量去向的欄位（同 physval.model.BUDGET_FIELDS 的順序）
#define B_INCIDENT 0
#define B_DEPOSIT 1
#define B_OUT_PROTON 2
#define B_OUT_NEUTRON 3
#define B_OUT_GAMMA 4
#define B_OUT_ION 6
#define B_OUT_OTHER 7
#define B_Q_HADRONIC 8
#define B_Q_OTHER 9
#define B_EM_GIVEN 12  // 交給電子／光子輸運的能量（主機端減掉它們的沉積 ＝ 逸出的 γ／電子）
#define NB 13
// 沉積的分類（同 physval.model.CATEGORIES）
#define C_PRIMARY 0
#define C_PROTON 1
#define C_ION 2
#define C_EM 3
#define C_OTHER 4

struct PTab {
  const float *t;      // [NPQ][NPART][nmat][ne]
  const float *msc;    // [6][nmat][ne]：1/λ1 軟、1/λ2 軟、硬碰撞截面、z_c、1/λ1 全部、1/λ2 全部
  const float *hq;     // [nmat][ne][nqh][8] 硬碰撞的抽樣參數：累積權重、A、ff（電子 −1）、factB、factD、Z、z_c、z_max
  const float *had;    // [2][nmat][ne]：非彈性、彈性（1/mm）
  const float *elcdf;  // [2][nmat][ne][kmax]：選元素的累積機率
  const int *elidx;    // [nmat][kmax]：事件庫的元素序號
  const float *rho_ref;
  const float *tcut;   // [nmat] δ 電子門檻（MeV；同參考引擎的 range cut 換算）
  const float *nel;    // [nmat] 電子密度（1/mm³，參考密度）
  const float *mass;   // [NPART]
  const float *charge; // [NPART]
  int nmat, ne, nqh, kmax;
  float lne0, dlne;
};

struct Bank {
  const int *block;  // [nel][2][nev][2]
  const float *local;
  const int *nsec;
  const int *start;
  const float *sec;  // [n][6]：代碼、動能、1 − cosθ、φ、A、Z
  int nel, nev;
  float lne0, dlne;
};

struct Knobs {
  // 變異測試用（故意把物理改錯，驗證要抓得到）；正常都是 1
  float sp, msc, straggle, inel, el;
  int nuclear;  // 0 只有電磁、1 ＋核彈性、2 ＋非彈性
  int g4fluct;  // 1：漲落改用 Geant4 opt4 的高斯區公式（說明差異用，見 hadron()）
};

struct Score {
  unsigned long long *cat;  // [5][nvox]
  unsigned long long *letn, *letd, *dw;
  double *budget;  // 執行緒自己的（local memory），kernel 結束前才加到全域
  unsigned int *exit_e, *exit_t, *exit_x;
  int ne_bins, nt_bins, nx_bins;
  float e_max, t_max, x_max, z_back;
  float escale, lscale;
  int nvox;
  int let_water;  // ≥ 0：LET 照這個材質（水）在單位密度的阻擋本領算（EPTN 的定義）；−1：體素的介質
};

struct H {
  float x, y, z, u, v, w, e;
  int part, gen;  // gen 0 ＝ 一次粒子
};

__device__ __forceinline__ float pt_lerp(const PTab &tb, int q, int part, int m, float ep) {
  float f = (logf(ep) - tb.lne0) / tb.dlne;
  f = fminf(fmaxf(f, 0.0f), (float)(tb.ne - 1) - 1e-3f);
  int i = (int)f;
  float a = f - (float)i;
  const float *row = tb.t + (((size_t)q * NPART + part) * tb.nmat + m) * tb.ne;
  return row[i] + a * (row[i + 1] - row[i]);
}

__device__ __forceinline__ float row_lerp(const float *row, const PTab &tb, float ep) {
  float f = (logf(ep) - tb.lne0) / tb.dlne;
  f = fminf(fmaxf(f, 0.0f), (float)(tb.ne - 1) - 1e-3f);
  int i = (int)f;
  float a = f - (float)i;
  return row[i] + a * (row[i + 1] - row[i]);
}

// 射程表用 log–log 內插（R 近似 E^1.77 的冪次律）：ln R 對 ln E 線性。若用「R 對 ln E 線性」，格子裡等效的
// dE/dx 會隨 E 變大、到格點跳回來 → 劑量深度曲線有週期 ＝ 一格能量（150 MeV 約 6 mm）、±1% 的鋸齒
__device__ __forceinline__ float range_lookup(const PTab &tb, int part, int m, float ep) {
  float f = (logf(ep) - tb.lne0) / tb.dlne;
  f = fminf(fmaxf(f, 0.0f), (float)(tb.ne - 1) - 1e-3f);
  int i = (int)f;
  float a = f - (float)i;
  const float *row = tb.t + (((size_t)PQ_R * NPART + part) * tb.nmat + m) * tb.ne;
  return expf(logf(row[i]) + a * (logf(row[i + 1]) - logf(row[i])));
}

// 射程 → 質子等效動能（射程表單調遞增；表的值是參考密度下的 mm；同上 log–log）
__device__ float energy_from_range(const PTab &tb, int part, int m, float rr) {
  const float *row = tb.t + (((size_t)PQ_R * NPART + part) * tb.nmat + m) * tb.ne;
  if (rr <= row[0]) return expf(tb.lne0) * rr / fmaxf(row[0], 1e-30f);
  int lo = 0, hi = tb.ne - 1;
  if (rr >= row[hi]) return expf(tb.lne0 + tb.dlne * (float)hi);
  while (hi - lo > 1) {
    int mid = (lo + hi) >> 1;
    if (row[mid] <= rr) lo = mid; else hi = mid;
  }
  float a = (logf(rr) - logf(row[lo])) / fmaxf(logf(row[hi]) - logf(row[lo]), 1e-30f);
  return expf(tb.lne0 + tb.dlne * ((float)lo + a));
}

// 小角度旋轉：直接給 x ＝ 1 − cos θ（質子每步 x ≈ 1e-6，FP32 的 cos θ 會失準，sin θ 要從 x 算）
__device__ void rotate_x(float &u, float &v, float &w, float x, float phi) {
  x = fminf(fmaxf(x, 0.0f), 2.0f);
  float cost = 1.0f - x, sint = sqrtf(x * (2.0f - x));
  float cp = cosf(phi), sp = sinf(phi);
  float tmp = sqrtf(u * u + v * v);
  if (tmp < 1e-12f) {
    float sgn = w > 0 ? 1.0f : -1.0f;
    u = sint * cp;
    v = sint * sp;
    w = sgn * cost;
    return;
  }
  float nu = u * cost + sint * (u * w * cp - v * sp) / tmp;
  float nv = v * cost + sint * (v * w * cp + u * sp) / tmp;
  float nw = w * cost - sint * cp * tmp;
  float n = rsqrtf(nu * nu + nv * nv + nw * nw);
  u = nu * n;
  v = nv * n;
  w = nw * n;
}

__device__ __forceinline__ void score(unsigned long long *a, int vox, float e, float scale) {
  if (vox >= 0 && e > 0.0f) atomicAdd(a + vox, (unsigned long long)llrintf(e * scale));
}

__device__ __forceinline__ int category(const H &p) {
  if (p.gen == 0) return C_PRIMARY;
  return p.part == 0 ? C_PROTON : C_ION;
}

// 離開網格：記去向；一次粒子從後表面出去的記相空間
__device__ void leave(const H &p, const Score &sc) {
  sc.budget[(p.part == 0 ? B_OUT_PROTON : B_OUT_ION)] += (double)p.e;
  if (p.gen == 0 && p.z >= sc.z_back - 1e-3f && sc.ne_bins > 0) {
    int ie = (int)(p.e / sc.e_max * sc.ne_bins);
    if (ie >= 0 && ie < sc.ne_bins) atomicAdd(sc.exit_e + ie, 1u);
    float th = atan2f(p.u, p.w);
    int it = (int)((th + sc.t_max) / (2.0f * sc.t_max) * sc.nt_bins);
    if (it >= 0 && it < sc.nt_bins) atomicAdd(sc.exit_t + it, 1u);
    int ix = (int)((p.x + sc.x_max) / (2.0f * sc.x_max) * sc.nx_bins);
    if (ix >= 0 && ix < sc.nx_bins) atomicAdd(sc.exit_x + ix, 1u);
  }
}

// 交給電子／光子輸運，跑完它（它們的沉積記在電子類）
__device__ void em_run(P q, P *stack, int &n, Rng &r, const Geo &g, const Tab &et, const unsigned char *mat_em,
                       const float *rho, const Score &sc, float pcut, float ecut, float tcut, float kcut, float smax_geo,
                       unsigned int *lost) {
  unsigned long long *edep = sc.cat + (size_t)C_EM * sc.nvox;
  // 正子停下來互毀時兩個光子的能量來自靜止質量：交出去的帳含 2m_e，差額記在「其他質量變化」
  sc.budget[B_EM_GIVEN] += (double)(q.e + (q.type == T_POSITRON ? 2.0f * ME : 0.0f));
  if (q.type == T_POSITRON) sc.budget[B_Q_OTHER] -= (double)(2.0f * ME);
  stack[n++] = q;
  while (n > 0) {
    P a = stack[--n];
    if (a.type == T_PHOTON)
      photon(a, stack, n, r, g, et, mat_em, rho, edep, sc.escale, pcut, lost);
    else
      charged(a, stack, n, r, g, et, mat_em, rho, edep, sc.escale, ecut, tcut, kcut, smax_geo, 0.05f, lost);
  }
}

// 核反應：從事件庫抽一個事件，產物交給各自的輸運
__device__ bool nuclear(H &p, int kind, int m, H *hs, int &nh, P *stack, int &n, Rng &r, const Geo &g, const PTab &tb,
                        const Bank &bk, const Tab &et, const unsigned char *mat_em, const float *rho, const Score &sc,
                        float pcut, float ecut, float tcut, float kcut, float smax_geo, unsigned int *lost) {
  // 選元素（截面 × 原子數的累積機率，最近的能量格）
  float f = (logf(p.e) - tb.lne0) / tb.dlne;
  int ie = min(max((int)(f + 0.5f), 0), tb.ne - 1);
  const float *cdf = tb.elcdf + (((size_t)kind * tb.nmat + m) * tb.ne + ie) * tb.kmax;
  float xi = rnd(r);
  int k = 0;
  while (k < tb.kmax - 1 && cdf[k] < xi) k++;
  int iz = tb.elidx[m * tb.kmax + k];
  if (iz < 0) return true;
  // 事件庫的能量格：對數內插的兩點之間隨機選一個，產物能量依比例縮放
  float fe = (logf(p.e) - bk.lne0) / bk.dlne;
  fe = fminf(fmaxf(fe, 0.0f), (float)(bk.nev - 1));
  int je = (int)fe;
  if (je < bk.nev - 1 && rnd(r) < fe - (float)je) je++;
  const int *blk = bk.block + (((size_t)iz * 2 + kind) * bk.nev + je) * 2;
  int first = blk[0], count = blk[1];
  if (count <= 0) return true;
  int ev = first + min((int)(rnd(r) * (float)count), count - 1);
  float egrid = expf(bk.lne0 + bk.dlne * (float)je);
  float scale = p.e / egrid;
  float e_in = p.e;
  float out = bk.local[ev] * scale;
  int vx = voxel(g, p.x, p.y, p.z);
  score(sc.cat + (size_t)category(p) * sc.nvox, vx, out, sc.escale);  // 參考引擎也記在入射粒子那一步
  score(sc.dw, vx, out * pt_lerp(tb, PQ_RATIO, p.part, m, p.e * MP / tb.mass[p.part]), sc.escale);
  bool alive = false;
  const float *s0 = bk.sec + (size_t)bk.start[ev] * 6;
  const float phi0 = 6.28318531f * rnd(r);  // 整個事件轉同一個角：產物之間的方位關聯不變
  // 所有產物都以「入射方向」為基準（彈性時入射粒子本身也在產物裡，迴圈中途會改掉 p 的方向 —— 不能拿它當基準）
  const float u0 = p.u, v0 = p.v, w0 = p.w;
  for (int i = 0; i < bk.nsec[ev]; i++) {
    const float *s = s0 + 6 * i;
    int code = (int)s[0];
    float ke = s[1] * scale;
    out += ke;
    float u = u0, v = v0, w = w0;
    rotate_x(u, v, w, s[2], phi0 + s[3]);
    if (code == 11) {  // 入射粒子本身（彈性）
      p.e = ke;
      p.u = u; p.v = v; p.w = w;
      alive = true;
    } else if (code == 0 || code == 1 || code == 2) {
      P q = {p.x, p.y, p.z, u, v, w, ke, code == 0 ? T_PHOTON : (code == 1 ? T_ELECTRON : T_POSITRON)};
      em_run(q, stack, n, r, g, et, mat_em, rho, sc, pcut, ecut, tcut, kcut, smax_geo, lost);
    } else if (code == 3) {  // 中子：不輸運，記帶走的能量
      sc.budget[B_OUT_NEUTRON] += (double)ke;
    } else if (code >= 4 && code <= 8) {
      int part = code - 4;
      if (nh < HSTACK) {
        H q = {p.x, p.y, p.z, u, v, w, ke, part, 1};
        hs[nh++] = q;
      } else {
        score(sc.cat + (size_t)(part == 0 ? C_PROTON : C_ION) * sc.nvox, vx, ke, sc.escale);
        score(sc.dw, vx, ke * pt_lerp(tb, PQ_RATIO, part, m, ke * MP / tb.mass[part]), sc.escale);
        atomicAdd(lost, 1u);
      }
    } else {  // 重核反衝（9）與其他（10）：就地沉積；dose-to-water 用同速度質子的比（反衝核很慢：取 1 MeV 質子）
      score(sc.cat + (size_t)(code == 9 ? C_ION : C_OTHER) * sc.nvox, vx, ke, sc.escale);
      score(sc.dw, vx, ke * pt_lerp(tb, PQ_RATIO, 0, m, 1.0f), sc.escale);
    }
  }
  // 質量變化（Q）＝ 入射 − 產物動能 − 就地沉積；彈性時入射粒子本身算在產物裡
  sc.budget[B_Q_HADRONIC] += (double)(e_in - out);
  return alive;
}

__device__ void hadron(H p, H *hs, int &nh, P *stack, int &n, Rng &r, const Geo &g, const PTab &tb, const Bank &bk,
                       const Knobs &kn, const unsigned char *mat, const unsigned char *mat_em, const float *rho,
                       const Tab &et, const Score &sc, float frac_e, float smax, float tcut, float pcut, float ecut,
                       float kcut, float smax_geo, unsigned int *lost) {
  const float mass = tb.mass[p.part], z = tb.charge[p.part];
  const float to_p = MP / mass;            // 動能 → 質子等效動能
  const float ecut_h = 1.0f / to_p;        // 1 MeV 質子等效以下就地沉積（水中射程 < 0.03 mm）
  // 多重散射對離子：同速度時 1/λ ∝ z²／(pβ)² → 質子表 × z² (m_p/m)²
  const float msc_ion = z * z * to_p * to_p;
  int vx = voxel(g, p.x, p.y, p.z);
  const int cat = category(p);
  for (int guard = 0; guard < 1000000 && vx >= 0; guard++) {
    if (p.e <= ecut_h) break;
    const int m = mat[vx];
    const float f = rho[vx] / tb.rho_ref[m];
    float ep = p.e * to_p;
    const float S = pt_lerp(tb, PQ_S, p.part, m, ep) * f * kn.sp;
    const float rr = range_lookup(tb, p.part, m, ep) / (f * kn.sp);  // 剩餘射程（這個體素的密度）
    float tmax = pt_lerp(tb, PQ_TMAX, p.part, m, ep);
    const float tc_m = tb.tcut[m];
    float sd = tmax > tc_m ? pt_lerp(tb, PQ_XD, p.part, m, ep) * f : 0.0f;
    float sh = 0.0f, sin_ = 0.0f, sel = 0.0f;
    const size_t mi = (size_t)m * tb.ne;
    if (p.part == 0) {
      sh = row_lerp(tb.msc + 2 * (size_t)tb.nmat * tb.ne + mi, tb, ep) * f * kn.msc;
      if (kn.nuclear >= 2) sin_ = row_lerp(tb.had + mi, tb, ep) * f * kn.inel;
      if (kn.nuclear >= 1) sel = row_lerp(tb.had + (size_t)tb.nmat * tb.ne + mi, tb, ep) * f * kn.el;
    }
    float tot = sd + sh + sin_ + sel;
    float s_int = tot > 0.0f ? -logf(rnd(r)) / tot : 1e30f;
    float s = fminf(fminf(s_int, smax), frac_e * p.e / fmaxf(S, 1e-20f));
    float s_bnd = to_boundary(g, p.x, p.y, p.z, p.u, p.v, p.w) + 1e-4f;
    if (s_bnd < s) s = s_bnd;
    bool stop = false;
    if (s >= rr) {
      s = rr;
      stop = true;
    }
    const bool hit = s == s_int && !stop;
    // 連續損失：射程差；漲落：Bohr（門檻以下的碰撞），平均與變異數對齊的 Gamma（不會是負的）
    float e1 = stop ? 0.0f : energy_from_range(tb, p.part, m, (rr - s) * f * kn.sp) / to_p;
    float de = p.e - e1;
    float emid = 0.5f * (p.e + e1);
    if (!stop && de > 0.0f) {
      float var = pt_lerp(tb, PQ_BOHR, p.part, m, emid * to_p) * f * s * kn.straggle * kn.straggle;
      if (kn.g4fluct) {
        // Geant4 G4UniversalFluctuation 的高斯區（tc < Tmax ≤ 2tc）：(Tmax／β² − tc／2)·2π r_e² m_e c² n_e z² L —— 第一項
        // 是不受限的寬度，而門檻以上的 δ 又明確產生（受限 Bohr 是 tc／β² − tc²／2Tmax）。只用來證明跟參考引擎的差異
        float tmx = pt_lerp(tb, PQ_TMAX, p.part, m, emid * to_p);
        float tcm = fminf(tc_m, tmx);
        if (tmx <= 2.0f * tcm) {
          float g = 1.0f + emid / mass, b2 = 1.0f - 1.0f / (g * g);
          var = (tmx / b2 - 0.5f * tcm) * TWOPI_MC2_RE2 * tb.nel[m] * f * z * z * s;
        }
      }
      if (var > 0.0f) {
        float k = de * de / var;
        de = k > 400.0f ? fmaxf(0.0f, de + sqrtf(var) * gauss(r)) : gamma_k(r, k) * (var / de);
      }
      de = fminf(de, p.e);
    }
    // random hinge
    float tau = s * rnd(r);
    p.x += p.u * tau;
    p.y += p.v * tau;
    p.z += p.w * tau;
    int vh = voxel(g, p.x, p.y, p.z);
    if (vh < 0) {
      leave(p, sc);
      return;
    }
    score(sc.cat + (size_t)cat * sc.nvox, vh, de, sc.escale);
    {
      float ratio = pt_lerp(tb, PQ_RATIO, p.part, m, emid * to_p);
      score(sc.dw, vh, de * ratio, sc.escale);
      if (p.part == 0) {
        // LET：這一步減速經過的電子阻擋本領平均 ∫S dE ／ ΔE（跟步長無關；參考引擎同定義）。F(E) ＝ E·LETTAIL(E)
        const int ml = sc.let_water >= 0 ? sc.let_water : m;
        const float fl = sc.let_water >= 0 ? 1.0f / tb.rho_ref[ml] : f;
        float e2 = p.e - de, s_bar;
        if (de > 1e-3f * p.e)
          s_bar = (p.e * pt_lerp(tb, PQ_LETTAIL, 0, ml, p.e) - e2 * pt_lerp(tb, PQ_LETTAIL, 0, ml, fmaxf(e2, 1e-6f))) / de;
        else
          s_bar = pt_lerp(tb, PQ_SEL, 0, ml, emid);
        float sel_mm = s_bar * fl;  // MeV/mm ＝ keV/µm
        score(sc.letn, vh, de * sel_mm, sc.lscale);
        score(sc.letd, vh, de, sc.escale);
      }
    }
    if (kn.msc > 0.0f) {
      // 軟碰撞的累積偏轉：〈x〉＝ m1、〈x²〉＝ m2（x ＝ 1 − cos θ；同電子的人工分佈）
      // 軟碰撞的動量用這一步的平均能量（1/λ ∝ 1/E²：用步首會少算）。離子沒有逐次的硬碰撞 → 用全部角度的動量
      const float epm = emid * to_p;
      const size_t r1 = p.part == 0 ? 0 : 4, r2 = p.part == 0 ? 1 : 5;
      float il1 = row_lerp(tb.msc + r1 * tb.nmat * tb.ne + mi, tb, epm) * f * kn.msc * (p.part == 0 ? 1.0f : msc_ion);
      float il2 = row_lerp(tb.msc + r2 * tb.nmat * tb.ne + mi, tb, epm) * f * kn.msc * (p.part == 0 ? 1.0f : msc_ion);
      float m1 = -expm1f(-s * il1);
      float m2 = 2.0f * m1 + (2.0f / 3.0f) * expm1f(-s * il2);
      m2 = fmaxf(m2, 1.3334f * m1 * m1);
      float c = 1.5f * m2 / fmaxf(m1, 1e-30f), q = 2.0f * m1 / fmaxf(c, 1e-30f);
      if (c > 2.0f) {
        c = 2.0f;
        q = m1;
      }
      if (rnd(r) < q) rotate_x(p.u, p.v, p.w, c * rnd(r), 6.28318531f * rnd(r));
    }
    p.x += p.u * (s - tau);
    p.y += p.v * (s - tau);
    p.z += p.w * (s - tau);
    p.e -= de;
    if (stop || p.e <= ecut_h) break;
    vx = voxel(g, p.x, p.y, p.z);
    if (vx < 0) {
      leave(p, sc);
      return;
    }
    if (!hit) continue;
    // 離散事件：依此刻的截面比
    float pick = rnd(r) * tot;
    if (pick < sd) {
      // δ 電子（Geant4 G4BetheBlochModel 的抽樣：1/T² × (1 − β² T／Tmax ＋ T²／2E²)）
      ep = p.e * to_p;
      tmax = pt_lerp(tb, PQ_TMAX, p.part, m, ep);
      if (tmax <= tc_m) continue;
      float etot = p.e + mass, b2 = p.e * (p.e + 2.0f * mass) / (etot * etot);
      float t;
      do {
        float q = rnd(r);
        t = tc_m * tmax / (tc_m * (1.0f - q) + tmax * q);
      } while (rnd(r) > 1.0f - b2 * t / tmax + 0.5f * t * t / (etot * etot));
      float pd = sqrtf(t * (t + 2.0f * ME)), pt = sqrtf(p.e * (p.e + 2.0f * mass));
      float cd = fminf(1.0f, t * (etot + ME) / (pd * pt));
      float du = p.u, dv = p.v, dw = p.w;
      rotate_x(du, dv, dw, 1.0f - cd, 6.28318531f * rnd(r));
      p.e -= t;
      float qx = pt * p.u - pd * du, qy = pt * p.v - pd * dv, qz = pt * p.w - pd * dw;
      float qn = sqrtf(qx * qx + qy * qy + qz * qz);
      if (qn > 0.0f) {
        p.u = qx / qn;
        p.v = qy / qn;
        p.w = qz / qn;
      }
      P d = {p.x, p.y, p.z, du, dv, dw, t, T_ELECTRON};
      em_run(d, stack, n, r, g, et, mat_em, rho, sc, pcut, ecut, tcut, kcut, smax_geo, lost);
    } else if (pick < sd + sh) {
      // 硬碰撞：Geant4 SampleSingleScattering 的做法 —— 依權重選「元素 × 核／電子」，在 [z_c, z_max] 照
      // 1／(z ＋ A)² 解析抽 z，再以自旋、反衝、核形狀因子的接受率決定這次有沒有偏轉（不接受 ＝ 沒有偏轉）
      int ie2 = min(max((int)((logf(ep) - tb.lne0) / tb.dlne + 0.5f), 0), tb.ne - 1);
      const float *hp = tb.hq + ((size_t)m * tb.ne + ie2) * tb.nqh * 8;
      float xi = rnd(r);
      int k = 0;
      while (k < tb.nqh - 1 && hp[k * 8] < xi) k++;
      const float *q = hp + k * 8;
      float A = q[1], ff = q[2], fb = q[3], fd = q[4], Zt = q[5], zlo = q[6], zhi = q[7];
      if (zhi > zlo) {
        float w1 = 1.0f / (zlo + A), w2 = 1.0f / (zhi + A);
        float zz = 1.0f / (w1 - rnd(r) * (w1 - w2)) - A;
        float gr = (1.0f - zz * fb + 0.0114626546f * Zt * sqrtf(fmaxf(zz * fb, 0.0f)) * (2.0f - zz)) / (1.0f + zz * fd);
        if (ff >= 0.0f) {
          float fm = 1.0f + ff * zz;
          gr /= fm * fm;
        }
        if (rnd(r) <= gr) rotate_x(p.u, p.v, p.w, zz, 6.28318531f * rnd(r));
      }
    } else {
      int kind = pick < sd + sh + sin_ ? 0 : 1;
      bool alive = nuclear(p, kind, m, hs, nh, stack, n, r, g, tb, bk, et, mat_em, rho, sc, pcut, ecut, tcut, kcut,
                           smax_geo, lost);
      if (!alive) return;
    }
  }
  // 停下來：剩下的動能就地沉積
  if (vx >= 0 && p.e > 0.0f) {
    score(sc.cat + (size_t)cat * sc.nvox, vx, p.e, sc.escale);
    if (p.part == 0) {
      const int m = mat[vx];
      const int ml = sc.let_water >= 0 ? sc.let_water : m;
      float let_tail = pt_lerp(tb, PQ_LETTAIL, 0, ml, p.e) * (sc.let_water >= 0 ? 1.0f : rho[vx]) / tb.rho_ref[ml];
      score(sc.letn, vx, p.e * let_tail, sc.lscale);
      score(sc.letd, vx, p.e, sc.escale);
    }
    score(sc.dw, vx, p.e * pt_lerp(tb, PQ_RATIO, p.part, mat[vx], p.e * MP / tb.mass[p.part]), sc.escale);
  }
}

// 鉛筆束：前表面（z ＝ oz）上 (x, y) ～ N(0, σ)、角度 ～ N(0, σθ)、能量 ～ N(E0, σE)，往 +z
extern "C" __global__ void proton_run(
    const unsigned char *mat, const unsigned char *mat_em, const float *rho, int nx, int ny, int nz, float dx, float dy,
    float dz, float ox, float oy, float oz, const float *pt, const float *pmsc, const float *phq, const float *phad,
    const float *pelcdf, const int *pelidx, const float *prho_ref, const float *ptcut, const float *pnel, const float *pmass, const float *pcharge, int nmat,
    int ne, int nqh, int kmax, float lne0, float dlne, const int *bblock, const float *blocal, const int *bnsec,
    const int *bstart, const float *bsec, int bnel, int bnev, float blne0, float bdlne, const float *etab,
    const float *emumax, const float *erho_ref, int enmat, int ene, float elne0, float edlne, unsigned long long *cat,
    unsigned long long *letn, unsigned long long *letd, unsigned long long *dw, double *budget, unsigned int *exit_e,
    unsigned int *exit_t, unsigned int *exit_x, int ne_bins, int nt_bins, int nx_bins, float e_max, float t_max,
    float x_max, int part0, float e0_, float sig_e_, float sig_x_, float sig_y_, float sig_tx_, float sig_ty_,
    float cov_x_, float cov_y_, const float *spots, const float *spot_cdf, int nspots, int let_water,
    unsigned long long seed, unsigned long long h0, int nhist, float escale, float lscale, float frac_e, float smax,
    float tcut, float pcut, float ecut, float kcut, float smax_geo, float k_sp, float k_msc, float k_straggle,
    float k_inel, float k_el, int nuclear_mode, int g4fluct, unsigned int *lost) {
  Geo g = {nx, ny, nz, dx, dy, dz, ox, oy, oz};
  PTab tb = {pt, pmsc, phq, phad, pelcdf, pelidx, prho_ref, ptcut, pnel, pmass, pcharge, nmat, ne, nqh, kmax, lne0, dlne};
  Bank bk = {bblock, blocal, bnsec, bstart, bsec, bnel, bnev, blne0, bdlne};
  Tab et = {etab, emumax, erho_ref, enmat, ene, elne0, edlne};
  Knobs kn = {k_sp, k_msc, k_straggle, k_inel, k_el, nuclear_mode, g4fluct};
  double lb[NB];
  for (int i = 0; i < NB; i++) lb[i] = 0.0;
  Score sc = {cat, letn, letd, dw, lb, exit_e, exit_t, exit_x, ne_bins, nt_bins, nx_bins, e_max, t_max, x_max,
              oz + nz * dz, escale, lscale, nx * ny * nz, let_water};
  P stack[STACK];
  H hs[HSTACK];
  for (int idx = blockIdx.x * blockDim.x + threadIdx.x; idx < nhist; idx += gridDim.x * blockDim.x) {
    unsigned long long h = h0 + (unsigned long long)idx;
    unsigned long long sm = seed ^ (h * 0xD1B54A32D192ED03ULL);
    Rng r;
    r.s0 = splitmix(sm);
    r.s1 = splitmix(sm);
    // spot 表（計畫）：照質子數抽一個 spot，參數換成它的（中心位置與方向是 spot 的，σ 與共變異數相對中心）
    float xc = 0.0f, yc = 0.0f, txc = 0.0f, tyc = 0.0f;
    float e0 = e0_, sig_e = sig_e_, sig_x = sig_x_, sig_y = sig_y_, sig_tx = sig_tx_, sig_ty = sig_ty_, cov_x = cov_x_,
          cov_y = cov_y_;
    if (nspots > 0) {
      const float u0 = rnd(r);
      int lo = 0, hi = nspots - 1;
      while (lo < hi) {
        const int mid = (lo + hi) >> 1;
        if (spot_cdf[mid] < u0) lo = mid + 1;
        else hi = mid;
      }
      const float *q = spots + 12 * (size_t)lo;
      xc = q[0]; yc = q[1]; txc = q[2]; tyc = q[3]; e0 = q[4]; sig_e = q[5]; sig_x = q[6]; sig_y = q[7];
      sig_tx = q[8]; sig_ty = q[9]; cov_x = q[10]; cov_y = q[11];
    }
    float e = fmaxf(e0 + sig_e * gauss(r), 1e-3f);
    // 位置與角度：二元高斯（θ ＝ cov／σ²·x ＋ 剩下的獨立部分）
    float x0 = sig_x * gauss(r), y0 = sig_y * gauss(r);
    float tx = sig_x > 0.0f && cov_x != 0.0f
                   ? cov_x / (sig_x * sig_x) * x0 + sqrtf(fmaxf(sig_tx * sig_tx - cov_x * cov_x / (sig_x * sig_x), 0.0f)) * gauss(r)
                   : sig_tx * gauss(r);
    float ty = sig_y > 0.0f && cov_y != 0.0f
                   ? cov_y / (sig_y * sig_y) * y0 + sqrtf(fmaxf(sig_ty * sig_ty - cov_y * cov_y / (sig_y * sig_y), 0.0f)) * gauss(r)
                   : sig_ty * gauss(r);
    float u = tanf(tx + txc), v = tanf(ty + tyc), nn = rsqrtf(u * u + v * v + 1.0f);
    H p = {x0 + xc, y0 + yc, oz + 1e-4f, u * nn, v * nn, nn, e, part0, 0};
    lb[B_INCIDENT] += (double)e;
    int n = 0, nh = 0;
    if (voxel(g, p.x, p.y, p.z) < 0) {  // 射在網格外
      leave(p, sc);
      continue;
    }
    hadron(p, hs, nh, stack, n, r, g, tb, bk, kn, mat, mat_em, rho, et, sc, frac_e, smax, tcut, pcut, ecut, kcut,
           smax_geo, lost);
    while (nh > 0) {
      H q = hs[--nh];
      hadron(q, hs, nh, stack, n, r, g, tb, bk, kn, mat, mat_em, rho, et, sc, frac_e, smax, tcut, pcut, ecut, kcut,
             smax_geo, lost);
    }
  }
  for (int i = 0; i < NB; i++)
    if (lb[i] != 0.0) atomicAdd(budget + i, lb[i]);
}
