// BNCT 的參考 Monte Carlo：Geant4 中子＋光子耦合輸運、熱中子散射 S(α,β)、體素假體、圓盤射源 —— 四個劑量分量。
//
// 在 OpenTOPAS 的官方映像裡編譯、執行（Geant4 11.4.2、G4NDL 4.7.1）。物理：
//   thermal on   QGSP_BIC_HPT（HP 中子 ＋ G4ThermalNeutrons：4 eV 以下的 H 用 S(α,β)；EM option 4）
//   thermal off  QGSP_BIC_HP_EMZ（4 eV 以下當自由氣體：只供變異測試，量 S(α,β) 的效應）
//   兩者都拿掉放射性衰變（照射當下的劑量）。
// 熱散射只套在名字是 TS_H_of_Water 的元素：材質裡的 H 一律用這個元素（組織也用水的 S(α,β)，跟臨床 TPS 同一種近似）。
//
// 輸入（stdin，一行一項）：
//   grid <nx> <ny> <nz> <dx> <dy> <dz>        mm；假體的角在原點，體素 (i,j,k) 的中心在 ((i+½)dx, (j+½)dy, (k+½)dz)
//   material <名稱> <密度 g/cm3> <kerma 組> <元素數> <符號> <質量分率> ...
//        符號 B10 ＝ 純 ¹⁰B；元素數 0 ＝ 真空；kerma 組 ＝ kerma 表的第幾組（同組成的材質共用一組）
//   voxels <路徑>                              uint16，(nz, ny, nx) C 順序，值 ＝ material 的順序（從 0）
//   kerma <路徑> <組數> <能量點數> <Emin MeV> <Emax MeV>
//        float64，(3 × 組數, 能量點數)：每組三列 —— 硼（每 ppm ¹⁰B）、氮、其他中子（快中子）的 kerma 係數，
//        Gy·cm²；能量是對數等距的格點。由 G4NDL 的截面算（Python 端，見 kerma.py）
//   source <路徑>                              射源描述（見 ReadSource）
//   thermal <on|off>
//   world <air|vacuum> <半邊長 mm>             世界以原點為中心；射源要在世界裡
//   cut <mm>
//   run <每批歷史數> <批數> <執行緒> <種子>
//   output <目錄>
//
// 計分（每個體素，全部歷史的總和；陣列都是 float64、(nz, ny, nx) C 順序）：
//   kerma 法（track-length）：中子每一步 Σ 步長 × k(E 前)，E 是這一步開始的動能（中子沿步不損失能量）
//     q0 硼（每 ppm）、q1 氮、q2 快中子    單位 mm·Gy·cm²：÷ 10 ÷ 體素體積 cm³ → Gy
//     q4 熱（< 0.5 eV）、q5 超熱（0.5 eV–10 keV）、q6 快（> 10 keV）通量    單位 mm：÷ 10 ÷ 體積 → 每 cm²
//   直接沉積：每個軌跡帶「來源標記」——中子反應產生的帶電粒子依反應分（¹⁰B(n,α)、¹⁴N(n,p)、其他），γ 與它的電子
//     一律算光子，子代繼承母代的標記
//     q3 光子沉積（MeV；正式的光子劑量）
//     dir_b、dir_n、dir_f   硼、氮、其他中子反應的沉積（MeV；跟 kerma 法互相驗證，要輸運時放進硼才有 dir_b）
//     cnt_b、cnt_n          ¹⁰B(n,α)、¹⁴N(n,p) 的反應次數（碰撞估計，跟 track-length 的反應率互驗）
//   q<k>_s.f64、q<k>_s2.f64   每批總和的總和與平方和（批次不確定度）
//   summary.json   版本、物理、材質、能量去向（每批）、全域反應次數、計時
//
// 能量去向（每個歷史加總，MeV）：入射動能 ＝ 假體內沉積 ＋ 離開世界的動能（依粒子）＋ 質量變化（核反應 Q、
// 熱散射從介質拿到的能量，由每一步的動能差 − 沉積 − 二次粒子動能算出）＋ 世界（空氣）裡的沉積 ＋ 被殺掉時的動能。
#include <G4Box.hh>
#include <G4Element.hh>
#include <G4Event.hh>
#include <G4Gamma.hh>
#include <G4Isotope.hh>
#include <G4LogicalVolume.hh>
#include <G4Material.hh>
#include <G4Neutron.hh>
#include <G4NistManager.hh>
#include <G4PVParameterised.hh>
#include <G4PVPlacement.hh>
#include <G4ParticleGun.hh>
#include <G4PhantomParameterisation.hh>
#include <G4PhysListFactory.hh>
#include <G4RunManagerFactory.hh>
#include <G4Step.hh>
#include <G4SystemOfUnits.hh>
#include <G4Track.hh>
#include <G4UserSteppingAction.hh>
#include <G4VModularPhysicsList.hh>
#include <G4VProcess.hh>
#include <G4VUserActionInitialization.hh>
#include <G4VUserDetectorConstruction.hh>
#include <G4VUserPrimaryGeneratorAction.hh>
#include <G4VUserTrackInformation.hh>
#include <G4Version.hh>
#include <Randomize.hh>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

namespace {

void AtomicAdd(double* p, double v) {
  auto* u = reinterpret_cast<unsigned long long*>(p);
  unsigned long long old = __atomic_load_n(u, __ATOMIC_RELAXED), nw;
  do {
    double d;
    std::memcpy(&d, &old, 8);
    d += v;
    std::memcpy(&nw, &d, 8);
  } while (!__atomic_compare_exchange_n(u, &old, nw, true, __ATOMIC_RELAXED, __ATOMIC_RELAXED));
}

void Fail(const std::string& why) {
  std::cerr << "g4bnct: " << why << "\n";
  std::exit(2);
}

struct MaterialSpec {
  std::string name;
  double density = 0;
  int krow = 0;
  std::vector<std::pair<std::string, double>> fractions;
};

struct Component {
  int pdg = 2112;
  double prob = 0;
  std::vector<double> eEdges, eCdf, muEdges, muCdf;
};

struct Config {
  int nx = 1, ny = 1, nz = 1;
  double dx = 1, dy = 1, dz = 1;  // mm
  std::vector<MaterialSpec> mats;
  std::string voxelPath, kermaPath, sourcePath, output = ".", world = "air";
  int kermaN = 0, kermaSets = 0;
  double kermaEmin = 1e-11, kermaEmax = 20;
  double worldHalf = 1000, cut = 0.5;
  bool thermal = true;
  long perBatch = 1000;
  int batches = 10, threads = 1;
  long seed = 1;
  // 射源
  double cx = 0, cy = 0, cz = 0, ux = 0, uy = 0, uz = 1, radius = 0;
  std::vector<Component> comps;
};

// 來源標記
enum Tag { T_NEUTRON = 0, T_BORON = 1, T_NITROGEN = 2, T_FAST = 3, T_PHOTON = 4 };

// 每個體素的量：kerma 法的三個分量、光子沉積、三個能群的通量
enum Q { Q_B, Q_N, Q_F, Q_G, Q_TH, Q_EP, Q_FA, Q_COUNT };

enum Budget { B_INCIDENT, B_DEPOSIT, B_OUT_NEUTRON, B_OUT_GAMMA, B_OUT_OTHER, B_Q, B_WORLD, B_KILLED, B_N };
const char* kBudgetNames[B_N] = {"incident", "deposit", "out_neutron", "out_gamma", "out_other", "q",
                                 "world_deposit", "killed"};
constexpr double kThermalMax = 0.5e-6, kEpiMax = 10e-3;  // MeV

Config gCfg;
size_t gNVox = 0;
std::vector<double> gBatch[Q_COUNT], gSum[Q_COUNT], gSum2[Q_COUNT];
std::vector<double> gDirB, gDirN, gDirF, gCntB, gCntN;
std::vector<uint16_t> gIdx;
std::vector<int> gKrow;  // 材質 → kerma 組
std::vector<double> gKerma;  // (3 × 材質數, kermaN)
double gLnEmin = 0, gDln = 1;
double gBudget[B_N];
double gCountH = 0, gCountB = 0, gCountN = 0;
std::vector<std::vector<double>> gBudgetBatches;
const G4VPhysicalVolume* gVoxelPV = nullptr;

class TagInfo : public G4VUserTrackInformation {
 public:
  explicit TagInfo(int t) : tag(t) {}
  int tag;
};

// kerma 係數：對數格子上 log–log 內插；最低點以下用第一段的斜率外推（1/v 的截面在熱區照常延伸）
double Kerma(int row, double e) {
  const double* r = &gKerma[static_cast<size_t>(row) * gCfg.kermaN];
  const int n = gCfg.kermaN;
  const double f = (std::log(e) - gLnEmin) / gDln;
  int i = static_cast<int>(std::floor(f));
  if (i >= n - 1) return r[n - 1];
  if (i < 0) i = 0;
  const double a = r[i], b = r[i + 1], w = f - i;
  if (a > 0 && b > 0) return a * std::exp(w * std::log(b / a));
  if (f < 0) return a;
  return a + w * (b - a);
}

G4Element* ThermalHydrogen() {
  static G4Element* el = nullptr;
  if (el != nullptr) return el;
  const auto* h = G4NistManager::Instance()->FindOrBuildElement("H");
  el = new G4Element("TS_H_of_Water", "H_TS", static_cast<G4int>(h->GetNumberOfIsotopes()));
  for (size_t k = 0; k < h->GetNumberOfIsotopes(); ++k)
    el->AddIsotope(const_cast<G4Isotope*>(h->GetIsotope(static_cast<G4int>(k))), h->GetRelativeAbundanceVector()[k]);
  return el;
}

G4Element* Boron10() {
  static G4Element* el = nullptr;
  if (el != nullptr) return el;
  auto* iso = new G4Isotope("B10_iso", 5, 10, 10.0129370 * g / mole);
  el = new G4Element("B10", "B10", 1);
  el->AddIsotope(iso, 1.0);
  return el;
}

class Detector : public G4VUserDetectorConstruction {
 public:
  G4VPhysicalVolume* Construct() override {
    auto nist = G4NistManager::Instance();
    std::vector<G4Material*> mats;
    for (const auto& s : gCfg.mats) {
      if (s.fractions.empty()) {
        mats.push_back(nist->FindOrBuildMaterial("G4_Galactic"));
        continue;
      }
      auto* m = new G4Material(s.name, s.density * g / cm3, static_cast<int>(s.fractions.size()));
      for (const auto& [sym, w] : s.fractions) {
        G4Element* el = nullptr;
        if (sym == "H") el = ThermalHydrogen();
        else if (sym == "B10") el = Boron10();
        else el = nist->FindOrBuildElement(sym);
        if (el == nullptr) Fail("沒有元素 " + sym);
        m->AddElement(el, w);
      }
      mats.push_back(m);
    }
    fMats = mats;
    const double W = gCfg.worldHalf * mm;
    auto* wmat = nist->FindOrBuildMaterial(gCfg.world == "vacuum" ? "G4_Galactic" : "G4_AIR");
    auto* world = new G4LogicalVolume(new G4Box("world", W, W, W), wmat, "world");
    auto* worldPV = new G4PVPlacement(nullptr, {}, world, "world", nullptr, false, 0);
    const double hx = gCfg.nx * gCfg.dx / 2 * mm, hy = gCfg.ny * gCfg.dy / 2 * mm, hz = gCfg.nz * gCfg.dz / 2 * mm;
    if (2 * hx > W || 2 * hy > W || 2 * hz > W) Fail("世界太小，包不住假體");
    auto* cont = new G4LogicalVolume(new G4Box("phantom", hx, hy, hz), mats[0], "phantom");
    auto* contPV = new G4PVPlacement(nullptr, {hx, hy, hz}, cont, "phantom", world, false, 0);
    gIdx.resize(gNVox);
    std::vector<size_t> idx(gNVox);
    std::ifstream in(gCfg.voxelPath, std::ios::binary);
    in.read(reinterpret_cast<char*>(gIdx.data()), static_cast<std::streamsize>(gNVox * sizeof(uint16_t)));
    if (!in) Fail("讀不到 voxels 檔（大小不對？）");
    for (size_t i = 0; i < gNVox; ++i) {
      if (gIdx[i] >= mats.size()) Fail("voxels 的材質編號超出範圍");
      idx[i] = gIdx[i];
    }
    fIdx = idx;
    auto* param = new G4PhantomParameterisation();
    param->SetVoxelDimensions(gCfg.dx / 2 * mm, gCfg.dy / 2 * mm, gCfg.dz / 2 * mm);
    param->SetNoVoxels(gCfg.nx, gCfg.ny, gCfg.nz);
    param->SetMaterials(mats);
    param->SetMaterialIndices(fIdx.data());
    param->BuildContainerSolid(contPV);
    param->CheckVoxelsFillContainer(hx, hy, hz);
    // 同材質的相鄰體素不合併成一步：track-length 要記在正確的體素（同 g4proton 的理由，用一般的參數化導航）
    param->SetSkipEqualMaterials(false);
    auto* vox = new G4LogicalVolume(new G4Box("voxel", gCfg.dx / 2 * mm, gCfg.dy / 2 * mm, gCfg.dz / 2 * mm), mats[0],
                                    "voxel");
    gVoxelPV = new G4PVParameterised("voxels", vox, cont, kUndefined, static_cast<G4int>(gNVox), param);
    return worldPV;
  }
  std::vector<G4Material*> fMats;

 private:
  std::vector<size_t> fIdx;
};

double SampleHist(const std::vector<double>& edges, const std::vector<double>& cdf) {
  const double u = G4UniformRand();
  auto it = std::upper_bound(cdf.begin(), cdf.end(), u);
  size_t k = static_cast<size_t>(it - cdf.begin());
  if (k >= edges.size() - 1) k = edges.size() - 2;
  // 格內均勻（跟 OpenMC 的 histogram 分佈同一種定義）
  return edges[k] + G4UniformRand() * (edges[k + 1] - edges[k]);
}

class Gun : public G4VUserPrimaryGeneratorAction {
 public:
  Gun() : fGun(new G4ParticleGun(1)) {
    G4ThreeVector w(gCfg.ux, gCfg.uy, gCfg.uz);
    fW = w.unit();
    fU = fW.orthogonal().unit();
    fV = fW.cross(fU).unit();
  }
  ~Gun() override { delete fGun; }
  void GeneratePrimaries(G4Event* ev) override {
    double u = G4UniformRand(), acc = 0;
    const Component* c = &gCfg.comps.back();
    for (const auto& k : gCfg.comps) {
      acc += k.prob;
      if (u < acc) {
        c = &k;
        break;
      }
    }
    fGun->SetParticleDefinition(c->pdg == 22 ? static_cast<G4ParticleDefinition*>(G4Gamma::Definition())
                                             : static_cast<G4ParticleDefinition*>(G4Neutron::Definition()));
    const double e = SampleHist(c->eEdges, c->eCdf);
    const double mu = std::clamp(SampleHist(c->muEdges, c->muCdf), 0.0, 1.0);
    const double r = gCfg.radius * std::sqrt(G4UniformRand()), phi = CLHEP::twopi * G4UniformRand();
    const double psi = CLHEP::twopi * G4UniformRand(), st = std::sqrt(std::max(0.0, 1 - mu * mu));
    const G4ThreeVector pos = G4ThreeVector(gCfg.cx, gCfg.cy, gCfg.cz) + r * (std::cos(phi) * fU + std::sin(phi) * fV);
    const G4ThreeVector dir = mu * fW + st * (std::cos(psi) * fU + std::sin(psi) * fV);
    fGun->SetParticleEnergy(e * MeV);
    fGun->SetParticlePosition(pos * mm);
    fGun->SetParticleMomentumDirection(dir.unit());
    fGun->GeneratePrimaryVertex(ev);
    AtomicAdd(&gBudget[B_INCIDENT], e);
  }

 private:
  G4ParticleGun* fGun;
  G4ThreeVector fU, fV, fW;
};

int TagOf(const G4Track* t) {
  if (const auto* info = static_cast<const TagInfo*>(t->GetUserInformation())) return info->tag;
  const int pdg = t->GetDefinition()->GetPDGEncoding();
  if (pdg == 22) return T_PHOTON;
  if (pdg == 2112) return T_NEUTRON;
  return T_FAST;
}

bool IsIon(const G4ParticleDefinition* p, int z, int a) {
  return static_cast<int>(std::lround(p->GetPDGCharge() / eplus)) == z && p->GetBaryonNumber() == a;
}

class Stepping : public G4UserSteppingAction {
 public:
  void UserSteppingAction(const G4Step* step) override {
    const auto* pre = step->GetPreStepPoint();
    const auto* post = step->GetPostStepPoint();
    G4Track* track = step->GetTrack();
    const double edep = step->GetTotalEnergyDeposit() / MeV;
    const double kpre = pre->GetKineticEnergy() / MeV, kpost = post->GetKineticEnergy() / MeV;
    const int pdg = track->GetDefinition()->GetPDGEncoding();
    const bool neutron = pdg == 2112;
    const auto* secs = step->GetSecondaryInCurrentStep();

    // 中子反應的種類：看產物（¹⁰B(n,α)⁷Li、¹⁴N(n,p)¹⁴C、¹H(n,γ)²H）
    int reaction = T_FAST;
    bool hCapture = false;
    double sec = 0;
    if (secs != nullptr && !secs->empty()) {
      bool alpha = false, li7 = false, proton = false, c14 = false, deuteron = false, gamma = false;
      for (const auto* s : *secs) {
        sec += s->GetKineticEnergy() / MeV;
        const auto* d = s->GetDefinition();
        if (d->GetPDGEncoding() == 22) gamma = true;
        else if (IsIon(d, 2, 4)) alpha = true;
        else if (IsIon(d, 3, 7)) li7 = true;
        else if (IsIon(d, 1, 1)) proton = true;
        else if (IsIon(d, 6, 14)) c14 = true;
        else if (IsIon(d, 1, 2)) deuteron = true;
      }
      if (neutron) {
        if (alpha && li7) reaction = T_BORON;
        else if (proton && c14) reaction = T_NITROGEN;
        hCapture = deuteron && gamma && secs->size() <= 3;
      }
      const int parent = TagOf(track);
      for (const auto* s : *secs) {
        if (s->GetUserInformation() != nullptr) continue;
        const int spdg = s->GetDefinition()->GetPDGEncoding();
        int tag = parent;
        if (spdg == 22) tag = T_PHOTON;
        else if (spdg == 2112) tag = T_NEUTRON;
        else if (neutron) tag = reaction;
        else if (parent == T_NEUTRON) tag = T_FAST;
        const_cast<G4Track*>(s)->SetUserInformation(new TagInfo(tag));
      }
    }
    const double q = kpre - kpost - edep - sec;
    if (q != 0) AtomicAdd(&gBudget[B_Q], q);

    const auto* vol = pre->GetPhysicalVolume();
    if (vol == gVoxelPV) {
      const size_t i = static_cast<size_t>(pre->GetTouchable()->GetReplicaNumber(0));
      if (edep > 0) {
        AtomicAdd(&gBudget[B_DEPOSIT], edep);
        int tag = neutron ? reaction : TagOf(track);
        if (tag == T_NEUTRON) tag = T_FAST;
        if (tag == T_PHOTON) AtomicAdd(&gBatch[Q_G][i], edep);
        else if (tag == T_BORON) AtomicAdd(&gDirB[i], edep);
        else if (tag == T_NITROGEN) AtomicAdd(&gDirN[i], edep);
        else AtomicAdd(&gDirF[i], edep);
      }
      if (neutron) {
        const double len = step->GetStepLength() / mm;
        if (len > 0) {
          const int row = 3 * gKrow[gIdx[i]];
          AtomicAdd(&gBatch[Q_B][i], len * Kerma(row, kpre));
          AtomicAdd(&gBatch[Q_N][i], len * Kerma(row + 1, kpre));
          AtomicAdd(&gBatch[Q_F][i], len * Kerma(row + 2, kpre));
          AtomicAdd(&gBatch[kpre < kThermalMax ? Q_TH : (kpre < kEpiMax ? Q_EP : Q_FA)][i], len);
        }
        if (reaction == T_BORON) {
          AtomicAdd(&gCntB[i], 1.0);
          AtomicAdd(&gCountB, 1.0);
        } else if (reaction == T_NITROGEN) {
          AtomicAdd(&gCntN[i], 1.0);
          AtomicAdd(&gCountN, 1.0);
        }
        if (hCapture) AtomicAdd(&gCountH, 1.0);
      }
    } else if (edep > 0) {
      AtomicAdd(&gBudget[B_WORLD], edep);
    }
    // 離開世界：記下動能（Geant4 自己結束這條軌跡）
    if (post->GetStepStatus() == fWorldBoundary) {
      AtomicAdd(&gBudget[neutron ? B_OUT_NEUTRON : (pdg == 22 ? B_OUT_GAMMA : B_OUT_OTHER)], kpost);
    } else if (track->GetTrackStatus() != fAlive && track->GetTrackStatus() != fStopButAlive && kpost > 0) {
      AtomicAdd(&gBudget[B_KILLED], kpost);
    }
  }
};

class Actions : public G4VUserActionInitialization {
 public:
  void Build() const override {
    SetUserAction(new Gun());
    SetUserAction(new Stepping());
  }
  void BuildForMaster() const override {}
};

void WriteArray(const std::string& path, const std::vector<double>& a) {
  std::ofstream out(path, std::ios::binary);
  out.write(reinterpret_cast<const char*>(a.data()), static_cast<std::streamsize>(a.size() * sizeof(double)));
}

std::vector<double> ReadNumbers(std::istream& in, size_t n, const std::string& what) {
  std::vector<double> v(n);
  for (auto& x : v)
    if (!(in >> x)) Fail("射源描述讀不到 " + what);
  return v;
}

std::vector<double> Cdf(const std::vector<double>& p, const std::string& what) {
  std::vector<double> c(p.size());
  double s = 0;
  for (size_t k = 0; k < p.size(); ++k) {
    if (p[k] < 0) Fail(what + " 有負的機率");
    s += p[k];
    c[k] = s;
  }
  if (s <= 0) Fail(what + " 的機率總和是 0");
  for (auto& x : c) x /= s;
  return c;
}

// 射源描述：
//   disc <cx> <cy> <cz> <ux> <uy> <uz> <半徑 mm>       圓盤中心（假體座標 mm）、射束方向、半徑；位置在盤上均勻
//   component <neutron|gamma> <比例> <能量格數 nE> <μ 格數 nMu>
//     接著 nE+1 個能量邊界（MeV，遞增）、nE 個機率、nMu+1 個 μ 邊界（0–1，對射束軸的方向餘弦）、nMu 個機率
//   能量與 μ 在格內均勻；方位角均勻
void ReadSource(const std::string& path) {
  std::ifstream in(path);
  if (!in) Fail("讀不到射源描述 " + path);
  std::string key;
  while (in >> key) {
    if (key == "disc") {
      in >> gCfg.cx >> gCfg.cy >> gCfg.cz >> gCfg.ux >> gCfg.uy >> gCfg.uz >> gCfg.radius;
    } else if (key == "component") {
      Component c;
      std::string kind;
      int ne = 0, nmu = 0;
      in >> kind >> c.prob >> ne >> nmu;
      if (kind == "neutron") c.pdg = 2112;
      else if (kind == "gamma") c.pdg = 22;
      else Fail("射源的粒子要是 neutron 或 gamma：" + kind);
      if (ne < 1 || nmu < 1) Fail("射源的格數要 ≥ 1");
      c.eEdges = ReadNumbers(in, static_cast<size_t>(ne) + 1, "能量邊界");
      c.eCdf = Cdf(ReadNumbers(in, static_cast<size_t>(ne), "能量機率"), "能譜");
      c.muEdges = ReadNumbers(in, static_cast<size_t>(nmu) + 1, "μ 邊界");
      c.muCdf = Cdf(ReadNumbers(in, static_cast<size_t>(nmu), "μ 機率"), "角分佈");
      gCfg.comps.push_back(c);
    } else {
      Fail("射源描述有不認得的項目：" + key);
    }
    if (in.fail()) Fail("射源描述格式錯（" + key + "）");
  }
  if (gCfg.comps.empty()) Fail("射源沒有 component");
  double s = 0;
  for (const auto& c : gCfg.comps) s += c.prob;
  if (s <= 0) Fail("射源的比例總和是 0");
  for (auto& c : gCfg.comps) c.prob /= s;
}

Config Parse(std::istream& in) {
  Config c;
  std::string line;
  while (std::getline(in, line)) {
    std::istringstream s(line);
    std::string key;
    if (!(s >> key) || key[0] == '#') continue;
    if (key == "grid") {
      s >> c.nx >> c.ny >> c.nz >> c.dx >> c.dy >> c.dz;
    } else if (key == "material") {
      MaterialSpec m;
      int k = 0;
      s >> m.name >> m.density >> m.krow >> k;
      for (int j = 0; j < k; ++j) {
        std::string sym;
        double w = 0;
        s >> sym >> w;
        if (w > 0) m.fractions.emplace_back(sym, w);
      }
      c.mats.push_back(m);
    } else if (key == "voxels") {
      s >> c.voxelPath;
    } else if (key == "kerma") {
      s >> c.kermaPath >> c.kermaSets >> c.kermaN >> c.kermaEmin >> c.kermaEmax;
    } else if (key == "source") {
      s >> c.sourcePath;
    } else if (key == "thermal") {
      std::string v;
      s >> v;
      if (v != "on" && v != "off") Fail("thermal 要是 on 或 off");
      c.thermal = v == "on";
    } else if (key == "world") {
      s >> c.world >> c.worldHalf;
      if (c.world != "air" && c.world != "vacuum") Fail("world 要是 air 或 vacuum");
    } else if (key == "cut") {
      s >> c.cut;
    } else if (key == "run") {
      s >> c.perBatch >> c.batches >> c.threads >> c.seed;
    } else if (key == "output") {
      s >> c.output;
    } else {
      Fail("不認得的輸入：" + line);
    }
    if (s.fail()) Fail("輸入格式錯：" + line);
  }
  if (c.mats.empty()) Fail("沒有 material");
  if (c.voxelPath.empty()) Fail("沒有 voxels");
  if (c.kermaPath.empty() || c.kermaN < 2) Fail("沒有 kerma 表");
  if (c.sourcePath.empty()) Fail("沒有 source");
  return c;
}

}  // namespace

int main() {
  gCfg = Parse(std::cin);
  ReadSource(gCfg.sourcePath);
  gNVox = static_cast<size_t>(gCfg.nx) * gCfg.ny * gCfg.nz;
  for (int q = 0; q < Q_COUNT; ++q) {
    gBatch[q].assign(gNVox, 0);
    gSum[q].assign(gNVox, 0);
    gSum2[q].assign(gNVox, 0);
  }
  for (auto* v : {&gDirB, &gDirN, &gDirF, &gCntB, &gCntN}) v->assign(gNVox, 0);
  {
    const size_t rows = 3 * static_cast<size_t>(gCfg.kermaSets);
    for (const auto& m : gCfg.mats) {
      if (m.krow < 0 || m.krow >= gCfg.kermaSets) Fail("材質 " + m.name + " 的 kerma 組超出範圍");
      gKrow.push_back(m.krow);
    }
    gKerma.assign(rows * static_cast<size_t>(gCfg.kermaN), 0);
    std::ifstream in(gCfg.kermaPath, std::ios::binary);
    in.read(reinterpret_cast<char*>(gKerma.data()), static_cast<std::streamsize>(gKerma.size() * sizeof(double)));
    if (!in) Fail("讀不到 kerma 表（大小不對？）");
    gLnEmin = std::log(gCfg.kermaEmin);
    gDln = (std::log(gCfg.kermaEmax) - gLnEmin) / (gCfg.kermaN - 1);
  }

  G4Random::setTheEngine(new CLHEP::MixMaxRng());
  G4Random::setTheSeed(gCfg.seed);
  auto* run = G4RunManagerFactory::CreateRunManager(G4RunManagerType::MT);
  run->SetNumberOfThreads(gCfg.threads);
  auto* det = new Detector();
  run->SetUserInitialization(det);
  const std::string listName = gCfg.thermal ? "QGSP_BIC_HPT" : "QGSP_BIC_HP_EMZ";
  G4PhysListFactory factory;
  factory.SetVerbose(0);
  G4VModularPhysicsList* phys = factory.GetReferencePhysList(listName);
  if (phys == nullptr) Fail("沒有物理列表 " + listName);
  phys->RemovePhysics("G4RadioactiveDecay");
  phys->SetVerboseLevel(0);
  phys->SetDefaultCutValue(gCfg.cut * mm);
  run->SetUserInitialization(phys);
  run->SetUserInitialization(new Actions());
  run->Initialize();

  const auto t0 = std::chrono::steady_clock::now();
  for (int b = 0; b < gCfg.batches; ++b) {
    double before[B_N];
    std::memcpy(before, gBudget, sizeof(gBudget));
    run->BeamOn(static_cast<G4int>(gCfg.perBatch));
    for (int q = 0; q < Q_COUNT; ++q) {
      auto& bt = gBatch[q];
      auto& s = gSum[q];
      auto& s2 = gSum2[q];
      for (size_t i = 0; i < gNVox; ++i) {
        s[i] += bt[i];
        s2[i] += bt[i] * bt[i];
        bt[i] = 0;
      }
    }
    std::vector<double> row(B_N);
    for (int k = 0; k < B_N; ++k) row[static_cast<size_t>(k)] = gBudget[k] - before[k];
    gBudgetBatches.push_back(row);
    std::cerr << "batch " << (b + 1) << "/" << gCfg.batches << "\n";
  }
  const double secs = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();

  const std::string o = gCfg.output + "/";
  for (int q = 0; q < Q_COUNT; ++q) {
    WriteArray(o + "q" + std::to_string(q) + "_s.f64", gSum[q]);
    WriteArray(o + "q" + std::to_string(q) + "_s2.f64", gSum2[q]);
  }
  WriteArray(o + "dir_b.f64", gDirB);
  WriteArray(o + "dir_n.f64", gDirN);
  WriteArray(o + "dir_f.f64", gDirF);
  WriteArray(o + "cnt_b.f64", gCntB);
  WriteArray(o + "cnt_n.f64", gCntN);
  std::ofstream js(o + "summary.json");
  js.precision(12);
  js << "{\n  \"geant4\": \"" << G4Version << "\",\n  \"physics_list\": \"" << listName << "\",\n";
  js << "  \"thermal_scattering\": " << (gCfg.thermal ? "true" : "false") << ",\n";
  js << "  \"cut_mm\": " << gCfg.cut << ",\n  \"histories\": " << gCfg.perBatch * gCfg.batches << ",\n";
  js << "  \"batches\": " << gCfg.batches << ",\n  \"threads\": " << gCfg.threads << ",\n  \"seconds\": " << secs << ",\n";
  js << "  \"reactions\": {\"b10_n_alpha\": " << gCountB << ", \"n14_n_p\": " << gCountN << ", \"h_n_gamma\": " << gCountH
     << "},\n";
  js << "  \"materials\": [";
  for (size_t i = 0; i < det->fMats.size(); ++i) {
    const auto* m = det->fMats[i];
    js << (i ? ", " : "") << "{\"name\": \"" << gCfg.mats[i].name << "\", \"density\": " << m->GetDensity() / (g / cm3)
       << "}";
  }
  js << "],\n  \"budget_fields\": [";
  for (int k = 0; k < B_N; ++k) js << (k ? ", " : "") << "\"" << kBudgetNames[k] << "\"";
  js << "],\n  \"budget_batches\": [";
  for (size_t b = 0; b < gBudgetBatches.size(); ++b) {
    js << (b ? ", " : "") << "[";
    for (int k = 0; k < B_N; ++k) js << (k ? ", " : "") << gBudgetBatches[b][static_cast<size_t>(k)];
    js << "]";
  }
  js << "]\n}\n";
  js.close();
  delete run;
  return 0;
}
