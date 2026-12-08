// 近接治療的低能光子 Monte Carlo（研究用；說明與限制見 brachy/mc.py）。
//
// 只追光子；電子的能量就地（比釋動能近似 —— Ir-192 的二次電子在水裡射程 < 1 mm，TG-186 認可的作法）。
//   射源：停留點依權重（U·h）抽；每個停留點是一個圓柱活性核心（銥）包在圓柱外殼（不鏽鋼）裡、後面接一段導線，
//         光子在核心裡均勻、方向均勻產生，在核心、外殼、導線裡照實際的截面作用（光電 → 吸收；康普頓 →
//         Klein–Nishina）直到離開射源。
//         停留點沒有方向（種子）→ 每個歷史隨機一個方向。
//   病人：體素（跟 LPS 軸對齊）；Woodcock 追蹤，majorant ＝ max(μ_max(E), 計分率)；每個試探點計
//         E·(μ_en/ρ)／majorant（追跡長度的期望值估計 → 比釋動能），再以 μ／majorant 的機率真的作用。
//   不做雷利散射與螢光（光電的能量就地）；康普頓不含束縛效應的角分佈（總截面是 Geant4 的、含束縛）。
// 計分：每個體素一個 double（atomicAdd）；單位 MeV·cm³/g（÷ 體素體積 cm³ ＝ MeV/g）。
// 空氣比釋動能模式（sk_mode）：不進病人；離開外殼、方向跟軸夾角在 90° ± asin(band) 裡的光子計 E·(μ_en/ρ)_air。

#define ME 0.51099895f

struct Rng {
  unsigned long long s0, s1;
};

__device__ __forceinline__ unsigned long long splitmix(unsigned long long &x) {
  unsigned long long z = (x += 0x9E3779B97F4A7C15ULL);
  z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
  z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
  return z ^ (z >> 31);
}

__device__ __forceinline__ float rnd(Rng &r) {  // (0, 1]
  unsigned long long s0 = r.s0, s1 = r.s1;
  unsigned long long res = ((s0 * 5ULL) << 7 | (s0 * 5ULL) >> 57) * 9ULL;
  s1 ^= s0;
  r.s0 = (s0 << 24 | s0 >> 40) ^ s1 ^ (s1 << 16);
  r.s1 = s1 << 37 | s1 >> 27;
  return ((float)(res >> 40) + 1.0f) * (1.0f / 16777216.0f);
}

struct Tab {
  const float *mu, *pphot, *muen;  // [m * ne + i]：μ/ρ（光電＋康普頓）、光電佔的比例、μ_en/ρ —— (1/mm)/(g/cm³)
  const float *mumax;              // [i]：病人網格裡最大的 μ（1/mm）
  int ne;
  float lne0, dlne;
};

__device__ __forceinline__ float lerp(const float *t, int m, const Tab &tb, float e) {
  float x = (logf(e) - tb.lne0) / tb.dlne;
  int i = min(max((int)floorf(x), 0), tb.ne - 2);
  float f = fminf(fmaxf(x - i, 0.0f), 1.0f);
  const float *row = t + (long long)m * tb.ne;
  return row[i] + f * (row[i + 1] - row[i]);
}

// 方向 d 轉 θ（cosθ ＝ c）、φ：用跟 d 正交的基底（任何方向都穩定）
__device__ void rotate(float &u, float &v, float &w, float c, float phi) {
  float hx = fabsf(u) < 0.9f ? 1.0f : 0.0f, hy = 1.0f - hx;
  float e1x = hy * w, e1y = -hx * w, e1z = hx * v - hy * u;  // h × d
  float n = rsqrtf(e1x * e1x + e1y * e1y + e1z * e1z);
  e1x *= n;
  e1y *= n;
  e1z *= n;
  float e2x = v * e1z - w * e1y, e2y = w * e1x - u * e1z, e2z = u * e1y - v * e1x;
  float s = sqrtf(fmaxf(0.0f, 1.0f - c * c)), cp, sp;
  sincosf(phi, &sp, &cp);
  float nu = c * u + s * (cp * e1x + sp * e2x), nv = c * v + s * (cp * e1y + sp * e2y),
        nw = c * w + s * (cp * e1z + sp * e2z);
  n = rsqrtf(nu * nu + nv * nv + nw * nw);
  u = nu * n;
  v = nv * n;
  w = nw * n;
}

// Klein–Nishina（Butcher & Messel 的抽樣）：回散射後的能量，方向就地轉
__device__ float compton(float e, float &u, float &v, float &w, Rng &r) {
  float k = e / ME, eps0 = 1.0f / (1.0f + 2.0f * k), eps0sq = eps0 * eps0;
  float a1 = -logf(eps0), a2 = a1 + 0.5f * (1.0f - eps0sq);
  float eps, epssq, onecost, sint2, g;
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
    g = 1.0f - eps * sint2 / (1.0f + epssq);
  } while (g < rnd(r));
  rotate(u, v, w, fminf(1.0f, fmaxf(-1.0f, 1.0f - onecost)), 6.28318531f * rnd(r));
  return eps * e;
}

// 射線 p ＋ t·d 跟圓柱（軸 z、半徑 R、z0 ≤ z ≤ z1）的交集區間
__device__ bool cyl(float px, float py, float pz, float dx, float dy, float dz, float R, float z0, float z1, float &tin,
                    float &tout) {
  float a = dx * dx + dy * dy, b = px * dx + py * dy, c = px * px + py * py - R * R;
  float t0 = -1e30f, t1 = 1e30f;
  if (a < 1e-12f) {
    if (c > 0.0f) return false;
  } else {
    float disc = b * b - a * c;
    if (disc < 0.0f) return false;
    float s = sqrtf(disc);
    t0 = (-b - s) / a;
    t1 = (-b + s) / a;
  }
  if (fabsf(dz) < 1e-12f) {
    if (pz < z0 || pz > z1) return false;
  } else {
    float ta = (z0 - pz) / dz, tb = (z1 - pz) / dz;
    if (ta > tb) {
      float t = ta;
      ta = tb;
      tb = t;
    }
    t0 = fmaxf(t0, ta);
    t1 = fminf(t1, tb);
  }
  if (t0 > t1) return false;
  tin = t0;
  tout = t1;
  return true;
}

struct Capsule {
  float rc, zc0, zc1, rs, zs0, zs1, rb, lb, dc, ds;  // 半徑、z 範圍（mm）、導線（半徑、長；長 0 ＝ 沒有）、密度（g/cm³）
  int mc, ms;                                         // 核心、外殼（＝ 導線）的材質
};

__device__ __forceinline__ int region(const Capsule &s, float x, float y, float z) {
  float r2 = x * x + y * y;
  if (r2 < s.rc * s.rc && z > s.zc0 && z < s.zc1) return 0;
  if (r2 < s.rs * s.rs && z > s.zs0 && z < s.zs1) return 1;
  if (s.lb > 0.0f && r2 < s.rb * s.rb && z > s.zs0 - s.lb && z <= s.zs0) return 1;  // 導線接在外殼的 −z 端
  return 2;
}

// 沿射線下一個圓柱邊界（核心、外殼、導線的進出點裡最近的正值）
__device__ float next_boundary(const Capsule &s, float x, float y, float z, float u, float v, float w) {
  float t = 1e30f, tin, tout;
  if (cyl(x, y, z, u, v, w, s.rc, s.zc0, s.zc1, tin, tout)) {
    if (tin > 1e-6f) t = fminf(t, tin);
    if (tout > 1e-6f) t = fminf(t, tout);
  }
  if (cyl(x, y, z, u, v, w, s.rs, s.zs0, s.zs1, tin, tout)) {
    if (tin > 1e-6f) t = fminf(t, tin);
    if (tout > 1e-6f) t = fminf(t, tout);
  }
  if (s.lb > 0.0f && cyl(x, y, z, u, v, w, s.rb, s.zs0 - s.lb, s.zs0, tin, tout)) {
    if (tin > 1e-6f) t = fminf(t, tin);
    if (tout > 1e-6f) t = fminf(t, tout);
  }
  return t;
}

// 射源裡的輸運（局部座標，軸 z）：回 true ＝ 離開外殼（位置、方向、能量更新）
__device__ bool in_source(const Capsule &s, const Tab &tb, float ecut, float &x, float &y, float &z, float &u,
                          float &v, float &w, float &e, Rng &r) {
  for (int guard = 0; guard < 1000; ++guard) {
    int reg = region(s, x, y, z);
    float tb_ = next_boundary(s, x, y, z, u, v, w);
    if (reg == 2) {
      // 外面：往導線去（射源後面、20 mm 內）就跳過去（中間那一小段組織不作用 —— 很少、很短）；不然離開射源
      if (tb_ > 20.0f) return true;
      x += u * (tb_ + 1e-5f);
      y += v * (tb_ + 1e-5f);
      z += w * (tb_ + 1e-5f);
      continue;
    }
    if (tb_ >= 1e29f) tb_ = 0.0f;  // 數值邊界：當作已經在邊上
    int m = reg == 0 ? s.mc : s.ms;
    float mu = lerp(tb.mu, m, tb, e) * (reg == 0 ? s.dc : s.ds);
    float d = -logf(rnd(r)) / mu;
    if (d >= tb_) {
      d = tb_ + 1e-5f;
      x += u * d;
      y += v * d;
      z += w * d;
      continue;
    }
    x += u * d;
    y += v * d;
    z += w * d;
    if (rnd(r) < lerp(tb.pphot, m, tb, e)) return false;  // 光電：在射源裡吸收
    e = compton(e, u, v, w, r);
    if (e < ecut) return false;
  }
  return false;
}

extern "C" __global__ void brachy(double *acc, const unsigned char *mat, const float *rho, int nx, int ny, int nz,
                                  float sx, float sy, float sz, float ox, float oy, float oz, const float *mu,
                                  const float *pphot, const float *muen, const float *mumax, int ne, float lne0,
                                  float dlne, float rate_min, const float *dw, const float *dw_cdf, int ndw,
                                  const float *spec_e, const float *spec_cdf, int nspec, float rc, float zc0, float zc1,
                                  float rs, float zs0, float zs1, float rcab, float lcab, float dcore, float dshell, int mcore, int mshell, int score_water, int water,
                                  float ecut, unsigned long long seed, unsigned long long h0, long long nhist,
                                  int sk_mode, int air, float band, double *sk_acc) {
  Tab tb = {mu, pphot, muen, mumax, ne, lne0, dlne};
  Capsule s = {rc, zc0, zc1, rs, zs0, zs1, rcab, lcab, dcore, dshell, mcore, mshell};
  for (long long idx = blockIdx.x * (long long)blockDim.x + threadIdx.x; idx < nhist;
       idx += (long long)gridDim.x * blockDim.x) {
    unsigned long long h = h0 + (unsigned long long)idx;
    unsigned long long sm = seed ^ (h * 0xD1B54A32D192ED03ULL);
    Rng r;
    r.s0 = splitmix(sm);
    r.s1 = splitmix(sm);
    // 停留點與能量
    float xi = rnd(r);
    int lo = 0, hi = ndw - 1;
    while (lo < hi) {
      int mid = (lo + hi) / 2;
      if (dw_cdf[mid] < xi) lo = mid + 1; else hi = mid;
    }
    const float *q = dw + 6 * lo;
    xi = rnd(r);
    int a = 0, b = nspec - 1;
    while (a < b) {
      int mid = (a + b) / 2;
      if (spec_cdf[mid] < xi) a = mid + 1; else b = mid;
    }
    float e = spec_e[a];
    // 核心裡均勻、方向均勻（局部座標）
    float rr = rc * sqrtf(rnd(r)), ph = 6.28318531f * rnd(r), sp, cp;
    sincosf(ph, &sp, &cp);
    float x = rr * cp, y = rr * sp, z = zc0 + (zc1 - zc0) * rnd(r);
    float w = 2.0f * rnd(r) - 1.0f, st = sqrtf(fmaxf(0.0f, 1.0f - w * w));
    sincosf(6.28318531f * rnd(r), &sp, &cp);
    float u = st * cp, v = st * sp;
    if (!in_source(s, tb, ecut, x, y, z, u, v, w, e, r)) continue;
    if (sk_mode) {
      if (fabsf(w) < band) atomicAdd(sk_acc, (double)(e * lerp(tb.muen, air, tb, e)));
      continue;
    }
    // 局部 → 病人：軸 a；沒有方向 → 隨機
    float ax = q[3], ay = q[4], az = q[5];
    if (ax == 0.0f && ay == 0.0f && az == 0.0f) {
      az = 2.0f * rnd(r) - 1.0f;
      float t = sqrtf(fmaxf(0.0f, 1.0f - az * az));
      sincosf(6.28318531f * rnd(r), &sp, &cp);
      ax = t * cp;
      ay = t * sp;
    }
    float hx = fabsf(ax) < 0.9f ? 1.0f : 0.0f, hy = 1.0f - hx;
    float e1x = hy * az, e1y = -hx * az, e1z = hx * ay - hy * ax;
    float n = rsqrtf(e1x * e1x + e1y * e1y + e1z * e1z);
    e1x *= n;
    e1y *= n;
    e1z *= n;
    float e2x = ay * e1z - az * e1y, e2y = az * e1x - ax * e1z, e2z = ax * e1y - ay * e1x;
    float px = q[0] + x * e1x + y * e2x + z * ax, py = q[1] + x * e1y + y * e2y + z * ay,
          pz = q[2] + x * e1z + y * e2z + z * az;
    float du = u * e1x + v * e2x + w * ax, dv = u * e1y + v * e2y + w * ay, dwz = u * e1z + v * e2z + w * az;
    // 病人裡：Woodcock ＋ 追跡長度的期望值計分
    for (int guard = 0; guard < 100000; ++guard) {
      int i = (int)floorf((px - ox) / sx), j = (int)floorf((py - oy) / sy), k = (int)floorf((pz - oz) / sz);
      if (i < 0 || j < 0 || k < 0 || i >= nx || j >= ny || k >= nz) break;
      long long vx = ((long long)k * ny + j) * nx + i;
      int m = mat[vx];
      if (e < ecut) {
        atomicAdd(acc + vx, (double)(e / fmaxf(rho[vx], 1e-6f)));
        break;
      }
      float R = fmaxf(lerp(tb.mumax, 0, tb, e), rate_min);
      float d = -logf(rnd(r)) / R;
      px += du * d;
      py += dv * d;
      pz += dwz * d;
      i = (int)floorf((px - ox) / sx);
      j = (int)floorf((py - oy) / sy);
      k = (int)floorf((pz - oz) / sz);
      if (i < 0 || j < 0 || k < 0 || i >= nx || j >= ny || k >= nz) break;
      vx = ((long long)k * ny + j) * nx + i;
      m = mat[vx];
      float dens = rho[vx];
      float en = lerp(tb.muen, score_water ? water : m, tb, e);  // μ_en/ρ：(1/mm)/(g/cm³)
      atomicAdd(acc + vx, (double)(e * en / R));
      float mux = lerp(tb.mu, m, tb, e) * dens;
      if (rnd(r) * R >= mux) continue;  // 虛擬碰撞
      if (rnd(r) < lerp(tb.pphot, m, tb, e)) break;  // 光電：吸收（比釋動能已經算進去）
      e = compton(e, du, dv, dwz, r);
    }
  }
}
