// 質子（與其他離子）的參考 Monte Carlo：Geant4 全物理、體素假體、鉛筆束 —— 驗證機制（physval）的參考解。
//
// 在 OpenTOPAS 的官方映像裡編譯、執行（同一版 Geant4 11.4.2 與資料）。物理：
//   em       G4EmStandardPhysics_option4 ＋ 衰變（只有電磁：游離、漲落、多重散射、δ 電子）
//   elastic  em ＋ G4HadronElasticPhysicsHP（核彈性散射）
//   full     參考物理列表 QGSP_BIC_HP_EMZ（或 QGSP_BERT_HP_EMZ、QGSP_INCLXX_HP_EMZ：估核模型帶）
//
// 輸入（stdin，一行一項）：
//   grid <nx> <ny> <nz> <dx> <dy> <dz>        mm；假體前表面在 z ＝ 0、x／y 以 0 為中心；射束沿 +z
//   material <名稱> nist <G4 名稱> [密度 g/cm3]
//   material <名稱> mix <密度 g/cm3> <元素數> <符號> <質量分率> ...
//   voxels <路徑>                              uint16，(nz, ny, nx) C 順序，值 ＝ material 的順序（從 0）
//   beam <粒子> <E MeV> <σE MeV> <σx mm> <σy mm> <σθx rad> <σθy rad> [<cov(x,θx) mm·rad> <cov(y,θy) mm·rad>]
//        位置與角度是二元高斯（前表面上）：θ ＝ cov／σ²·x ＋ 剩下的獨立部分
//        粒子：proton、alpha、deuteron、triton、He3，或 ion:<Z>:<A>（E 是整顆離子的動能）
//   physics <em|elastic|full> [BIC|BERT|INCLXX]
//   cut <mm>                                   產生門檻（range cut）
//   neutrons <transport|kill>                  中子：照常輸運（預設），或產生時記下動能就結束（跟只記帳的 GPU 引擎比）
//   decay <off|on>                             活化產物的放射性衰變（¹⁵O、¹¹C…，半衰期分鐘級）：預設關 —— 照射當下的劑量
//                                              不含延遲的衰變；開著可以量它（150 MeV 水：正子與微中子約入射的 0.1%）
//   run <每批歷史數> <批數> <執行緒> <種子>
//   exit <能量格數> <Emax MeV> <角度格數> <θmax rad> <位置格數> <xmax mm>   選配：從後表面出去的一次粒子
//   nav <param|regular|skip>                  導航（預設 param；regular／skip 只供比較，見 Construct）
//   output <目錄>
//
// 輸出（目錄裡；陣列都是 float64、(nz, ny, nx) C 順序、全部歷史的總和）：
//   edep.f64       沉積能量（MeV）
//   edep_b2.f64    每一批沉積能量的平方和（批次不確定度）
//   cat<k>.f64     依粒子分：0 一次粒子、1 二次質子、2 其他離子（d、t、³He、α、反衝核）、3 電子／正子、4 其他
//   dw.f64         Σ 沉積 × (S/ρ)水 ／ (S/ρ)介質（電子阻擋本領，同速度）：÷（介質密度 × 體積）→ dose-to-water
//   letn.f64 letd.f64  質子（一次＋二次）的 Σ 沉積 × S̄ 與 Σ 沉積 → LETd ＝ letn／letd（MeV/mm ＝ keV/µm）；
//                  S̄ ＝ 這一步減速經過的電子阻擋本領平均 ∫S_el dE ／ (E_前 − E_後)（跟步長無關；GPU 引擎同定義）；
//                  強子過程那一步的就地沉積是碎片的能量，不算質子的 LET
//   letn_b2.f64 letd_b2.f64 letnd_b.f64  每批 letn、letd 的平方和與乘積和（比值的批次不確定度，delta method）
//   exit_e.f64 exit_t.f64 exit_x.f64           （有 exit 才有）一次粒子在後表面的動能、θx、x 分佈（個數；
//                                              每批一列，(批數, 格數)：判定的統計誤差從批間散佈來）
//   summary.json   版本、物理、材質（密度、I 值）、能量去向（每批）、計時
//
// 能量去向（每個歷史加總，MeV）：入射動能 ＝ 假體內沉積 ＋ 離開假體的動能（依粒子）＋ 質量變化（核反應的 Q 等，
// 由每一步的動能差 − 沉積 − 二次粒子動能算出）＋ 世界（真空）裡的沉積 ＋ 被截止條件殺掉時帶走的動能。
// 離開假體的粒子直接結束，不會再回來。
#include <G4DecayPhysics.hh>
#include <G4EmCalculator.hh>
#include <G4EmStandardPhysics_option4.hh>
#include <G4Event.hh>
#include <G4HadronElasticPhysicsHP.hh>
#include <G4IonTable.hh>
#include <G4LogicalVolume.hh>
#include <G4Material.hh>
#include <G4NistManager.hh>
#include <G4PVParameterised.hh>
#include <G4PVPlacement.hh>
#include <G4ParticleGun.hh>
#include <G4ParticleTable.hh>
#include <G4PhantomParameterisation.hh>
#include <G4PhysListFactory.hh>
#include <G4Proton.hh>
#include <G4Electron.hh>
#include <G4RunManagerFactory.hh>
#include <G4Step.hh>
#include <G4SystemOfUnits.hh>
#include <G4Track.hh>
#include <G4EmParameters.hh>
#include <G4UserStackingAction.hh>
#include <G4UserSteppingAction.hh>
#include <G4VModularPhysicsList.hh>
#include <G4VProcess.hh>
#include <G4VUserActionInitialization.hh>
#include <G4VUserDetectorConstruction.hh>
#include <G4VUserPrimaryGeneratorAction.hh>
#include <G4Box.hh>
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

struct MaterialSpec {
  std::string name, kind, nist;
  double density = -1;
  std::vector<std::pair<std::string, double>> fractions;
};

// 能量去向的欄位（每批一列）
enum Budget {
  B_INCIDENT, B_DEPOSIT, B_OUT_PROTON, B_OUT_NEUTRON, B_OUT_GAMMA, B_OUT_ELECTRON, B_OUT_ION, B_OUT_OTHER,
  B_Q_HADRONIC, B_Q_OTHER, B_WORLD, B_KILLED, B_N
};
const char* kBudgetNames[B_N] = {"incident", "deposit", "out_proton", "out_neutron", "out_gamma", "out_electron",
                                 "out_ion", "out_other", "q_hadronic", "q_other", "world_deposit", "killed"};
constexpr int kCats = 5;

struct Config {
  int nx = 1, ny = 1, nz = 1;
  double dx = 1, dy = 1, dz = 1;  // mm
  std::vector<MaterialSpec> mats;
  std::string voxelPath, particle = "proton", physics = "full", model = "BIC", output = ".";
  double e0 = 100, sigE = 0, sigX = 0, sigY = 0, sigTX = 0, sigTY = 0, covX = 0, covY = 0, cut = 0.05;
  long perBatch = 1000;
  int batches = 10, threads = 1;
  long seed = 1;
  std::string nav = "param";
  bool killNeutrons = false;
  bool decay = false;
  bool exitOn = false;
  int exitNE = 0, exitNT = 0, exitNX = 0;
  double exitEmax = 0, exitTmax = 0, exitXmax = 0;
};

Config gCfg;
size_t gNVox = 0;
std::vector<double> gBatch, gSum, gSum2, gDw, gLetN, gLetD, gExitE, gExitT, gExitX;
std::vector<double> gLetNB, gLetDB, gLetN2, gLetD2, gLetND;  // LET：本批、平方和、乘積和
std::vector<double> gExitAllE, gExitAllT, gExitAllX;
std::vector<double> gCat[kCats];
double gBudget[B_N];
std::vector<std::vector<double>> gBudgetBatches;
const G4VPhysicalVolume* gVoxelPV = nullptr;
const G4VPhysicalVolume* gWorldPV = nullptr;

// 每個材質的電子阻擋本領表（對數格子）：質子的 LET、dose-to-water 的換算（質子與離子用同速度的質子值、電子用電子值）
constexpr int kNT = 600;
constexpr double kTLo = 1e-3, kTHi = 1e4;  // MeV
std::vector<std::vector<double>> gSp, gF, gRatioP, gRatioE;  // [材質][kNT]；gF ＝ ∫ S_el dE（MeV²/mm）

double Lookup(const std::vector<double>& t, double e);
// ∫₀^E S dE：最低格以下線性到 0
double LookupF(const std::vector<double>& f, double e) {
  if (e <= kTLo) return f[0] * e / kTLo;
  return Lookup(f, e);
}

double Lookup(const std::vector<double>& t, double e) {
  if (e <= kTLo) return t[0];
  const double f = std::log(e / kTLo) / std::log(kTHi / kTLo) * (kNT - 1);
  int i = static_cast<int>(f);
  if (i >= kNT - 1) return t[kNT - 1];
  const double w = f - i;
  return t[i] * (1 - w) + t[i + 1] * w;
}

// NIST 材質改密度：複製元素組成與 I 值，建一個獨立的材質。不用 G4NistManager::BuildMaterialWithNewDensity —— 它掛著
// 「基礎材質」，追蹤時用基礎材質的表按密度比縮放：G4_LUNG_ICRP 改成 0.26 g/cm³ 時，150 MeV 質子穿過 40 mm 的能量損失
// 少 5%、歧離窄 40%（同組成直接定義 5.72 MeV、原密度等面密度 5.70，基礎材質縮放 5.40）；G4EmCalculator 算的值卻正常
G4Material* WithDensity(const std::string& name, const G4Material* base, double density) {
  const auto* elems = base->GetElementVector();
  const double* frac = base->GetFractionVector();
  auto* m = new G4Material(name, density, static_cast<int>(elems->size()), base->GetState());
  for (size_t k = 0; k < elems->size(); ++k) m->AddElement(const_cast<G4Element*>((*elems)[k]), frac[k]);
  m->GetIonisation()->SetMeanExcitationEnergy(base->GetIonisation()->GetMeanExcitationEnergy());
  return m;
}

class Detector : public G4VUserDetectorConstruction {
 public:
  G4VPhysicalVolume* Construct() override {
    auto nist = G4NistManager::Instance();
    std::vector<G4Material*> mats;
    for (const auto& s : gCfg.mats) {
      G4Material* m = nullptr;
      if (s.kind == "nist") {
        m = nist->FindOrBuildMaterial(s.nist);
        if (m == nullptr) G4Exception("g4proton", "mat", FatalException, ("沒有 NIST 材質 " + s.nist).c_str());
        if (s.density > 0 && std::abs(s.density * g / cm3 - m->GetDensity()) > 1e-9 * g / cm3)
          m = WithDensity(s.name, m, s.density * g / cm3);
      } else {
        m = new G4Material(s.name, s.density * g / cm3, static_cast<int>(s.fractions.size()));
        for (const auto& [sym, w] : s.fractions) m->AddElement(nist->FindOrBuildElement(sym), w);
      }
      mats.push_back(m);
    }
    fMats = mats;
    auto vac = nist->FindOrBuildMaterial("G4_Galactic");
    const double hx = gCfg.nx * gCfg.dx / 2 * mm, hy = gCfg.ny * gCfg.dy / 2 * mm, hz = gCfg.nz * gCfg.dz / 2 * mm;
    const double big = std::max({hx, hy, hz}) * 4 + 1 * m;
    auto world = new G4LogicalVolume(new G4Box("world", big, big, big), vac, "world");
    auto worldPV = new G4PVPlacement(nullptr, {}, world, "world", nullptr, false, 0);
    // 水一定要在幾何裡（G4EmCalculator 算 dose-to-water 換算的阻擋本領要 couple；不在幾何裡、假體又沒有水時，高能
    // 那段會崩潰）：放在世界的角落，離開假體的粒子都已經結束，碰不到它
    auto waterLV = new G4LogicalVolume(new G4Box("waterRef", 1 * mm, 1 * mm, 1 * mm),
                                       nist->FindOrBuildMaterial("G4_WATER"), "waterRef");
    new G4PVPlacement(nullptr, {-0.9 * big, -0.9 * big, -0.9 * big}, waterLV, "waterRef", world, false, 0);
    auto contSolid = new G4Box("phantom", hx, hy, hz);
    auto cont = new G4LogicalVolume(contSolid, mats[0], "phantom");
    auto contPV = new G4PVPlacement(nullptr, {0, 0, hz}, cont, "phantom", world, false, 0);

    std::vector<uint16_t> raw(gNVox);
    std::ifstream in(gCfg.voxelPath, std::ios::binary);
    in.read(reinterpret_cast<char*>(raw.data()), static_cast<std::streamsize>(gNVox * sizeof(uint16_t)));
    if (!in) G4Exception("g4proton", "vox", FatalException, "讀不到 voxels 檔（大小不對？）");
    fIdx.resize(gNVox);
    for (size_t i = 0; i < gNVox; ++i) {
      if (raw[i] >= mats.size()) G4Exception("g4proton", "vox", FatalException, "voxels 的材質編號超出範圍");
      fIdx[i] = raw[i];
    }
    auto param = new G4PhantomParameterisation();
    param->SetVoxelDimensions(gCfg.dx / 2 * mm, gCfg.dy / 2 * mm, gCfg.dz / 2 * mm);
    param->SetNoVoxels(gCfg.nx, gCfg.ny, gCfg.nz);
    param->SetMaterials(mats);
    param->SetMaterialIndices(fIdx.data());
    param->BuildContainerSolid(contPV);
    param->CheckVoxelsFillContainer(hx, hy, hz);
    // 同材質的相鄰體素不能合併成一步：沉積要記在正確的體素。G4RegularNavigation 不合併（regular）時，往 −z 走、
    // 停在體素下表面的粒子會卡住（GeomNav1002，150 MeV 質子每個歷史數十次）→ 預設用一般的參數化導航（param）。
    param->SetSkipEqualMaterials(gCfg.nav == "skip");
    auto vox = new G4LogicalVolume(new G4Box("voxel", gCfg.dx / 2 * mm, gCfg.dy / 2 * mm, gCfg.dz / 2 * mm), mats[0],
                                   "voxel");
    auto voxPV = new G4PVParameterised("voxels", vox, cont, kUndefined, static_cast<G4int>(gNVox), param);
    if (gCfg.nav != "param") voxPV->SetRegularStructureId(1);
    gVoxelPV = voxPV;
    gWorldPV = worldPV;
    return worldPV;
  }
  std::vector<G4Material*> fMats;

 private:
  std::vector<size_t> fIdx;
};

class Physics : public G4VModularPhysicsList {
 public:
  explicit Physics(bool elastic) {
    RegisterPhysics(new G4EmStandardPhysics_option4());
    RegisterPhysics(new G4DecayPhysics());
    if (elastic) RegisterPhysics(new G4HadronElasticPhysicsHP());
  }
};

// 給定位置 x 的角度：二元高斯的條件分佈
double Correlated(double x, double sx, double st, double cov) {
  if (sx <= 0 || cov == 0) return st * G4RandGauss::shoot();
  const double rest = std::sqrt(std::max(st * st - cov * cov / (sx * sx), 0.0));
  return cov / (sx * sx) * x + rest * G4RandGauss::shoot();
}

class Gun : public G4VUserPrimaryGeneratorAction {
 public:
  Gun() : fGun(new G4ParticleGun(1)) {}
  ~Gun() override { delete fGun; }
  void GeneratePrimaries(G4Event* ev) override {
    if (fDef == nullptr) fDef = Resolve(gCfg.particle);
    fGun->SetParticleDefinition(fDef);
    double e = gCfg.e0 + gCfg.sigE * G4RandGauss::shoot();
    if (e < 1e-3) e = 1e-3;
    const double x = gCfg.sigX * G4RandGauss::shoot(), y = gCfg.sigY * G4RandGauss::shoot();
    const double tx = Correlated(x, gCfg.sigX, gCfg.sigTX, gCfg.covX), ty = Correlated(y, gCfg.sigY, gCfg.sigTY, gCfg.covY);
    G4ThreeVector dir(std::tan(tx), std::tan(ty), 1.0);
    fGun->SetParticleEnergy(e * MeV);
    fGun->SetParticlePosition({x * mm, y * mm, -1e-3 * mm});
    fGun->SetParticleMomentumDirection(dir.unit());
    fGun->GeneratePrimaryVertex(ev);
    AtomicAdd(&gBudget[B_INCIDENT], e);
  }

 private:
  static G4ParticleDefinition* Resolve(const std::string& name) {
    if (name.rfind("ion:", 0) == 0) {
      int z = 0, a = 0;
      std::sscanf(name.c_str() + 4, "%d:%d", &z, &a);
      return G4IonTable::GetIonTable()->GetIon(z, a, 0.0);
    }
    auto* p = G4ParticleTable::GetParticleTable()->FindParticle(name == "He3" ? "He3" : name);
    if (p == nullptr) G4Exception("g4proton", "particle", FatalException, ("沒有粒子 " + name).c_str());
    return p;
  }
  G4ParticleGun* fGun;
  G4ParticleDefinition* fDef = nullptr;
};

int Category(const G4Track* t) {
  const auto* p = t->GetDefinition();
  if (t->GetParentID() == 0) return 0;
  if (p == G4Proton::Definition()) return 1;
  const int pdg = p->GetPDGEncoding();
  if (pdg == 11 || pdg == -11) return 3;
  if (p->GetPDGCharge() > 0 && p->GetBaryonNumber() >= 2) return 2;
  return 4;
}

class Stepping : public G4UserSteppingAction {
 public:
  void UserSteppingAction(const G4Step* step) override {
    const auto* pre = step->GetPreStepPoint();
    const auto* post = step->GetPostStepPoint();
    G4Track* track = step->GetTrack();
    const double edep = step->GetTotalEnergyDeposit() / MeV;
    const double kpre = pre->GetKineticEnergy() / MeV, kpost = post->GetKineticEnergy() / MeV;

    // 能量收支：這一步的動能差 ＝ 沉積 ＋ 二次粒子動能 ＋ Q
    double sec = 0;
    if (const auto* secs = step->GetSecondaryInCurrentStep()) {
      for (const auto* s : *secs) sec += s->GetKineticEnergy() / MeV;
    }
    const double q = kpre - kpost - edep - sec;
    const auto* proc = post->GetProcessDefinedStep();
    if (q != 0) AtomicAdd(&gBudget[(proc != nullptr && proc->GetProcessType() == fHadronic) ? B_Q_HADRONIC : B_Q_OTHER], q);

    const auto* vol = pre->GetPhysicalVolume();
    if (vol != gVoxelPV) {
      if (edep > 0) AtomicAdd(&gBudget[B_WORLD], edep);
      return;
    }
    const int copy = pre->GetTouchable()->GetReplicaNumber(0);
    if (edep > 0) {
      const size_t i = static_cast<size_t>(copy);
      AtomicAdd(&gBatch[i], edep);
      AtomicAdd(&gBudget[B_DEPOSIT], edep);
      const int cat = Category(track);
      AtomicAdd(&gCat[cat][i], edep);
      const int mi = MaterialIndex(pre->GetMaterial());
      const auto* def = track->GetDefinition();
      const double kmid = 0.5 * (kpre + kpost);
      const int pdg = def->GetPDGEncoding();
      double ratio = 1.0;
      if (pdg == 11 || pdg == -11) {
        ratio = Lookup(gRatioE[mi], kmid);
      } else if (def->GetPDGCharge() > 0 && def->GetBaryonNumber() >= 1) {
        const double perProton = kmid / def->GetPDGMass() * G4Proton::Definition()->GetPDGMass();
        ratio = Lookup(gRatioP[mi], perProton);
      }
      AtomicAdd(&gDw[i], edep * ratio);
      const bool hadronic = proc != nullptr && proc->GetProcessType() == fHadronic;
      if (def == G4Proton::Definition() && !hadronic) {
        const double s = kpre - kpost > 1e-6 * kpre
                             ? (LookupF(gF[mi], kpre) - LookupF(gF[mi], kpost)) / (kpre - kpost)
                             : Lookup(gSp[mi], kmid);
        AtomicAdd(&gLetNB[i], edep * s);
        AtomicAdd(&gLetDB[i], edep);
      }
    }
    // 離開假體：記下動能、結束（真空世界裡不會再回來）
    const auto* next = post->GetPhysicalVolume();
    if (post->GetStepStatus() == fGeomBoundary && (next == gWorldPV || next == nullptr) &&
        track->GetTrackStatus() == fAlive) {
      const auto* def = track->GetDefinition();
      const int pdg = def->GetPDGEncoding();
      Budget b = B_OUT_OTHER;
      if (def == G4Proton::Definition()) b = B_OUT_PROTON;
      else if (pdg == 2112) b = B_OUT_NEUTRON;
      else if (pdg == 22) b = B_OUT_GAMMA;
      else if (pdg == 11 || pdg == -11) b = B_OUT_ELECTRON;
      else if (def->GetPDGCharge() > 0 && def->GetBaryonNumber() >= 2) b = B_OUT_ION;
      AtomicAdd(&gBudget[b], kpost);
      if (gCfg.exitOn && track->GetParentID() == 0 && post->GetPosition().z() / mm > gCfg.nz * gCfg.dz - 1e-6) {
        const auto& d = post->GetMomentumDirection();
        Hist(gExitE, kpost, 0, gCfg.exitEmax);
        Hist(gExitT, std::atan2(d.x(), d.z()), -gCfg.exitTmax, gCfg.exitTmax);
        Hist(gExitX, post->GetPosition().x() / mm, -gCfg.exitXmax, gCfg.exitXmax);
      }
      track->SetTrackStatus(fStopAndKill);
    } else if (track->GetTrackStatus() != fAlive && kpost > 0) {
      // 被截止條件殺掉、還帶著動能的（例如中子的時間截止）
      AtomicAdd(&gBudget[B_KILLED], kpost);
    }
  }

  static std::vector<const G4Material*> sMats;

 private:
  static int MaterialIndex(const G4Material* m) {
    for (size_t i = 0; i < sMats.size(); ++i)
      if (sMats[i] == m) return static_cast<int>(i);
    G4Exception("g4proton", "mat", FatalException, "步伐的材質不在材質表裡");
    return 0;
  }
  static void Hist(std::vector<double>& h, double v, double lo, double hi) {
    const int n = static_cast<int>(h.size());
    int k = static_cast<int>((v - lo) / (hi - lo) * n);
    if (k < 0 || k >= n) return;
    AtomicAdd(&h[static_cast<size_t>(k)], 1.0);
  }
};
std::vector<const G4Material*> Stepping::sMats;

// 中子產生時就結束（只記帳）：能量記在「離開假體的中子」
class Stacking : public G4UserStackingAction {
 public:
  G4ClassificationOfNewTrack ClassifyNewTrack(const G4Track* t) override {
    if (gCfg.killNeutrons && t->GetDefinition()->GetPDGEncoding() == 2112) {
      AtomicAdd(&gBudget[B_OUT_NEUTRON], t->GetKineticEnergy() / MeV);
      return fKill;
    }
    return fUrgent;
  }
};

class Actions : public G4VUserActionInitialization {
 public:
  void Build() const override {
    SetUserAction(new Gun());
    SetUserAction(new Stepping());
    SetUserAction(new Stacking());
  }
  void BuildForMaster() const override {}
};

void WriteArray(const std::string& path, const std::vector<double>& a) {
  std::ofstream out(path, std::ios::binary);
  out.write(reinterpret_cast<const char*>(a.data()), static_cast<std::streamsize>(a.size() * sizeof(double)));
}

void Fail(const std::string& why) {
  std::cerr << "g4proton: " << why << "\n";
  std::exit(2);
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
      s >> m.name >> m.kind;
      if (m.kind == "nist") {
        s >> m.nist;
        if (!(s >> m.density)) {
          m.density = -1;
          s.clear();
        }
      } else if (m.kind == "mix") {
        int k = 0;
        s >> m.density >> k;
        for (int j = 0; j < k; ++j) {
          std::string sym;
          double w = 0;
          s >> sym >> w;
          if (w > 0) m.fractions.emplace_back(sym, w);
        }
      } else {
        Fail("material 的種類要是 nist 或 mix：" + line);
      }
      c.mats.push_back(m);
    } else if (key == "voxels") {
      s >> c.voxelPath;
    } else if (key == "beam") {
      s >> c.particle >> c.e0 >> c.sigE >> c.sigX >> c.sigY >> c.sigTX >> c.sigTY;
      if (!(s >> c.covX >> c.covY)) {
        c.covX = c.covY = 0;
        s.clear();
      }
    } else if (key == "physics") {
      s >> c.physics;
      if (!(s >> c.model)) {
        c.model = "BIC";
        s.clear();
      }
    } else if (key == "cut") {
      s >> c.cut;
    } else if (key == "run") {
      s >> c.perBatch >> c.batches >> c.threads >> c.seed;
    } else if (key == "exit") {
      c.exitOn = true;
      s >> c.exitNE >> c.exitEmax >> c.exitNT >> c.exitTmax >> c.exitNX >> c.exitXmax;
    } else if (key == "neutrons") {
      std::string v;
      s >> v;
      if (v != "transport" && v != "kill") Fail("neutrons 要是 transport 或 kill");
      c.killNeutrons = v == "kill";
    } else if (key == "decay") {
      std::string v;
      s >> v;
      if (v != "on" && v != "off") Fail("decay 要是 on 或 off");
      c.decay = v == "on";
    } else if (key == "nav") {
      s >> c.nav;
    } else if (key == "output") {
      s >> c.output;
    } else {
      Fail("不認得的輸入：" + line);
    }
    if (s.fail()) Fail("輸入格式錯：" + line);
  }
  if (c.mats.empty()) Fail("沒有 material");
  if (c.voxelPath.empty()) Fail("沒有 voxels");
  return c;
}

}  // namespace

int main() {
  gCfg = Parse(std::cin);
  gNVox = static_cast<size_t>(gCfg.nx) * gCfg.ny * gCfg.nz;
  gBatch.assign(gNVox, 0);
  gSum.assign(gNVox, 0);
  gSum2.assign(gNVox, 0);
  gDw.assign(gNVox, 0);
  for (auto* v : {&gLetN, &gLetD, &gLetNB, &gLetDB, &gLetN2, &gLetD2, &gLetND}) v->assign(gNVox, 0);
  for (auto& c : gCat) c.assign(gNVox, 0);
  if (gCfg.exitOn) {
    gExitE.assign(static_cast<size_t>(gCfg.exitNE), 0);
    gExitT.assign(static_cast<size_t>(gCfg.exitNT), 0);
    gExitX.assign(static_cast<size_t>(gCfg.exitNX), 0);
  }

  G4Random::setTheEngine(new CLHEP::MixMaxRng());
  G4Random::setTheSeed(gCfg.seed);
  auto* run = G4RunManagerFactory::CreateRunManager(G4RunManagerType::MT);
  run->SetNumberOfThreads(gCfg.threads);
  auto* det = new Detector();
  run->SetUserInitialization(det);
  std::string listName = "custom-" + gCfg.physics;
  G4VModularPhysicsList* phys = nullptr;
  if (gCfg.physics == "full") {
    listName = "QGSP_" + gCfg.model + "_HP_EMZ";
    G4PhysListFactory factory;
    factory.SetVerbose(0);
    phys = factory.GetReferencePhysList(listName);
    if (phys == nullptr) Fail("沒有物理列表 " + listName);
    if (!gCfg.decay) phys->RemovePhysics("G4RadioactiveDecay");
  } else if (gCfg.physics == "em" || gCfg.physics == "elastic") {
    phys = new Physics(gCfg.physics == "elastic");
  } else {
    Fail("physics 要是 em、elastic 或 full");
  }
  phys->SetVerboseLevel(0);
  phys->SetDefaultCutValue(gCfg.cut * mm);
  // 每一步的連續損失都用射程表（精確的 CSDA 積分）。Geant4 預設損失 < 1% 動能時用「起點的 dE/dx × 步長」，
  // 阻擋本領隨能量下降而變大 → 系統性低估損失；0.5 mm 體素的步長在 150 MeV 讓射程長約 0.08%（0.13 mm）
  G4EmParameters::Instance()->SetLinearLossLimit(1e-6);
  run->SetUserInitialization(phys);
  run->SetUserInitialization(new Actions());
  run->Initialize();
  run->BeamOn(0);  // 建物理表（master）

  // 阻擋本領表
  G4EmCalculator calc;
  auto* water = G4NistManager::Instance()->FindOrBuildMaterial("G4_WATER");
  const auto* pr = G4Proton::Definition();
  const auto* el = G4Electron::Definition();
  std::vector<double> spw(kNT), sew(kNT);
  for (int k = 0; k < kNT; ++k) {
    const double e = kTLo * std::pow(kTHi / kTLo, static_cast<double>(k) / (kNT - 1));
    spw[k] = calc.ComputeElectronicDEDX(e * MeV, pr, water) / (MeV / mm) / (water->GetDensity() / (g / cm3));
    sew[k] = calc.ComputeElectronicDEDX(e * MeV, el, water) / (MeV / mm) / (water->GetDensity() / (g / cm3));
  }
  for (auto* m : det->fMats) {
    Stepping::sMats.push_back(m);
    std::vector<double> sp(kNT), rp(kNT), re(kNT);
    const double rho = m->GetDensity() / (g / cm3);
    for (int k = 0; k < kNT; ++k) {
      const double e = kTLo * std::pow(kTHi / kTLo, static_cast<double>(k) / (kNT - 1));
      sp[k] = calc.ComputeElectronicDEDX(e * MeV, pr, m) / (MeV / mm);
      const double se = calc.ComputeElectronicDEDX(e * MeV, el, m) / (MeV / mm);
      rp[k] = sp[k] > 0 ? spw[k] / (sp[k] / rho) : 1.0;
      re[k] = se > 0 ? sew[k] / (se / rho) : 1.0;
    }
    // ∫ S dE：對數格子上梯形，最低點以下當 S 為常數
    std::vector<double> fint(kNT);
    fint[0] = sp[0] * kTLo;
    for (int k = 1; k < kNT; ++k) {
      const double e0 = kTLo * std::pow(kTHi / kTLo, static_cast<double>(k - 1) / (kNT - 1));
      const double e1 = kTLo * std::pow(kTHi / kTLo, static_cast<double>(k) / (kNT - 1));
      fint[k] = fint[k - 1] + 0.5 * (sp[k] + sp[k - 1]) * (e1 - e0);
    }
    gSp.push_back(sp);
    gF.push_back(fint);
    gRatioP.push_back(rp);
    gRatioE.push_back(re);
  }

  const auto t0 = std::chrono::steady_clock::now();
  for (int b = 0; b < gCfg.batches; ++b) {
    double before[B_N];
    std::memcpy(before, gBudget, sizeof(gBudget));
    run->BeamOn(static_cast<G4int>(gCfg.perBatch));
    for (size_t i = 0; i < gNVox; ++i) {
      gSum[i] += gBatch[i];
      gSum2[i] += gBatch[i] * gBatch[i];
      gBatch[i] = 0;
      gLetN[i] += gLetNB[i];
      gLetD[i] += gLetDB[i];
      gLetN2[i] += gLetNB[i] * gLetNB[i];
      gLetD2[i] += gLetDB[i] * gLetDB[i];
      gLetND[i] += gLetNB[i] * gLetDB[i];
      gLetNB[i] = 0;
      gLetDB[i] = 0;
    }
    std::vector<double> row(B_N);
    for (int k = 0; k < B_N; ++k) row[static_cast<size_t>(k)] = gBudget[k] - before[k];
    gBudgetBatches.push_back(row);
    if (gCfg.exitOn) {
      for (auto [h, all] : {std::pair{&gExitE, &gExitAllE}, {&gExitT, &gExitAllT}, {&gExitX, &gExitAllX}}) {
        all->insert(all->end(), h->begin(), h->end());
        std::fill(h->begin(), h->end(), 0.0);
      }
    }
    std::cerr << "batch " << (b + 1) << "/" << gCfg.batches << "\n";
  }
  const double secs = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();

  const std::string o = gCfg.output + "/";
  WriteArray(o + "edep.f64", gSum);
  WriteArray(o + "edep_b2.f64", gSum2);
  for (int k = 0; k < kCats; ++k) WriteArray(o + "cat" + std::to_string(k) + ".f64", gCat[k]);
  WriteArray(o + "dw.f64", gDw);
  WriteArray(o + "letn.f64", gLetN);
  WriteArray(o + "letd.f64", gLetD);
  WriteArray(o + "letn_b2.f64", gLetN2);
  WriteArray(o + "letd_b2.f64", gLetD2);
  WriteArray(o + "letnd_b.f64", gLetND);
  if (gCfg.exitOn) {
    WriteArray(o + "exit_e.f64", gExitAllE);
    WriteArray(o + "exit_t.f64", gExitAllT);
    WriteArray(o + "exit_x.f64", gExitAllX);
  }
  std::ofstream js(o + "summary.json");
  js.precision(12);
  js << "{\n  \"geant4\": \"" << G4Version << "\",\n  \"physics_list\": \"" << listName << "\",\n";
  js << "  \"cut_mm\": " << gCfg.cut << ",\n  \"histories\": " << gCfg.perBatch * gCfg.batches << ",\n";
  js << "  \"batches\": " << gCfg.batches << ",\n  \"threads\": " << gCfg.threads << ",\n  \"seconds\": " << secs << ",\n";
  js << "  \"materials\": [";
  for (size_t i = 0; i < det->fMats.size(); ++i) {
    const auto* m = det->fMats[i];
    js << (i ? ", " : "") << "{\"name\": \"" << gCfg.mats[i].name << "\", \"density\": " << m->GetDensity() / (g / cm3)
       << ", \"i_value_ev\": " << m->GetIonisation()->GetMeanExcitationEnergy() / eV << "}";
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
