// 子射束（beamlet）的 CCCS 劑量：逆向計畫的劑量影響矩陣。
//
// 一個射束先算一次「單位通量的 TERMA」G(r)（`cccs.cu` 的 terma，通量圖全是 1）；子射束 j 的 TERMA ＝ G(r) × Φ_j(p(r))，
// p 是 r 沿射源投影到等中心平面的位置、Φ_j 是子射束的矩形（邊緣用焦點的高斯模糊：erf）× 離軸強度（常數，Python 先算）。
// 只算接收點清單裡的體素（離子射束中心線 R 以內、在最佳化的結構裡），一個執行緒一個（子射束, 接收點）。
// 其他跟 `cccs.cu` 的 dose 一樣（接收點為主、沿 −m̂ 走、ΔCK）。

__device__ __forceinline__ float nearest3(const float *v, int nx, int ny, int nz, float fi, float fj, float fk) {
  int i = (int)floorf(fi), j = (int)floorf(fj), k = (int)floorf(fk);
  if (i < 0 || j < 0 || k < 0 || i >= nx || j >= ny || k >= nz) return -1.0f;
  return __ldg(&v[((size_t)k * ny + j) * nx + i]);
}

__device__ __forceinline__ float linear3(const float *v, int nx, int ny, int nz, float fi, float fj, float fk) {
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

__device__ __forceinline__ float ck_lookup(const float *ck, int nr, int cone, float r0, float h, float t) {
  float u = log1pf(t / r0) / h;
  int k = (int)u;
  if (k >= nr - 1) return __ldg(&ck[cone * nr + nr - 1]);
  float f = u - k;
  return (1.0f - f) * __ldg(&ck[cone * nr + k]) + f * __ldg(&ck[cone * nr + k + 1]);
}

// 矩形 [x0, x1] × [y0, y1] 用 σ 模糊後在 (x, y) 的值
__device__ __forceinline__ float rect_blur(float x, float y, float x0, float x1, float y0, float y1, float inv_s) {
  float fx = 0.5f * (erff((x1 - x) * inv_s) - erff((x0 - x) * inv_s));
  float fy = 0.5f * (erff((y1 - y) * inv_s) - erff((y0 - y) * inv_s));
  return fx * fy;
}

// rect：每個子射束 5 個 float（x0, x1, y0, y1, 強度係數）；offsets：子射束 j 的接收點在 recv 的 [offsets[j], offsets[j+1])
// out：跟 recv 一樣長（每個接收點一個值）
extern "C" __global__ void beamlet_dose(float *out, const int *recv, const int *offsets, const int *owner, int ntotal,
                                        const float *rect, const float *gterma, const float *rho, int nx, int ny, int nz,
                                        float dx, float dy, float dz, float ox, float oy, float oz, const float *rot,
                                        float ix, float iy, float iz, float sad, float inv_s, int ndir,
                                        const float *dirs, const int *cone, const float *wdir, const float *ck, int nr,
                                        float r0, float h, float s0, float growth, float smax, float tmax, float rmax) {
  for (size_t q = blockIdx.x * (size_t)blockDim.x + threadIdx.x; q < (size_t)ntotal; q += (size_t)gridDim.x * blockDim.x) {
    int j = owner[q];
    const float *R = rect + 5 * j;
    float x0 = R[0], x1 = R[1], y0 = R[2], y1 = R[3], amp = R[4];
    size_t idx = (size_t)recv[q];
    int i = idx % nx, jj = (idx / nx) % ny, k = idx / ((size_t)nx * ny);
    float px = i + 0.5f, py = jj + 0.5f, pz = k + 0.5f;
    float sum = 0.0f;
    for (int a = 0; a < ndir; a++) {
      float mx = -dirs[3 * a] / dx, my = -dirs[3 * a + 1] / dy, mz = -dirs[3 * a + 2] / dz;
      int c = cone[a];
      float s = 0.0f, t = 0.0f, ckp = 0.0f, acc = 0.0f;
      for (int guard = 0; guard < 4096; guard++) {
        float ds = fminf(fmaxf(s0, growth * s), smax);
        float sm = s + 0.5f * ds;
        float fi = px + mx * sm, fj = py + my * sm, fk = pz + mz * sm;
        float r = nearest3(rho, nx, ny, nz, fi, fj, fk);
        if (r < 0.0f) break;
        float tn = t + r * ds;
        float ckn = ck_lookup(ck, nr, c, r0, h, tn);
        // 這一點投影到等中心平面
        float wx = ox + fi * dx - ix, wy = oy + fj * dy - iy, wz = oz + fk * dz - iz;
        float bx = rot[0] * wx + rot[3] * wy + rot[6] * wz;
        float by = rot[1] * wx + rot[4] * wy + rot[7] * wz;
        float bz = rot[2] * wx + rot[5] * wy + rot[8] * wz;
        float mag = sad / fmaxf(sad - bz, 1.0f);
        float phi = rect_blur(bx * mag, by * mag, x0, x1, y0, y1, inv_s);
        if (phi > 1e-5f) acc += phi * linear3(gterma, nx, ny, nz, fi, fj, fk) * (ckn - ckp);
        ckp = ckn;
        t = tn;
        s += ds;
        if (t > tmax || s > rmax) break;
      }
      sum += wdir[a] * acc;
    }
    out[q] = amp * sum;
  }
}
