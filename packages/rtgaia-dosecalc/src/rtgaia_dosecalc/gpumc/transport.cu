// GPU Monte Carlo：光子＋電子／正子耦合輸運（class II 濃縮歷史），體素幾何。
//
// 物理（說明與限制見 gpumc/__init__.py）：
//   光子  Woodcock 追蹤；光電（全部給電子）、康普頓（Klein–Nishina）、成對（能量均分近似）；不做雷利散射
//   電子  受限阻擋本領連續損失（加 Bohr 漲落、Gamma 分佈）；高於門檻的 Møller（正子用同一個公式）與制動輻射當離散事件；
//         多重散射：random hinge；每一步的偏轉用前兩個輸運動量都對的人工分佈（PENELOPE 的做法：
//         〈1 − cos θ〉＝ 1 − exp(−s／λ1)、〈P₂〉＝ exp(−s／λ2)；x ＝ 1 − cos θ 有 1 − q 的機率是 0、其餘在 [0, c] 均勻）
//   正子  停下來才互毀（兩個 0.511 MeV 光子反向、方向均勻）
//   磁場  均勻靜磁場（Geo 的 bx、by、bz、bt；bt ＝ 0 就沒有場、路徑跟以前逐位元相同）：帶電粒子每一段直線改成繞 B 的
//         螺旋 —— 方向繞 B 轉 κ·L（κ ＝ 0.2998·B／p，p 用這一步中點的動量），位移是螺旋的弦（真空裡是精確解）；
//         多重散射的轉折照舊在兩段之間。每一步繞 B 的轉角 ≤ bang（步長限制）。光子不受影響
// 計分：每個體素一個 64 位元整數（能量 × ESCALE）—— 整數加法跟順序無關，同一個種子結果逐位元相同。
// 亂數：每個歷史用 splitmix64(seed, 歷史編號) 起始 xoroshiro128**（不受執行緒排程影響）。

#define NQ 47
#define Q_PHOT 0
#define Q_COMPT 1
#define Q_CONV 2
#define Q_SE 3
#define Q_MOLLER 4
#define Q_BREM_E 5
#define Q_TR_E 6
#define Q_SP 7
#define Q_BHABHA 8
#define Q_BREM_P 9
#define Q_TR_P 10
#define Q_EH_E 11
#define Q_XC_E 12
#define Q_A_E 13
#define Q_TRS_E 14
#define Q_EH_P 15
#define Q_XC_P 16
#define Q_A_P 17
#define Q_TRS_P 18
#define Q_ZEFF 19
#define Q_BOHR 20
#define Q_T2S_E 21
#define Q_T2S_P 22
#define Q_BC_E0 23  // 23…34：e- 制動截面（光子能量 > k_j），k_j ＝ k_cut·(E／k_cut)^(j／11)
#define Q_BC_P0 35  // 35…46：e+ 同上
#define NBC 12

#define ME 0.51099895f
#define STACK 40
#define T_PHOTON 0
#define T_ELECTRON 1
#define T_POSITRON 2

struct Rng {
  unsigned long long s0, s1;
};

__device__ __forceinline__ unsigned long long splitmix(unsigned long long &x) {
  unsigned long long z = (x += 0x9E3779B97F4A7C15ULL);
  z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
  z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
  return z ^ (z >> 31);
}

__device__ __forceinline__ unsigned long long rotl(unsigned long long x, int k) { return (x << k) | (x >> (64 - k)); }

__device__ __forceinline__ float rnd(Rng &r) {
  unsigned long long s0 = r.s0, s1 = r.s1;
  unsigned long long out = rotl(s0 * 5ULL, 7) * 9ULL;
  s1 ^= s0;
  r.s0 = rotl(s0, 24) ^ s1 ^ (s1 << 16);
  r.s1 = rotl(s1, 37);
  // (0, 1)：24 位元，中心化
  return ((float)(out >> 40) + 0.5f) * (1.0f / 16777216.0f);
}

// 標準常態（Box–Muller）
__device__ __forceinline__ float gauss(Rng &r) {
  float u1 = rnd(r), u2 = rnd(r);
  return sqrtf(-2.0f * logf(u1)) * cosf(6.28318531f * u2);
}

// Gamma(k, 1)（Marsaglia–Tsang；k < 1 用 Gamma(k+1)·U^(1/k)）
__device__ float gamma_k(Rng &r, float k) {
  float boost = 1.0f;
  if (k < 1.0f) {
    boost = powf(rnd(r), 1.0f / k);
    k += 1.0f;
  }
  float d = k - 1.0f / 3.0f, c = rsqrtf(9.0f * d);
  for (int it = 0; it < 64; it++) {
    float x = gauss(r), v = 1.0f + c * x;
    if (v <= 0.0f) continue;
    v = v * v * v;
    float u = rnd(r);
    if (logf(u) < 0.5f * x * x + d - d * v + d * logf(v)) return d * v * boost;
  }
  return d * boost;
}

struct P {
  float x, y, z, u, v, w, e;
  int type;
};

struct Geo {
  int nx, ny, nz;
  float dx, dy, dz;  // mm
  float ox, oy, oz;  // 網格的角（第一個體素的外緣），mm
  // 驗證用：穿出網格下游面（+z）的電子與正子的 (動能, 與 +z 的夾角) 直方圖；沒給（null）就不記
  unsigned long long *exit_hist;
  int exit_ne, exit_nt;
  float exit_emax, exit_tmax;
  // 均勻靜磁場：(bx, by, bz) 單位向量、bt 大小（T；0 ＝ 沒有場）、bang 每一步繞 B 最多轉幾 rad
  float bx, by, bz, bt, bang;
};

#define LORENTZ 0.299792458f  // 曲率 κ（rad／mm）＝ LORENTZ · B（T）／p（MeV/c）

// 繞單位向量 (ax, ay, az) 轉 phi（Rodrigues）
__device__ void rotate_about(float &u, float &v, float &w, float ax, float ay, float az, float phi) {
  float sn, cs;
  sincosf(phi, &sn, &cs);
  float d = (u * ax + v * ay + w * az) * (1.0f - cs);
  float nu = u * cs + (ay * w - az * v) * sn + ax * d;
  float nv = v * cs + (az * u - ax * w) * sn + ay * d;
  float nw = w * cs + (ax * v - ay * u) * sn + az * d;
  float n = rsqrtf(nu * nu + nv * nv + nw * nw);
  u = nu * n;
  v = nv * n;
  w = nw * n;
}

// 磁場裡走 L（mm）：螺旋 —— 方向先繞 B 轉 κL／2（弦的方向）、位移 ＝ L·(平行分量 ＋ sinc(κL／2)·垂直分量)、
// 再轉 κL／2。kap 帶正負號（電子 ＋、正子 −：F ＝ q v × B）
__device__ void field_move(P &p, const Geo &g, float L, float kap) {
  float h = 0.5f * kap * L;
  rotate_about(p.u, p.v, p.w, g.bx, g.by, g.bz, h);
  float par = p.u * g.bx + p.v * g.by + p.w * g.bz;
  float sc = fabsf(h) > 1e-3f ? sinf(h) / h : 1.0f - h * h * (1.0f / 6.0f);
  float qx = par * g.bx, qy = par * g.by, qz = par * g.bz;
  p.x += L * (qx + sc * (p.u - qx));
  p.y += L * (qy + sc * (p.v - qy));
  p.z += L * (qz + sc * (p.w - qz));
  rotate_about(p.u, p.v, p.w, g.bx, g.by, g.bz, h);
}

__device__ void score_exit(const Geo &g, float z, float w, float e) {
  if (g.exit_hist == nullptr || w <= 0.0f || z < g.oz + g.nz * g.dz - 1e-3f) return;
  int ie = (int)(e / g.exit_emax * g.exit_ne);
  int it = (int)(acosf(fminf(1.0f, w)) / g.exit_tmax * g.exit_nt);
  if (ie < 0 || ie >= g.exit_ne || it < 0 || it >= g.exit_nt) return;
  atomicAdd(&g.exit_hist[ie * g.exit_nt + it], 1ULL);
}

struct Tab {
  const float *t;      // [NQ][nmat][ne]
  const float *mumax;  // [ne] Woodcock 用（已乘上網格裡的最大密度比）
  const float *rho_ref;
  int nmat, ne;
  float lne0, dlne;
};

__device__ __forceinline__ float lerp_tab(const Tab &tb, int q, int m, float e) {
  float f = (logf(e) - tb.lne0) / tb.dlne;
  f = fminf(fmaxf(f, 0.0f), (float)(tb.ne - 1) - 1e-3f);
  int i = (int)f;
  float a = f - (float)i;
  const float *row = tb.t + ((size_t)q * tb.nmat + m) * tb.ne;
  return row[i] + a * (row[i + 1] - row[i]);
}

__device__ __forceinline__ float lerp_mumax(const Tab &tb, float e) {
  float f = (logf(e) - tb.lne0) / tb.dlne;
  f = fminf(fmaxf(f, 0.0f), (float)(tb.ne - 1) - 1e-3f);
  int i = (int)f;
  float a = f - (float)i;
  // 線性內插不保證上界：放大 1% 當安全邊際
  return fmaxf(tb.mumax[i], tb.mumax[i + 1]) * 1.01f + 0.0f * a;
}

__device__ __forceinline__ int voxel(const Geo &g, float x, float y, float z) {
  int i = (int)floorf((x - g.ox) / g.dx), j = (int)floorf((y - g.oy) / g.dy), k = (int)floorf((z - g.oz) / g.dz);
  if (i < 0 || j < 0 || k < 0 || i >= g.nx || j >= g.ny || k >= g.nz) return -1;
  return (k * g.ny + j) * g.nx + i;
}

// 從 (x,y,z) 沿方向 (u,v,w) 到目前體素邊界的距離
__device__ __forceinline__ float to_boundary(const Geo &g, float x, float y, float z, float u, float v, float w) {
  float fx = (x - g.ox) / g.dx, fy = (y - g.oy) / g.dy, fz = (z - g.oz) / g.dz;
  float t = 1e30f;
  if (u > 1e-9f) t = fminf(t, (floorf(fx) + 1.0f - fx) * g.dx / u);
  else if (u < -1e-9f) t = fminf(t, (fx - floorf(fx)) * g.dx / -u);
  if (v > 1e-9f) t = fminf(t, (floorf(fy) + 1.0f - fy) * g.dy / v);
  else if (v < -1e-9f) t = fminf(t, (fy - floorf(fy)) * g.dy / -v);
  if (w > 1e-9f) t = fminf(t, (floorf(fz) + 1.0f - fz) * g.dz / w);
  else if (w < -1e-9f) t = fminf(t, (fz - floorf(fz)) * g.dz / -w);
  return t;
}

__device__ __forceinline__ void deposit(unsigned long long *edep, int vox, float e, float escale) {
  if (vox >= 0 && e > 0.0f) atomicAdd(edep + vox, (unsigned long long)llrintf(e * escale));
}

// 把方向 (u,v,w) 轉一個極角 (cos θ) 與方位角 φ
__device__ void rotate(float &u, float &v, float &w, float cost, float phi) {
  float sint = sqrtf(fmaxf(0.0f, 1.0f - cost * cost));
  float cp = cosf(phi), sp = sinf(phi);
  // 橫向的長度用 √(u² ＋ v²)（√(1 − w²) 在 w ≈ 1 時 FP32 失準）。只有真的沿 z 軸（u ＝ v ＝ 0）才用 z 軸的公式 ——
  // 以前 |w| > 0.99999（0.26° 以內）就把 u、v 丟掉重算：點射源的發散與沿 z 前進的電子累積的小偏轉都被歸零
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

// 射線跟網格的盒子：在盒子外就移到進入點；不會進來 → false
__device__ bool enter_grid(const Geo &g, P &p) {
  if (voxel(g, p.x, p.y, p.z) >= 0) return true;
  float lo[3] = {g.ox, g.oy, g.oz};
  float hi[3] = {g.ox + g.nx * g.dx, g.oy + g.ny * g.dy, g.oz + g.nz * g.dz};
  float o[3] = {p.x, p.y, p.z}, d[3] = {p.u, p.v, p.w};
  float t0 = 0.0f, t1 = 1e30f;
  for (int a = 0; a < 3; a++) {
    if (fabsf(d[a]) < 1e-12f) {
      if (o[a] < lo[a] || o[a] > hi[a]) return false;
      continue;
    }
    float ta = (lo[a] - o[a]) / d[a], tb = (hi[a] - o[a]) / d[a];
    if (ta > tb) { float t = ta; ta = tb; tb = t; }
    t0 = fmaxf(t0, ta);
    t1 = fminf(t1, tb);
  }
  if (t0 > t1) return false;
  t0 += 1e-4f;
  p.x += p.u * t0;
  p.y += p.v * t0;
  p.z += p.w * t0;
  return voxel(g, p.x, p.y, p.z) >= 0;
}

__device__ void push(P *stack, int &n, const P &p, unsigned long long *edep, const Geo &g, float escale, unsigned int *lost) {
  if (n < STACK) {
    stack[n++] = p;
  } else {  // 堆疊滿：能量就地沉積（計數，正常不會發生）
    deposit(edep, voxel(g, p.x, p.y, p.z), p.e + (p.type == T_POSITRON ? 2.0f * ME : 0.0f), escale);
    atomicAdd(lost, 1u);
  }
}

// force：第一次作用就在起點（點核用：光子在原點一定作用一次，之後照常追蹤）
__device__ void photon(P p, P *stack, int &n, Rng &r, const Geo &g, const Tab &tb, const unsigned char *mat, const float *rho,
                       unsigned long long *edep, float escale, float pcut, unsigned int *lost, bool force = false) {
  if (!enter_grid(g, p)) return;
  for (int guard = 0; guard < 100000; guard++) {
    if (p.e < pcut) {
      deposit(edep, voxel(g, p.x, p.y, p.z), p.e, escale);
      return;
    }
    float mumax = lerp_mumax(tb, p.e);
    float s = force ? 0.0f : -logf(rnd(r)) / mumax;
    p.x += p.u * s;
    p.y += p.v * s;
    p.z += p.w * s;
    int vx = voxel(g, p.x, p.y, p.z);
    if (vx < 0) return;
    int m = mat[vx];
    float scale = rho[vx] / tb.rho_ref[m];
    float sp = lerp_tab(tb, Q_PHOT, m, p.e) * scale;
    float sc = lerp_tab(tb, Q_COMPT, m, p.e) * scale;
    float sr = (p.e > 2.0f * ME ? lerp_tab(tb, Q_CONV, m, p.e) : 0.0f) * scale;
    float xi = rnd(r) * (force ? sp + sc + sr : mumax);
    force = false;
    if (xi >= sp + sc + sr) continue;  // 虛擬碰撞
    if (xi < sp) {  // 光電：能量全給電子（方向沿光子；結合能就地）
      P e = {p.x, p.y, p.z, p.u, p.v, p.w, p.e, T_ELECTRON};
      push(stack, n, e, edep, g, escale, lost);
      return;
    }
    if (xi < sp + sc) {  // 康普頓：Klein–Nishina（Geant4 G4KleinNishinaCompton 的抽樣法）
      float k = p.e / ME;
      float eps0 = 1.0f / (1.0f + 2.0f * k), eps0sq = eps0 * eps0;
      float a1 = -logf(eps0), a2 = a1 + 0.5f * (1.0f - eps0sq);
      float eps, epssq, onecost, sint2, grej;
      do {
        if (a1 > a2 * rnd(r)) {
          eps = expf(-a1 * rnd(r));
          epssq = eps * eps;
        } else {
          epssq = eps0sq + (1.0f - eps0sq) * rnd(r);
          eps = sqrtf(epssq);
        }
        onecost = (1.0f - eps) / (eps * k);
        sint2 = onecost * (2.0f - onecost);
        grej = 1.0f - eps * sint2 / (1.0f + epssq);
      } while (grej < rnd(r));
      float e1 = eps * p.e, cost = 1.0f - onecost, phi = 6.28318531f * rnd(r);
      float px = p.e * p.u, py = p.e * p.v, pz = p.e * p.w;  // 光子動量（MeV/c）
      float u = p.u, v = p.v, w = p.w;
      rotate(u, v, w, fminf(1.0f, fmaxf(-1.0f, cost)), phi);
      float te = p.e - e1;
      float qx = px - e1 * u, qy = py - e1 * v, qz = pz - e1 * w, qn = sqrtf(qx * qx + qy * qy + qz * qz);
      if (te > 0.0f && qn > 0.0f) {
        P e = {p.x, p.y, p.z, qx / qn, qy / qn, qz / qn, te, T_ELECTRON};
        push(stack, n, e, edep, g, escale, lost);
      }
      p.e = e1;
      p.u = u;
      p.v = v;
      p.w = w;
      continue;
    }
    // 成對：動能 E − 2mc² 由電子與正子分，比例均勻；方向沿光子
    float t = p.e - 2.0f * ME, f = rnd(r);
    P e = {p.x, p.y, p.z, p.u, p.v, p.w, t * f, T_ELECTRON};
    P q = {p.x, p.y, p.z, p.u, p.v, p.w, t * (1.0f - f), T_POSITRON};
    push(stack, n, e, edep, g, escale, lost);
    push(stack, n, q, edep, g, escale, lost);
    return;
  }
}

// FIELD：有沒有磁場在編譯時分開 —— 在既有的程式裡加執行時的分支會改變編譯器的乘加合併（FMA），沒有場的結果
// 就差在最後一位。`charged` ＝ 沒有場（質子 kernel 的 δ 電子用這個）；`run` 分成 run／run_field 兩個 kernel，
// `run_beam` 在呼叫處依 bt 選（兩種寫法都驗過：沒有場時跟加磁場之前逐位元相同；改這幾處要重驗）
template <bool FIELD>
__device__ void charged_t(P p, P *stack, int &n, Rng &r, const Geo &g, const Tab &tb, const unsigned char *mat,
                          const float *rho, unsigned long long *edep, float escale, float ecut, float tcut, float kcut,
                          float smax_geo, float frac_e, unsigned int *lost) {
  const bool pos = p.type == T_POSITRON;
  const int qs = pos ? Q_SP : Q_SE, qh = pos ? Q_BHABHA : Q_MOLLER, qb = pos ? Q_BREM_P : Q_BREM_E,
            qt = pos ? Q_TRS_P : Q_TRS_E, qe = pos ? Q_EH_P : Q_EH_E, qa = pos ? Q_A_P : Q_A_E,
            qx = pos ? Q_XC_P : Q_XC_E, qt2 = pos ? Q_T2S_P : Q_T2S_E, qbc = pos ? Q_BC_P0 : Q_BC_E0;
  int vx = voxel(g, p.x, p.y, p.z);
  int vstart = vx;  // 最後一步的起點體素（磁場路徑：截止後剩下的能量記在這裡）
  for (int guard = 0; guard < 100000 && vx >= 0; guard++) {
    if (p.e <= ecut) break;
    vstart = vx;
    int m = mat[vx];
    float scale = rho[vx] / tb.rho_ref[m];
    float S = lerp_tab(tb, qs, m, p.e) * scale;
    float sh = (lerp_tab(tb, qh, m, p.e) + lerp_tab(tb, qb, m, p.e) + lerp_tab(tb, qe, m, p.e)) * scale;
    float s_hard = sh > 0.0f ? -logf(rnd(r)) / sh : 1e30f;
    float s = fminf(fminf(s_hard, smax_geo), frac_e * p.e / fmaxf(S, 1e-12f));
    // 磁場的步長限制：繞 B 的轉角 ≤ bang（用起點的動量與 |B|，不是 |u × B| —— 多重散射會換方向，保守一點）
    if constexpr (FIELD) s = fminf(s, g.bang * sqrtf(p.e * (p.e + 2.0f * ME)) / (LORENTZ * g.bt));
    // 步伐停在體素邊界（＋一點點跨過去）：整步用起點體素的材質，跨過密度交界會錯
    float s_bnd = to_boundary(g, p.x, p.y, p.z, p.u, p.v, p.w) + 1e-4f;
    if (s_bnd < s) s = s_bnd;
    bool hard = s == s_hard;
    // 中點的阻擋本領
    float de = S * s;
    float tm = fmaxf(p.e - 0.5f * de, 0.5f * p.e);
    float S2 = lerp_tab(tb, qs, m, tm) * scale;
    de = S2 * s;
    // 能量損失漲落：受限碰撞的 Bohr 變異數，抽平均與變異數對齊的 Gamma 分佈（不會是負的）
    {
      float g2 = (tm + ME) / ME, b2 = 1.0f - 1.0f / (g2 * g2);
      float tc = fminf(tcut, tm);
      float var = lerp_tab(tb, Q_BOHR, m, tm) * scale * s * tc * (1.0f - 0.5f * b2) / b2;
      if (var > 0.0f && de > 0.0f) {
        float k = de * de / var;
        de = k > 400.0f ? fmaxf(0.0f, de + sqrtf(var) * gauss(r)) : gamma_k(r, k) * (var / de);
      }
    }
    de = fminf(de, p.e);
    float inv_l1 = lerp_tab(tb, qt, m, tm) * scale;
    // random hinge：走 τ、偏轉、走完剩下的；連續損失沉積在轉折點
    float tau = s * rnd(r);
    // 磁場：這一步的曲率用中點的動量（電子繞 B 正轉、正子反轉）
    float kap = 0.0f;
    if constexpr (FIELD) {
      kap = (pos ? -LORENTZ : LORENTZ) * g.bt / sqrtf(tm * (tm + 2.0f * ME));
      field_move(p, g, tau, kap);
    } else {
      p.x += p.u * tau;
      p.y += p.v * tau;
      p.z += p.w * tau;
    }
    int vh = voxel(g, p.x, p.y, p.z);
    if (vh < 0) {  // 離開網格（在轉折點之前；這段的損失按比例扣）
      score_exit(g, p.z, p.w, p.e - de * tau / fmaxf(s, 1e-30f));
      return;
    }
    if constexpr (FIELD) {
      // 這一步的損失是用起點體素的材質與密度算的 → 沉積在起點體素。轉折點可能在步伐跨過邊界的那一點點（1e-4 mm）
      // 或彎過去的地方：記在那裡，高密度那側的損失就跑進低密度的體素（密度差 1000 倍的 Fano 測試多 5%）
      deposit(edep, vx, de, escale);
    } else {
      deposit(edep, vh, de, escale);
    }
    {
      // 軟散射的累積偏轉：〈x〉＝ m1、〈x²〉＝ m2（x ＝ 1 − cos θ）；m2 ＝ 2·m1 − (2／3)(1 − e^{−s／λ2})（用 expm1 免得相減掉精度）
      float inv_l2 = lerp_tab(tb, qt2, m, tm) * scale;
      float m1 = -expm1f(-s * inv_l1);
      float m2 = 2.0f * m1 + (2.0f / 3.0f) * expm1f(-s * inv_l2);
      m2 = fmaxf(m2, 1.3334f * m1 * m1);  // 均勻分佈做得到的最小值（數值誤差保護）
      float c = 1.5f * m2 / fmaxf(m1, 1e-30f), q = 2.0f * m1 / fmaxf(c, 1e-30f);
      if (c > 2.0f) {  // 很長的步伐：x 最多到 2，只對齊第一動量
        c = 2.0f;
        q = m1;
      }
      float x = rnd(r) < q ? c * rnd(r) : 0.0f;
      rotate(p.u, p.v, p.w, fminf(1.0f, fmaxf(-1.0f, 1.0f - x)), 6.28318531f * rnd(r));
    }
    if constexpr (FIELD) {
      field_move(p, g, s - tau, kap);
    } else {
      p.x += p.u * (s - tau);
      p.y += p.v * (s - tau);
      p.z += p.w * (s - tau);
    }
    p.e -= de;
    vx = voxel(g, p.x, p.y, p.z);
    if (vx < 0) {
      score_exit(g, p.z, p.w, p.e);
      return;
    }
    if (!hard || p.e <= ecut) continue;
    // 磁場路徑：離散事件的距離是用起點體素的截面抽的；終點已經在別的體素（轉折或彎過邊界）就不做 —— 下一步用新體素
    // 的截面重抽（指數分佈沒有記憶）
    if constexpr (FIELD) {
      if (vx != vstart) continue;
    }
    // 離散事件：大角度彈性碰撞、Møller（δ 射線）或制動輻射，依此刻的截面比
    m = mat[vx];
    float sm = lerp_tab(tb, qh, m, p.e), sb = lerp_tab(tb, qb, m, p.e), sel = lerp_tab(tb, qe, m, p.e);
    float pick = rnd(r) * (sm + sb + sel);
    if (pick < sel) {
      // Wentzel 分佈在 x ＝ 1 − cos θ ≥ x_c 的那一段（反函數抽樣）
      float a = lerp_tab(tb, qa, m, p.e), xc = lerp_tab(tb, qx, m, p.e);
      float fc = (1.0f + a) * (1.0f - 2.0f * a / (xc + 2.0f * a));
      float u = fc + (1.0f - fc) * rnd(r);
      float x = 2.0f * a * u / (1.0f + a - u);
      // Mott 修正（McKinley–Feshbach）：接受率 R(x)／R_max；不接受 ＝ 這次沒有碰撞
      float beta = sqrtf(p.e * (p.e + 2.0f * ME)) / (p.e + ME);
      float z = lerp_tab(tb, Q_ZEFF, m, p.e), sn = sqrtf(fminf(fmaxf(0.5f * x, 0.0f), 1.0f));
      float sgn = pos ? -1.0f : 1.0f;
      float rm = 1.0f - beta * beta * sn * sn + sgn * 3.14159265f * z * beta * sn * (1.0f - sn) / 137.036f;
      float rmax = 1.0f + 3.14159265f * z * beta / (4.0f * 137.036f);
      if (rnd(r) * rmax < rm) rotate(p.u, p.v, p.w, fminf(1.0f, fmaxf(-1.0f, 1.0f - x)), 6.28318531f * rnd(r));
      continue;
    }
    if (pick < sel + sm) {
      if (p.e <= 2.0f * tcut) continue;
      // Møller（Geant4 G4MollerBhabhaModel 的抽樣）
      float gam = p.e / ME + 1.0f, gam2 = gam * gam;
      float xmin = tcut / p.e, xmax = 0.5f;
      float gg = (2.0f * gam - 1.0f) / gam2;
      float y = 1.0f - xmax;
      float grej = 1.0f - gg * xmax + xmax * xmax * (1.0f - gg + (1.0f - gg * y) / (y * y));
      float x, z;
      do {
        float q = rnd(r);
        x = xmin * xmax / (xmin * (1.0f - q) + xmax * q);
        y = 1.0f - x;
        z = 1.0f - gg * x + x * x * (1.0f - gg + (1.0f - gg * y) / (y * y));
      } while (grej * rnd(r) > z);
      float td = x * p.e;
      float cd = sqrtf(td * (p.e + 2.0f * ME) / (p.e * (td + 2.0f * ME)));
      float phi = 6.28318531f * rnd(r);
      float du = p.u, dv = p.v, dw = p.w;
      rotate(du, dv, dw, fminf(1.0f, cd), phi);
      // 原粒子方向：動量守恆
      float pt = sqrtf(p.e * (p.e + 2.0f * ME)), pd = sqrtf(td * (td + 2.0f * ME));
      float qx = pt * p.u - pd * du, qy = pt * p.v - pd * dv, qz = pt * p.w - pd * dw;
      float qn = sqrtf(qx * qx + qy * qy + qz * qz);
      P d = {p.x, p.y, p.z, du, dv, dw, td, T_ELECTRON};
      push(stack, n, d, edep, g, escale, lost);
      p.e -= td;
      if (qn > 0.0f) {
        p.u = qx / qn;
        p.v = qy / qn;
        p.w = qz / qn;
      }
    } else {
      // 制動輻射：光子能量從 Geant4（Seltzer–Berger）的累積截面 σ(> k_j) 反函數抽樣，區間內 σ 對 ln k 線性
      // （1/k、Bethe–Heitler 近似都高估高能的光子 → 20 MeV 時每單位長度多損失 6%、射程太短）。方向沿電子（近似）
      if (p.e <= kcut) continue;
      float k;
      {
        float lr = logf(p.e / kcut) / (float)(NBC - 1);
        float s0 = lerp_tab(tb, qbc, m, p.e);
        float target = rnd(r) * s0;
        int j = 0;
        float sj = s0, sn = 0.0f;
        for (; j < NBC - 1; j++) {
          sn = j + 1 < NBC - 1 ? lerp_tab(tb, qbc + j + 1, m, p.e) : 0.0f;
          if (sn <= target) break;
          sj = sn;
        }
        float f = sj > sn ? (sj - target) / (sj - sn) : 0.5f;
        k = kcut * expf(lr * ((float)j + fminf(1.0f, fmaxf(0.0f, f))));
      }
      P ph = {p.x, p.y, p.z, p.u, p.v, p.w, k, T_PHOTON};
      push(stack, n, ph, edep, g, escale, lost);
      p.e -= k;
    }
  }
  if (vx >= 0) {
    if constexpr (FIELD) {
      // 最後一步的損失用起點體素的材質算 → 剩下的（截止能量以下）也記在那裡：步伐尾端跨到低密度體素時，高密度
      // 那側的電子不會把 ≤ 50 keV 倒進低密度體素（Fano 測試的氣體邊界）
      deposit(edep, vstart, p.e, escale);
    } else {
      deposit(edep, vx, p.e, escale);
    }
    if (pos) {  // 停下來互毀：兩個 0.511 MeV 光子
      float cost = 2.0f * rnd(r) - 1.0f, phi = 6.28318531f * rnd(r), sint = sqrtf(1.0f - cost * cost);
      float u = sint * cosf(phi), v = sint * sinf(phi), w = cost;
      P a = {p.x, p.y, p.z, u, v, w, ME, T_PHOTON};
      P b = {p.x, p.y, p.z, -u, -v, -w, ME, T_PHOTON};
      push(stack, n, a, edep, g, escale, lost);
      push(stack, n, b, edep, g, escale, lost);
    }
  }
}

__device__ void charged(P p, P *stack, int &n, Rng &r, const Geo &g, const Tab &tb, const unsigned char *mat, const float *rho,
                        unsigned long long *edep, float escale, float ecut, float tcut, float kcut, float smax_geo,
                        float frac_e, unsigned int *lost) {
  charged_t<false>(p, stack, n, r, g, tb, mat, rho, edep, escale, ecut, tcut, kcut, smax_geo, frac_e, lost);
}

// 射源（驗證用的簡單射源；臨床射束模型之後接）：
//   kind 0：平行光束，起點在平面 o ＋ a·ex ＋ b·ey（a ∈ [−hx, hx]、b ∈ [−hy, hy]），方向 dir
//   kind 1：點射源 o，往等中心平面（距離 sad、沿 dir）上的矩形 [−hx, hx] × [−hy, hy]（ex、ey 方向）均勻發射
//   kind 2：點核 —— 光子從 o 沿 dir 出發、在 o 一定作用一次（CCCS 的能量沉積核）
//   kind 3：體積射源 —— 盒子 o ＋ a·ex ＋ b·ey ＋ c·dir（|a| ≤ hx、|b| ≤ hy、|c| ≤ hz）裡每單位質量均勻（密度拒絕抽樣，
//           src_rho_max ＝ 盒子裡的最大密度；被拒絕的歷史什麼都不做）、方向等向（磁場的 Fano 測試）
//   ang_sigma > 0（kind 1 的帶電粒子）：放到網格表面之後，方向再加高斯角分佈（ex、ey 兩軸各 σ ＝ ang_sigma，
//   小角度）—— 平面射源帶著角分佈（電子射束的示範模型）
// particle：0 光子、1 電子、2 正子（驗證用；臨床射束只有光子）
// 能量：離散能譜的累積分佈 cdf（ne 個能階）
#define RUN_PARAMS unsigned long long *edep, unsigned int *lost, const unsigned char *mat, const float *rho, \
  int nx, int ny, int nz, float dx, float dy, float dz, float ox, float oy, float oz, const float *tab, \
  const float *mumax, const float *rho_ref, int nmat, int ne, float lne0, float dlne, int kind, float o_x, \
  float o_y, float o_z, float d_x, float d_y, float d_z, float ex_x, float ex_y, float ex_z, float ey_x, \
  float ey_y, float ey_z, float sad, float hx, float hy, int particle, const float *spec_e, const float *spec_cdf, \
  int nspec, unsigned long long seed, unsigned long long h0, int nhist, float escale, float pcut, float ecut, \
  float tcut, float kcut, float smax_geo, float frac_e, unsigned long long *exit_hist, int exit_ne, \
  float exit_emax, int exit_nt, float exit_tmax, float ang_sigma, float hz, float src_rho_max, float bx, float by, \
  float bz, float bt, float bang
#define RUN_ARGS edep, lost, mat, rho, nx, ny, nz, dx, dy, dz, ox, oy, oz, tab, mumax, rho_ref, nmat, ne, lne0, \
  dlne, kind, o_x, o_y, o_z, d_x, d_y, d_z, ex_x, ex_y, ex_z, ey_x, ey_y, ey_z, sad, hx, hy, particle, spec_e, \
  spec_cdf, nspec, seed, h0, nhist, escale, pcut, ecut, tcut, kcut, smax_geo, frac_e, exit_hist, exit_ne, \
  exit_emax, exit_nt, exit_tmax, ang_sigma, hz, src_rho_max, bx, by, bz, bt, bang

template <bool FIELD>
__device__ __forceinline__ void run_body(RUN_PARAMS) {
  Tab tb = {tab, mumax, rho_ref, nmat, ne, lne0, dlne};
  Geo g = {nx, ny, nz, dx, dy, dz, ox, oy, oz, exit_hist, exit_ne, exit_nt, exit_emax, exit_tmax, bx, by, bz, bt, bang};
  float3 o = make_float3(o_x, o_y, o_z), dir = make_float3(d_x, d_y, d_z);
  float3 ex = make_float3(ex_x, ex_y, ex_z), ey = make_float3(ey_x, ey_y, ey_z);
  P stack[STACK];
  for (int idx = blockIdx.x * blockDim.x + threadIdx.x; idx < nhist; idx += gridDim.x * blockDim.x) {
    unsigned long long h = h0 + (unsigned long long)idx;
    unsigned long long sm = seed ^ (h * 0xD1B54A32D192ED03ULL);
    Rng r;
    r.s0 = splitmix(sm);
    r.s1 = splitmix(sm);
    // 能量
    float xi = rnd(r);
    int lo = 0, hi = nspec - 1;
    while (lo < hi) {
      int mid = (lo + hi) / 2;
      if (spec_cdf[mid] < xi) lo = mid + 1; else hi = mid;
    }
    P p;
    p.e = spec_e[lo];
    p.type = particle;
    float a = (2.0f * rnd(r) - 1.0f) * hx, b = (2.0f * rnd(r) - 1.0f) * hy;
    if (kind == 0) {
      p.x = o.x + a * ex.x + b * ey.x;
      p.y = o.y + a * ex.y + b * ey.y;
      p.z = o.z + a * ex.z + b * ey.z;
      p.u = dir.x;
      p.v = dir.y;
      p.w = dir.z;
    } else if (kind == 3) {
      float c = (2.0f * rnd(r) - 1.0f) * hz;
      p.x = o.x + a * ex.x + b * ey.x + c * dir.x;
      p.y = o.y + a * ex.y + b * ey.y + c * dir.y;
      p.z = o.z + a * ex.z + b * ey.z + c * dir.z;
      int v0 = voxel(g, p.x, p.y, p.z);
      if (v0 < 0 || rnd(r) * src_rho_max >= rho[v0]) continue;
      float cost = 2.0f * rnd(r) - 1.0f, phi = 6.28318531f * rnd(r), sint = sqrtf(fmaxf(0.0f, 1.0f - cost * cost));
      p.u = sint * cosf(phi);
      p.v = sint * sinf(phi);
      p.w = cost;
    } else {
      p.x = o.x;
      p.y = o.y;
      p.z = o.z;
      float tx = sad * dir.x + a * ex.x + b * ey.x, ty = sad * dir.y + a * ex.y + b * ey.y, tz = sad * dir.z + a * ex.z + b * ey.z;
      float nn = rsqrtf(tx * tx + ty * ty + tz * tz);
      p.u = tx * nn;
      p.v = ty * nn;
      p.w = tz * nn;
    }
    int n = 0;
    if (kind == 2) {  // 點核：光子從 o 沿 dir 出發、在 o 一定作用一次
      p.x = o.x;
      p.y = o.y;
      p.z = o.z;
      p.u = dir.x;
      p.v = dir.y;
      p.w = dir.z;
      photon(p, stack, n, r, g, tb, mat, rho, edep, escale, pcut, lost, true);
    } else {
      if (p.type != T_PHOTON && !enter_grid(g, p)) continue;  // 帶電粒子射源：直接放到網格表面
      if (kind == 1 && ang_sigma > 0.0f && p.type != T_PHOTON) {
        float ax = ang_sigma * gauss(r), ay = ang_sigma * gauss(r);
        float ux = p.u + ax * ex.x + ay * ey.x, uy = p.v + ax * ex.y + ay * ey.y, uz = p.w + ax * ex.z + ay * ey.z;
        float nn = rsqrtf(ux * ux + uy * uy + uz * uz);
        p.u = ux * nn;
        p.v = uy * nn;
        p.w = uz * nn;
      }
      stack[n++] = p;
    }
    while (n > 0) {
      P q = stack[--n];
      if (q.type == T_PHOTON)
        photon(q, stack, n, r, g, tb, mat, rho, edep, escale, pcut, lost);
      else if constexpr (FIELD)
        charged_t<true>(q, stack, n, r, g, tb, mat, rho, edep, escale, ecut, tcut, kcut, smax_geo, frac_e, lost);
      else
        charged(q, stack, n, r, g, tb, mat, rho, edep, escale, ecut, tcut, kcut, smax_geo, frac_e, lost);
    }
  }
}

extern "C" __global__ void run(RUN_PARAMS) { run_body<false>(RUN_ARGS); }
extern "C" __global__ void run_field(RUN_PARAMS) { run_body<true>(RUN_ARGS); }

// ── 臨床射束（跟 OpenTOPAS 引擎同一個射源模型；`engines/topas.py` 的 source_plan）──────────────────────────────
//
// 射束限制裝置座標（BLD，z 朝射源、等中心在原點）：
//   原射源在 z ＝ sad，機頭散射射源在 z ＝ z_ef；位置是高斯（σ），截在 3σ 的圓
//   方向用 Marsaglia 座標 (mx, my)：均勻 ＝ 橢圓錐 (a, b) 內等向；高斯 ＝ mx、my 各自 N(0, m_s) 再截在橢圓
//   方向 ＝ (2·mx·t, 2·my·t, −(1 − 2r²))，t ＝ √(1 − r²)
// 每一小段（state）：旋轉 R（BLD → LPS，列優先）、錐角、歷史數（累積）、其中幾個是機頭散射
// 準直器（device）：葉片沿 x（axis 0）或 y（axis 1）移動；上表面距靶 top、厚度 thick；leaf 的邊界與每一小段的
//   開口（等中心投影值，跟 DICOM 一樣）。光子在 nh 個高度取樣（平的葉端 3 個），被擋的比例 × 厚度 ／ |cos| ＝
//   鎢裡的路徑長，穿透機率 exp(−μ_W·ℓ)。準直器本身的散射不模擬（TOPAS 有）。
// 圓弧葉端（tip_r > 0，物理 mm）：葉端在中心高度最突出，往上下各退 R − √(R² − (h − h_c)²)；葉片位置照 Varian
//   的定義是射源切過圓弧的那條光線的投影 → 中心高度的端點比投影位置再退 R·(√(1 + (p／SAD)²) − 1)；
//   tip_off（物理 mm，正 ＝ 往開口裡伸）是廠商的葉片位置校正跟切線定義的差，從量測的 DLG 定。
#define MAXDEV 6

struct Dev {
  int axis, nleaf, boff, poff;
  float top, thick;
};

// 射源點沿直線穿過準直器的鎢的路徑長（mm，已乘有效密度比）：上中下三個高度取樣被擋的比例 × 厚度／|cos|
__device__ float collimator_path(float px, float py, float pz, float dx, float dy, float dz, float sad, int st,
                                 int ndev, const int *dev_i, const float *dev_f, const float *bounds,
                                 const float *pos) {
  float path = 0.0f;
  for (int d = 0; d < ndev; d++) {
    int axis = dev_i[4 * d], nleaf = dev_i[4 * d + 1], boff = dev_i[4 * d + 2], poff = dev_i[4 * d + 3];
    float top = dev_f[6 * d], thick = dev_f[6 * d + 1], dens = dev_f[6 * d + 2];
    float tip_r = dev_f[6 * d + 3], tip_off = dev_f[6 * d + 5];
    int nh = (int)dev_f[6 * d + 4];
    float depth_c = top + 0.5f * thick;
    int blocked = 0;
    for (int k = 0; k < nh; k++) {
      float hk = thick * (k + 0.5f) / nh;
      float depth = top + hk;  // 距靶
      float z = sad - depth;
      if (z >= pz) continue;  // 在射源上面的那一層：粒子不會經過（射源可以在準直器之間）
      float lam = (pz - z) / (-dz);
      float x = px + lam * dx, y = py + lam * dy;
      float sc = sad / depth;  // 投影到等中心平面
      float xp = x * sc, yp = y * sc;
      float across = axis == 0 ? yp : xp, along = axis == 0 ? xp : yp;
      const float *bd = bounds + boff;
      if (across < bd[0] || across >= bd[nleaf]) continue;  // 準直器的寬度外：沒有鎢
      int lo = 0, hi = nleaf - 1;
      while (lo < hi) {
        int mid = (lo + hi + 1) / 2;
        if (bd[mid] <= across) lo = mid; else hi = mid - 1;
      }
      const float *pp = pos + poff + ((size_t)st * nleaf + lo) * 2;
      if (tip_r <= 0.0f) {
        if (along < pp[0] || along > pp[1]) blocked++;
        continue;
      }
      // 圓弧葉端：在這個高度的物理座標比（投影值 × depth／SAD）
      float a_phys = (axis == 0 ? x : y);
      float t0 = pp[0] / sad, t1 = pp[1] / sad;
      float c0 = pp[0] * depth_c / sad - tip_r * (sqrtf(1.0f + t0 * t0) - 1.0f) + tip_off;
      float c1 = pp[1] * depth_c / sad + tip_r * (sqrtf(1.0f + t1 * t1) - 1.0f) - tip_off;
      float dh = hk - 0.5f * thick;
      float back = tip_r - sqrtf(fmaxf(0.0f, tip_r * tip_r - dh * dh));
      if (a_phys < c0 - back || a_phys > c1 + back) blocked++;
    }
    if (blocked) path += dens * thick * blocked / (float)nh / fabsf(dz);  // dens：有效密度比（葉間漏射、鎢合金）
  }
  return path;
}

// 光子穿過 path（mm）的鎢還活著嗎（亂數只在 path > 0 時抽：沒碰到鎢的歷史亂數序列不變）
__device__ bool survives(Rng &r, float e, float path, const Tab &tb, const float *mu_w) {
  if (path <= 0.0f) return true;
  float f = (logf(e) - tb.lne0) / tb.dlne;
  f = fminf(fmaxf(f, 0.0f), (float)(tb.ne - 1) - 1e-3f);
  int i = (int)f;
  float mu = mu_w[i] + (f - i) * (mu_w[i + 1] - mu_w[i]);
  return rnd(r) < expf(-mu * path);
}

extern "C" __global__ void run_beam(unsigned long long *edep, unsigned int *lost, const unsigned char *mat, const float *rho,
                                    int nx, int ny, int nz, float dx, float dy, float dz, float ox, float oy, float oz,
                                    const float *tab, const float *mumax, const float *rho_ref, const float *mu_w, int nmat,
                                    int ne, float lne0, float dlne, int nstate, const unsigned long long *st_cum,
                                    const int *st_nef, const int *st_nec, const float *st_rot, const float *st_cone,
                                    float iso_x, float iso_y, float iso_z, float sad, float z_ef, float sig_f,
                                    float sig_ef, float m_spread, float z_ec, float sig_ec, const float *ec_e,
                                    const float *ec_cdf, int nec, const float *rad_r, const float *rad_w, int nrad,
                                    int soft_mode, float soft_k, const float *soft_mu, float soft_mumax,
                                    int ndev, const int *dev_i, const float *dev_f, const float *bounds, const float *pos,
                                    const float *spec_e, const float *spec_cdf, int nspec, unsigned long long seed,
                                    unsigned long long h0, unsigned long long nhist, float escale, float pcut, float ecut,
                                    float tcut, float kcut, float smax_geo, float frac_e, unsigned int *absorbed,
                                    int split, int nwg, const float *wg_s, const float *wg_t, float wg_z, float wg_ax,
                                    float wg_ay, const float *mu_wg, const unsigned char *st_wg, float bx, float by,
                                    float bz, float bt, float bang) {
  // split：劑量依來源分四份計分（edep 是 4 × 體素數）：0 原射源經開口、1 機頭散射經開口、2 電子污染、
  // 3 穿過準直器（鎢）的光子 —— 同一次模擬，加起來 ＝ 不分的劑量
  // 物理楔形板（nwg > 1，st_wg[st] ＝ 這一小段有沒有）：射線在楔形板中間平面（距射源 wg_z）的位置投影到等中心平面，
  // 沿 (wg_ax, wg_ay) 的座標 s → 厚度 t(s)（wg_s／wg_t 線性內插、薄端外 0、厚端外照最後一點）→ 路徑 t／|cos|，
  // 能量相依的衰減 mu_wg；楔形板的散射不模擬，電子污染碰到就停
  Tab tb = {tab, mumax, rho_ref, nmat, ne, lne0, dlne};
  unsigned long long nvox = (unsigned long long)nx * ny * nz;
  Geo g = {nx, ny, nz, dx, dy, dz, ox, oy, oz};
  g.bx = bx;
  g.by = by;
  g.bz = bz;
  g.bt = bt;
  g.bang = bang;
  P stack[STACK];
  for (unsigned long long idx = blockIdx.x * (unsigned long long)blockDim.x + threadIdx.x; idx < nhist;
       idx += (unsigned long long)gridDim.x * blockDim.x) {
    unsigned long long h = h0 + idx;
    unsigned long long sm = seed ^ (h * 0xD1B54A32D192ED03ULL);
    Rng r;
    r.s0 = splitmix(sm);
    r.s1 = splitmix(sm);
    // 這個歷史屬於哪一小段（累積歷史數二分搜尋）、是不是機頭散射
    int lo = 0, hi = nstate - 1;
    while (lo < hi) {
      int mid = (lo + hi + 1) / 2;
      if (st_cum[mid] <= idx) lo = mid; else hi = mid - 1;
    }
    int st = lo;
    // 這一小段裡：前 nef 個是機頭散射（光子）、接著 nec 個是電子污染、其餘是原射源
    unsigned long long k = idx - st_cum[st];
    bool ef = k < (unsigned long long)st_nef[st];
    bool ec = !ef && k < (unsigned long long)(st_nef[st] + st_nec[st]);
    int src = ef ? 1 : (ec ? 2 : 0);
    float zs = src == 0 ? sad : (src == 1 ? z_ef : z_ec), sig = src == 0 ? sig_f : (src == 1 ? sig_ef : sig_ec);
    float ca = st_cone[6 * st + 2 * src], cb = st_cone[6 * st + 2 * src + 1];
    // 射源位置
    float gx, gy;
    do {
      gx = sig * gauss(r);
      gy = sig * gauss(r);
    } while (gx * gx + gy * gy > 9.0f * sig * sig && sig > 0.0f);
    if (sig <= 0.0f) gx = gy = 0.0f;
    // 方向（Marsaglia）
    float mx, my;
    for (int it = 0; it < 10000; it++) {
      if (src == 0 && m_spread > 0.0f) {
        mx = m_spread * gauss(r);
        my = m_spread * gauss(r);
      } else {
        mx = (2.0f * rnd(r) - 1.0f) * ca;
        my = (2.0f * rnd(r) - 1.0f) * cb;
      }
      if ((mx * mx) / (ca * ca) + (my * my) / (cb * cb) > 1.0f) continue;
      if (src == 0 && nrad > 0) {
        // 徑向通量（等中心平面的半徑 r ＝ SAD·tanθ；節點之間線性、已正規化到最大 1）：拒絕抽樣
        float q2 = mx * mx + my * my;
        float tn = 2.0f * sqrtf(q2 * fmaxf(0.0f, 1.0f - q2)) / fmaxf(1e-6f, 1.0f - 2.0f * q2);
        float rr = sad * tn, w = rad_w[nrad - 1];
        for (int k = 1; k < nrad; k++) {
          if (rr <= rad_r[k]) {
            float f = (rr - rad_r[k - 1]) / fmaxf(1e-6f, rad_r[k] - rad_r[k - 1]);
            w = rad_w[k - 1] + fmaxf(0.0f, f) * (rad_w[k] - rad_w[k - 1]);
            break;
          }
        }
        if (rnd(r) > w) continue;
      }
      break;
    }
    float r2 = mx * mx + my * my, t = sqrtf(fmaxf(0.0f, 1.0f - r2));
    float bdx = 2.0f * mx * t, bdy = 2.0f * my * t, bdz = -(1.0f - 2.0f * r2);
    if (src == 1) {
      // 機頭散射：錐角裡的方向先當成從 (0, 0, zs) 打到等中心平面的一點 T，再從偏移的出發點 (gx, gy, zs) 瞄準 T
      // —— 每個出發點都往開口發射（單位立體角均勻），哪些被擋由準直器決定（看得到多少射源 → 機頭散射隨射野變化）
      float tt = zs / fmaxf(1e-6f, -bdz);
      float vx = bdx * tt - gx, vy = bdy * tt - gy, vz = -zs;
      float inv = rsqrtf(vx * vx + vy * vy + vz * vz);
      bdx = vx * inv;
      bdy = vy * inv;
      bdz = vz * inv;
    }
    // 能量（電子污染用自己的能譜）
    const float *se = ec ? ec_e : spec_e, *sc = ec ? ec_cdf : spec_cdf;
    int ns = ec ? nec : nspec;
    int a = 0;
    // 離軸能譜軟化（原射源）：等效銅 → 拒絕抽樣 exp(μ_Cu(E)·Δt)／exp(μ_max·Δt)；能量縮放 → 抽完再乘
    float soft_dt = 0.0f, soft_scale = 1.0f;
    if (src == 0 && soft_mode > 0) {
      float rr = sad * sqrtf(bdx * bdx + bdy * bdy) / fmaxf(1e-6f, -bdz);
      if (soft_mode == 1) soft_dt = soft_k * rr / 100.0f;
      else soft_scale = fmaxf(0.1f, 1.0f - soft_k * rr / 100.0f);
    }
    for (int it = 0; it < 256; it++) {
      float xi = rnd(r);
      int lo = 0, hi = ns - 1;
      while (lo < hi) {
        int mid = (lo + hi) / 2;
        if (sc[mid] < xi) lo = mid + 1; else hi = mid;
      }
      a = lo;
      if (soft_dt <= 0.0f || rnd(r) < expf((soft_mu[a] - soft_mumax) * soft_dt)) break;
    }
    float e = se[a] * soft_scale;
    // 光子：鎢的衰減；電子污染：直線上碰到任何鎢就停（電子穿不過幾公分的鎢）—— 關起來的葉片、jaw 下面沒有電子
    float cpath = collimator_path(gx, gy, zs, bdx, bdy, bdz, sad, st, ndev, dev_i, dev_f, bounds, pos);
    float wpath = 0.0f;
    if (nwg > 1 && st_wg[st]) {
      float zw = sad - wg_z;  // 楔形板中間平面的 BLD z
      if (zw < zs) {
        float lam = (zs - zw) / fmaxf(1e-6f, -bdz);
        float sw = ((gx + lam * bdx) * wg_ax + (gy + lam * bdy) * wg_ay) * sad / wg_z;
        if (sw >= wg_s[0]) {
          float t = wg_t[nwg - 1];
          if (sw < wg_s[nwg - 1]) {
            int lo = 0, hi = nwg - 2;
            while (lo < hi) {
              int mid = (lo + hi + 1) / 2;
              if (wg_s[mid] <= sw) lo = mid; else hi = mid - 1;
            }
            float f = (sw - wg_s[lo]) / fmaxf(1e-6f, wg_s[lo + 1] - wg_s[lo]);
            t = wg_t[lo] + f * (wg_t[lo + 1] - wg_t[lo]);
          }
          wpath = t / fmaxf(1e-6f, -bdz);
        }
      }
    }
    bool through = ec ? (cpath <= 0.0f && wpath <= 0.0f)
                      : (survives(r, e, cpath, tb, mu_w) && survives(r, e, wpath, tb, mu_wg));
    if (!through) {
      atomicAdd(absorbed, 1u);
      continue;
    }
    // BLD → LPS
    const float *R = st_rot + 9 * st;
    P p;
    p.x = iso_x + R[0] * gx + R[1] * gy + R[2] * zs;
    p.y = iso_y + R[3] * gx + R[4] * gy + R[5] * zs;
    p.z = iso_z + R[6] * gx + R[7] * gy + R[8] * zs;
    p.u = R[0] * bdx + R[1] * bdy + R[2] * bdz;
    p.v = R[3] * bdx + R[4] * bdy + R[5] * bdz;
    p.w = R[6] * bdx + R[7] * bdy + R[8] * bdz;
    p.e = e;
    p.type = ec ? T_ELECTRON : T_PHOTON;
    if (ec && !enter_grid(g, p)) continue;  // 帶電粒子：直接放到網格表面（射源到網格之間的空氣沒有模擬）
    int comp = ec ? 2 : (cpath > 0.0f ? 3 : src);
    unsigned long long *ed = split ? edep + (unsigned long long)comp * nvox : edep;
    int n = 0;
    stack[n++] = p;
    while (n > 0) {
      P q = stack[--n];
      if (q.type == T_PHOTON)
        photon(q, stack, n, r, g, tb, mat, rho, ed, escale, pcut, lost);
      else if (g.bt > 0.0f)
        charged_t<true>(q, stack, n, r, g, tb, mat, rho, ed, escale, ecut, tcut, kcut, smax_geo, frac_e, lost);
      else
        charged(q, stack, n, r, g, tb, mat, rho, ed, escale, ecut, tcut, kcut, smax_geo, frac_e, lost);
    }
  }
}
