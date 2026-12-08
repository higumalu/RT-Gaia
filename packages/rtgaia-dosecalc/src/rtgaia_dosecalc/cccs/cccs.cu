// GPU collapsed cone convolution／superposition（CCCS）。
//
// terma：每個體素一條射線往射源追（材質 × 密度 × 每條能譜線的 μ/ρ），TERMA ＝ 通量(投影點) × (SAD／d)²
//        × Σ_E f_E · E · μ/ρ(E, 這個體素的材質) · e^{−τ_E}。通量圖在等中心平面（射束限制裝置座標，跟 DICOM 同定義）。
// dose ：接收點為主（receiver-based）：每個接收體素、每個圓錐方向，沿 −m̂（往能量釋出的地方）走，
//        D ＋＝ T(釋出點) × [CK_i(t + ρΔs) − CK_i(t)] × w_dir，t 是水的等效距離（Σ ρ·Δs）。
//        步伐從 s0 開始、越遠越大（核遠處平滑）；TERMA 三線性內插、密度取最近的體素。
// 數值：FP32；同一個輸入結果逐位元相同（沒有原子加法）。

#define MAXE 32

__device__ __forceinline__ float sample_nearest(const float *v, int nx, int ny, int nz, float fi, float fj, float fk) {
  int i = (int)floorf(fi), j = (int)floorf(fj), k = (int)floorf(fk);
  if (i < 0 || j < 0 || k < 0 || i >= nx || j >= ny || k >= nz) return -1.0f;
  return __ldg(&v[((size_t)k * ny + j) * nx + i]);
}

// 三線性（中心座標：fi ＝ i 是第 i 個體素的中心）；網格外 0
__device__ __forceinline__ float sample_linear(const float *v, int nx, int ny, int nz, float fi, float fj, float fk) {
  fi -= 0.5f;
  fj -= 0.5f;
  fk -= 0.5f;
  int i0 = (int)floorf(fi), j0 = (int)floorf(fj), k0 = (int)floorf(fk);
  float a = fi - i0, b = fj - j0, c = fk - k0;
  float out = 0.0f;
  #pragma unroll
  for (int dk = 0; dk < 2; dk++) {
    int k = k0 + dk;
    if (k < 0 || k >= nz) continue;
    float wk = dk ? c : 1.0f - c;
    #pragma unroll
    for (int dj = 0; dj < 2; dj++) {
      int j = j0 + dj;
      if (j < 0 || j >= ny) continue;
      float wj = dj ? b : 1.0f - b;
      #pragma unroll
      for (int di = 0; di < 2; di++) {
        int i = i0 + di;
        if (i < 0 || i >= nx) continue;
        float wi = di ? a : 1.0f - a;
        out += wk * wj * wi * __ldg(&v[((size_t)k * ny + j) * nx + i]);
      }
    }
  }
  return out;
}

__device__ __forceinline__ float fluence_at(const float *f, int fnx, int fny, float fx0, float fy0, float fd, float x, float y) {
  float u = (x - fx0) / fd, v = (y - fy0) / fd;
  int i0 = (int)floorf(u), j0 = (int)floorf(v);
  if (i0 < 0 || j0 < 0 || i0 + 1 >= fnx || j0 + 1 >= fny) return 0.0f;
  float a = u - i0, b = v - j0;
  const float *r0 = f + (size_t)j0 * fnx, *r1 = r0 + fnx;
  return (1 - b) * ((1 - a) * __ldg(&r0[i0]) + a * __ldg(&r0[i0 + 1])) + b * ((1 - a) * __ldg(&r1[i0]) + a * __ldg(&r1[i0 + 1]));
}

// rot：BLD → LPS（列優先 3×3）；src：射源 LPS；iso：等中心 LPS
extern "C" __global__ void terma(float *out, float *raddepth, const unsigned char *mat, const float *rho, int nx, int ny,
                                 int nz, float dx, float dy, float dz, float ox, float oy, float oz, const float *rot,
                                 float sx, float sy, float sz, float ix, float iy, float iz, float sad, const float *flu,
                                 int fnx, int fny, float fx0, float fy0, float fd, int ne, const float *e_mev,
                                 const float *f_e, const float *mu_rho, float step, float rho_air) {
  size_t n = (size_t)nx * ny * nz;
  for (size_t idx = blockIdx.x * (size_t)blockDim.x + threadIdx.x; idx < n; idx += (size_t)gridDim.x * blockDim.x) {
    int i = idx % nx, j = (idx / nx) % ny, k = idx / ((size_t)nx * ny);
    float x = ox + (i + 0.5f) * dx, y = oy + (j + 0.5f) * dy, z = oz + (k + 0.5f) * dz;
    // 通量是體素裡的平均（3 × 3 × 3 個點投影到等中心平面）：只取中心的話，比體素窄幾倍的開口邊緣會被當成全開
    // （5 mm 網格上 1 cm 射野的 TERMA 多 14%）。BLD 座標：v ＝ Rᵀ (x − iso)
    float F = 0.0f, bz0 = 0.0f;
    for (int a = -1; a <= 1; a++)
      for (int b2 = -1; b2 <= 1; b2++)
        for (int c = -1; c <= 1; c++) {
          float qx = x + a * dx / 3.0f - ix, qy = y + b2 * dy / 3.0f - iy, qz = z + c * dz / 3.0f - iz;
          float bx = rot[0] * qx + rot[3] * qy + rot[6] * qz;
          float by = rot[1] * qx + rot[4] * qy + rot[7] * qz;
          float bz = rot[2] * qx + rot[5] * qy + rot[8] * qz;
          if (a == 0 && b2 == 0 && c == 0) bz0 = bz;
          if (sad - bz < 1.0f) continue;
          float mag = sad / (sad - bz);
          F += fluence_at(flu, fnx, fny, fx0, fy0, fd, bx * mag, by * mag);
        }
    F /= 27.0f;
    if (F <= 0.0f || sad - bz0 < 1.0f) continue;
    float ux = sx - x, uy = sy - y, uz = sz - z;
    float d = sqrtf(ux * ux + uy * uy + uz * uz);
    ux /= d;
    uy /= d;
    uz /= d;
    float tau[MAXE];
    for (int e = 0; e < ne; e++) tau[e] = 0.0f;
    float rd = 0.0f;
    // 往射源走到網格外（每步取中點的體素）
    float px = (x - ox) / dx, py = (y - oy) / dy, pz = (z - oz) / dz;
    float sxi = ux * step / dx, syi = uy * step / dy, szi = uz * step / dz;
    // 第一步只走半步：體素中心到它的邊界之前的路徑屬於自己
    float hx = px + 0.25f * sxi, hy = py + 0.25f * syi, hz = pz + 0.25f * szi;
    {
      int ci = (int)floorf(hx), cj = (int)floorf(hy), ck = (int)floorf(hz);
      if (ci >= 0 && cj >= 0 && ck >= 0 && ci < nx && cj < ny && ck < nz) {
        size_t v = ((size_t)ck * ny + cj) * nx + ci;
        float r = rho[v];
        int m = mat[v];
        rd += r * 0.5f * step;
        for (int e = 0; e < ne; e++) tau[e] += __ldg(&mu_rho[m * ne + e]) * r * 0.5f * step;
      }
    }
    float cx = px + 0.5f * sxi, cy = py + 0.5f * syi, cz = pz + 0.5f * szi;
    for (int guard = 0; guard < 100000; guard++) {
      float mx = cx + 0.5f * sxi, my = cy + 0.5f * syi, mz = cz + 0.5f * szi;
      int ci = (int)floorf(mx), cj = (int)floorf(my), ck = (int)floorf(mz);
      if (ci < 0 || cj < 0 || ck < 0 || ci >= nx || cj >= ny || ck >= nz) break;
      size_t v = ((size_t)ck * ny + cj) * nx + ci;
      float r = rho[v];
      if (r > rho_air) {
        int m = mat[v];
        rd += r * step;
        for (int e = 0; e < ne; e++) tau[e] += __ldg(&mu_rho[m * ne + e]) * r * step;
      }
      cx += sxi;
      cy += syi;
      cz += szi;
    }
    int m0 = mat[idx];
    float t = 0.0f;
    for (int e = 0; e < ne; e++) t += f_e[e] * e_mev[e] * __ldg(&mu_rho[m0 * ne + e]) * expf(-tau[e]);
    float inv = sad / d;
    out[idx] += F * inv * inv * t;
    if (raddepth != nullptr) raddepth[idx] = rd;
  }
}

// 累積核查表：t（mm 水）→ CK_i(t)；t_k ＝ r0(e^{kh} − 1)
__device__ __forceinline__ float ck_at(const float *ck, int nr, int cone, float r0, float h, float t) {
  float u = log1pf(t / r0) / h;
  int k = (int)u;
  if (k >= nr - 1) return __ldg(&ck[cone * nr + nr - 1]);
  float f = u - k;
  return (1.0f - f) * __ldg(&ck[cone * nr + k]) + f * __ldg(&ck[cone * nr + k + 1]);
}

// dirs：每個方向 3 個 float（能量傳遞方向 m̂，LPS 單位向量）；cone：這個方向屬於哪個圓錐；wdir：這個方向分到圓錐的比例
// receivers：接收體素的索引（nrec 個）；nullptr ＝ 整個網格
extern "C" __global__ void dose(float *out, const float *terma, const float *rho, int nx, int ny, int nz, float dx,
                                float dy, float dz, int ndir, const float *dirs, const int *cone, const float *wdir,
                                const float *ck, int nr, float r0, float h, float s0, float growth, float smax,
                                float tmax, float rho_air, const int *receivers, int nrec, float near) {
  size_t n = receivers != nullptr ? (size_t)nrec : (size_t)nx * ny * nz;
  for (size_t q = blockIdx.x * (size_t)blockDim.x + threadIdx.x; q < n; q += (size_t)gridDim.x * blockDim.x) {
    size_t idx = receivers != nullptr ? (size_t)receivers[q] : q;
    int i = idx % nx, j = (idx / nx) % ny, k = idx / ((size_t)nx * ny);
    if (rho[idx] < rho_air) continue;
    float px = i + 0.5f, py = j + 0.5f, pz = k + 0.5f;
    float sum = 0.0f;
    for (int a = 0; a < ndir; a++) {
      float mx = -dirs[3 * a] / dx, my = -dirs[3 * a + 1] / dy, mz = -dirs[3 * a + 2] / dz;  // 往釋出點，索引／mm
      int c = cone[a];
      float s = 0.0f, t = 0.0f, ck_prev = 0.0f, acc = 0.0f;
      for (int guard = 0; guard < 4096; guard++) {
        float ds = fminf(fmaxf(s0, growth * s), smax);
        float sm = s + 0.5f * ds;
        float fi = px + mx * sm, fj = py + my * sm, fk = pz + mz * sm;
        float r = sample_nearest(rho, nx, ny, nz, fi, fj, fk);
        if (r < 0.0f) break;  // 網格外
        float tn = t + r * ds;
        float ckn = ck_at(ck, nr, c, r0, h, tn);
        // 接收點附近（`near` mm 以內）取體素本身的 TERMA（已經是體素平均）：三線性內插會把射野邊緣再抹開一個體素
        float T = sm < near ? sample_nearest(terma, nx, ny, nz, fi, fj, fk) : sample_linear(terma, nx, ny, nz, fi, fj, fk);
        acc += T * (ckn - ck_prev);
        ck_prev = ckn;
        t = tn;
        s += ds;
        if (t > tmax) break;
      }
      sum += wdir[a] * acc;
    }
    out[receivers != nullptr ? q : idx] += sum;
  }
}
